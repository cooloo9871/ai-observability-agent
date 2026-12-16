"""進入點：接收 Alertmanager webhook、定時巡檢、依序分析並寄信。"""
import fnmatch
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import analyze
import clients
import collect
import notify
import settings
from incidents import Incidents, names, where
from mask import mask

log = logging.getLogger("agent")
stats = {"alerts_received": 0, "alerts_skipped": 0, "analysis_ok": 0, "analysis_failed": 0, "no_action": 0, "target_gone": 0,
         "mail_sent": 0, "mail_failed": 0, "patrols": 0, "patrol_failed": 0, "patrol_findings": 0}
known = Incidents(settings.DEDUPE_SECONDS)
patrol_known = Incidents(settings.PATROL_REPEAT_SECONDS)


class Batcher:
    """同一 namespace 的告警先累積 wait 秒，再一起交給 worker。"""
    def __init__(self, wait, clock=time.monotonic):
        self.wait, self.clock, self.groups, self.lock = wait, clock, {}, threading.Lock()

    def add(self, alert):
        lb = alert["labels"]
        key = where(lb) or "/".join(sorted(names(lb)))
        with self.lock:
            first, alerts = self.groups.setdefault(key, (self.clock(), []))
            if len(alerts) < 50 and all(a["labels"] != lb for a in alerts):
                alerts.append(alert)

    def due(self):
        with self.lock:
            for key, (first, alerts) in self.groups.items():
                if self.clock() - first >= self.wait:
                    del self.groups[key]
                    return alerts
        return None

    def __len__(self):
        return len(self.groups)


batches = Batcher(settings.BATCH_SECONDS)


def excluded(labels):
    """EXCLUDE_NAMESPACES 支援萬用字元，例如 test-*。"""
    return any(fnmatch.fnmatchcase(labels.get("namespace") or "", p) for p in settings.EXCLUDE_NAMESPACES)


def accept(payload):
    """接收 webhook，略過已處理過的事件，回傳排入的告警數。"""
    n = 0
    for a in payload.get("alerts", []):
        lb = a.get("labels") or {}
        if a.get("status") != "firing":
            continue
        stats["alerts_received"] += 1
        if excluded(lb) or known.known(lb):
            stats["alerts_skipped"] += 1
            continue
        batches.add({**a, "labels": lb})
        n += 1
    return n


def knowledge():
    out = []
    for path in (settings.KNOWLEDGE_FILE, settings.RUNBOOK_FILE):
        try:
            with open(path) as f:
                out.append(f.read())
        except OSError:
            pass
    return "\n".join(out)


def describe(alerts):
    out = []
    for a in alerts[:10]:
        an = a.get("annotations", {})
        out.append(f"{a['labels'].get('alertname')}（{a['labels'].get('severity', '-')}）開始於 {a.get('startsAt', '-')}\n"
                   f"{an.get('summary', '')} {an.get('description', '')}\n"
                   + ", ".join(f"{k}={v}" for k, v in sorted(a["labels"].items()) if k not in ("alertname", "severity", "cluster", "prometheus")))
    if len(alerts) > 10:
        out.append(f"…另有 {len(alerts) - 10} 個同類告警")
    return "\n\n".join(out)


def drop_gone(alerts):
    """略過對象已被刪除的告警，只留紀錄。"""
    out = []
    for a in alerts:
        if collect.gone(a["labels"]):
            stats["target_gone"] += 1
            log.info("對象已刪除，不處理 alert=%s target=%s", a["labels"].get("alertname"), where(a["labels"]) or "-")
        else:
            out.append(a)
    return out


def report(fallback_title, level, context, task, sections, still_needed=None):
    """分析並寄信，回傳 (是否處理完成, 結論)。LLM 失敗時仍寄出查到的原始資料。"""
    result, steps, start = None, [], time.monotonic()
    try:
        result, steps = analyze.analyze(task, sections, knowledge())
        stats["analysis_ok"] += 1
    except Exception as e:
        stats["analysis_failed"] += 1
        log.error("AI 分析失敗: %s", e)
    title = str((result or {}).get("title") or fallback_title)
    log.info("分析完成 title=%r ok=%s steps=%d sec=%.1f", mask(title), bool(result), len(steps), time.monotonic() - start)
    if result:
        log.info("分析結論 %s", mask(json.dumps({"result": result, "steps": steps}, ensure_ascii=False)))
        if result.get("needs_action") is False and level != "嚴重":
            stats["no_action"] += 1
            log.info("不需處理，不寄信 title=%r", mask(title))
            return True, result
    if not result and level == "巡檢":
        log.warning("巡檢分析失敗，不寄信，下次巡檢再試")
        return False, None
    if still_needed and not still_needed():
        log.info("分析期間對象已全部刪除，不寄信 title=%r", mask(title))
        return False, None
    text, page = notify.render(title, context, result, sections)
    subject = notify.unify_terms(mask(f"[{level}] {title}" if result else f"[{level}｜AI 分析失敗] {title}"))
    for attempt in range(3):
        try:
            notify.send(subject, text, page)
            stats["mail_sent"] += 1
            log.info("已寄信 subject=%r", subject)
            return True, result
        except Exception as e:
            log.error("寄信失敗（第 %d 次）: %s", attempt + 1, e)
            time.sleep(5 * (attempt + 1))
    stats["mail_failed"] += 1
    return False, result


def related(result):
    r = (result or {}).get("related")
    return r if isinstance(r, list) else []


def samples(alerts, limit=4):
    """每個對象只取一個告警當樣本，嚴重的優先。"""
    out, seen = [], set()
    for a in sorted(alerts, key=lambda x: x["labels"].get("severity") != "critical"):
        key = frozenset(names(a["labels"]))
        if not seen & key:
            out.append(a)
            seen |= key
    return out[:limit]


def prepare(alerts):
    """收集資料，回傳 (告警說明, 給 LLM 的任務, 基本資料)。"""
    queries, sections = collect.load_queries(), []
    for a in samples(alerts):
        kind, part = collect.collect(a, queries)
        tag = "/".join(sorted(names(a["labels"]), key=len)[-1:])
        sections += [(f"{tag} {t}".strip(), x) for t, x in part]
        log.info("收集資料 alert=%s kind=%s target=%s sections=%d", a["labels"].get("alertname"), kind, tag, len(part))
    for name in list(dict.fromkeys(a["labels"].get("alertname") for a in alerts))[:4]:
        try:
            text = collect.rule_section(name)
        except Exception:   # 查不到規則不影響分析
            text = ""
        if text:
            sections.append((f"告警規則 {name}", text))
    context = describe(alerts)
    task = (f"現在時間（UTC）：{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n請分析以下告警：\n{context}")
    return context, task, sections


def handle(alerts):
    alerts = [a for a in alerts if not known.known(a["labels"])]   # 等待期間可能已被其他事件涵蓋
    alerts = drop_gone(alerts)
    if not alerts:
        return
    context, task, sections = prepare(alerts)
    level = "嚴重" if any(a["labels"].get("severity") == "critical" for a in alerts) else "警告"
    first = alerts[0]["labels"]
    done, result = report(f"{first.get('alertname')} {where(first)}".strip(), level, context, task, sections,
                          lambda: bool(drop_gone(alerts)))
    if done:
        known.record([a["labels"] for a in alerts], related(result))


def alerting_now():
    """目前告警中的對象，巡檢時略過，避免同一件事分析兩次。"""
    return [lb for lb, _ in clients.query_metrics('ALERTS{alertstate=~"pending|firing"}')]


def covered(labels, alerts):
    ns, pod = labels.get("namespace"), labels.get("pod") or ""
    for a in alerts:
        if ns and a.get("namespace") == ns:
            if pod and a.get("pod") == pod:
                return True
            if not pod and labels.get("container") and a.get("container") == labels["container"]:
                return True
            if pod and any(a.get(k) and pod.startswith(a[k] + "-") for k in collect.WORKLOADS):
                return True
        elif not ns and labels.get("instance") and a.get("instance") == labels["instance"]:
            return True
    return False


def patrol():
    """執行巡檢查詢，排除已經在告警的項目，有新異常才分析。"""
    stats["patrols"] += 1
    found = []
    try:
        alerts = alerting_now()
    except Exception as e:
        log.error("讀取告警狀態失敗: %s", e)
        alerts = []
    for c in collect.load_queries().get("patrol", []):
        try:
            rows = clients.query_metrics(c["query"])
        except Exception as e:
            log.error("巡檢查詢失敗 %s: %s", c["title"], e)
            stats["patrol_failed"] += 1
            continue
        for labels, value in rows:
            if excluded(labels) or covered(labels, alerts):
                continue
            if not known.known(labels) and not patrol_known.known(labels) and not collect.gone(labels):
                found.append((c["title"], labels, value))
    if not found:
        log.info("巡檢完成，沒有新的異常")
        return 0
    stats["patrol_findings"] += len(found)
    by = {}
    for title, labels, value in found:
        by.setdefault(title, []).append((labels, value))
    context = "\n\n".join(f"{t}：\n{collect.fmt_metrics(r, 15)}" for t, r in by.items())
    queries, sections = collect.load_queries(), []
    for title, labels, _ in found[:4]:
        _, part = collect.collect({"labels": labels}, queries)
        sections += [(f"{labels.get('pod') or labels.get('container') or labels.get('node') or ''} {t}".strip(), x) for t, x in part]
    done, result = report(f"巡檢發現 {len(found)} 項異常", "巡檢", context,
                          f"現在時間（UTC）：{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
                          f"定時巡檢發現以下異常，請判斷哪些需要處理、哪些可能互相有關：\n{context}", sections)
    if done:
        patrol_known.record([lb for _, lb, _ in found])
        if not result or result.get("needs_action") is not False:
            known.record([lb for _, lb, _ in found], related(result), level=2)   # 已寄信，後續相同告警不再寄
    return len(found)


def worker():
    next_patrol = time.monotonic() + 60
    while True:
        try:
            alerts = batches.due()
            if alerts:
                handle(alerts)
            elif settings.PATROL_INTERVAL > 0 and time.monotonic() >= next_patrol:
                next_patrol = time.monotonic() + settings.PATROL_INTERVAL
                patrol()
            else:
                time.sleep(1)
        except Exception:
            log.exception("處理失敗")


class Handler(BaseHTTPRequestHandler):
    def _reply(self, code, body, ctype="application/json"):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/healthz":
            self._reply(200, '{"status":"ok"}')
        elif self.path == "/metrics":
            lines = [f"ai_agent_{k}_total {v}" for k, v in stats.items()] + [f"ai_agent_queue_length {len(batches)}"]
            self._reply(200, "\n".join(lines) + "\n", "text/plain")
        else:
            self._reply(404, '{"error":"not found"}')

    def do_POST(self):
        if self.path != "/alerts":
            return self._reply(404, '{"error":"not found"}')
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if size > 5_000_000:
                return self._reply(413, '{"error":"too large"}')
            n = accept(json.loads(self.rfile.read(size)))
        except (ValueError, AttributeError, TypeError) as e:
            return self._reply(400, json.dumps({"error": str(e)}))
        self._reply(200, json.dumps({"queued": n}))

    def log_message(self, *args):
        pass


def main():
    for name in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        logging.addLevelName(getattr(logging, name), name.lower())  # 小寫，與 log 規則的等級判斷一致
    logging.basicConfig(level=logging.INFO, format="level=%(levelname)s msg=%(message)s")
    missing = [k for k in ("LLM_URL", "LLM_MODEL", "LLM_API_KEY", "SMTP_USER", "SMTP_PASSWORD", "MAIL_TO") if not getattr(settings, k)]
    if missing:
        raise SystemExit("缺少設定: " + ", ".join(missing))
    collect.load_queries()
    threading.Thread(target=worker, daemon=True).start()
    log.info("AI agent 啟動 model=%s patrol=%ss", settings.LLM_MODEL, settings.PATROL_INTERVAL)
    ThreadingHTTPServer(("", settings.PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
