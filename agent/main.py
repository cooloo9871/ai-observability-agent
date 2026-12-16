"""進入點：接收 Alertmanager webhook、定時巡檢、依序分析並寄信。"""
import json
import logging
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import analyze
import clients
import collect
import notify
import settings
from mask import mask

log = logging.getLogger("agent")
jobs = queue.Queue(maxsize=100)
stats = {"alerts_received": 0, "alerts_skipped": 0, "analysis_ok": 0, "analysis_failed": 0,
         "mail_sent": 0, "mail_failed": 0, "patrols": 0, "patrol_failed": 0, "patrol_findings": 0}


class Dedupe:
    """同一個 key 在 ttl 秒內只放行一次。"""
    def __init__(self, ttl, clock=time.monotonic):
        self.ttl, self.clock, self.seen, self.lock = ttl, clock, {}, threading.Lock()

    def first(self, key):
        with self.lock:
            now = self.clock()
            self.seen = {k: t for k, t in self.seen.items() if now - t < self.ttl}
            if key in self.seen:
                return False
            self.seen[key] = now
            return True

    def forget(self, key):
        with self.lock:
            self.seen.pop(key, None)


alert_dedupe = Dedupe(settings.DEDUPE_SECONDS)
patrol_dedupe = Dedupe(settings.PATROL_REPEAT_SECONDS)


def alert_key(alert):
    """同一 namespace 的同類告警視為同一件事。"""
    lb = alert.get("labels", {})
    where = lb.get("namespace") or lb.get("node") or lb.get("instance") or ""
    return lb.get("alertname", "?"), where


def accept(payload):
    """把 webhook 內容依 key 分組後排入佇列，回傳排入的數量。"""
    groups = {}
    for a in payload.get("alerts", []):
        if a.get("status") != "firing":
            continue
        stats["alerts_received"] += 1
        if a.get("labels", {}).get("namespace") in settings.EXCLUDE_NAMESPACES:
            stats["alerts_skipped"] += 1
            continue
        groups.setdefault(alert_key(a), []).append(a)
    n = 0
    for key, alerts in groups.items():
        if not alert_dedupe.first(key):
            stats["alerts_skipped"] += len(alerts)
            continue
        try:
            jobs.put_nowait((key, alerts))
            n += 1
        except queue.Full:
            alert_dedupe.forget(key)
            log.error("佇列已滿，略過 %s", key)
    return n


def knowledge():
    try:
        with open(settings.KNOWLEDGE_FILE) as f:
            return f.read()
    except OSError:
        return ""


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


def report(subject, title, context, task, sections):
    """分析並寄信。LLM 失敗時仍寄出查到的原始資料。"""
    result, steps = None, []
    start = time.monotonic()
    try:
        result, steps = analyze.analyze(task, sections, knowledge())
        stats["analysis_ok"] += 1
    except Exception as e:
        stats["analysis_failed"] += 1
        log.error("AI 分析失敗: %s", e)
        subject = subject.replace("[AI 分析]", "[AI 分析失敗]").replace("[AI 巡檢]", "[AI 巡檢，分析失敗]")
    log.info("分析完成 subject=%r ok=%s steps=%d sec=%.1f", subject, bool(result), len(steps), time.monotonic() - start)
    if result:
        log.info("分析結論 %s", mask(json.dumps({"subject": subject, "result": result, "steps": steps}, ensure_ascii=False)))
    text, page = notify.render(title, context, result, steps, sections)
    for attempt in range(3):
        try:
            notify.send(subject, text, page)
            stats["mail_sent"] += 1
            return True
        except Exception as e:
            log.error("寄信失敗（第 %d 次）: %s", attempt + 1, e)
            time.sleep(5 * (attempt + 1))
    stats["mail_failed"] += 1
    return False


def handle(alerts):
    name, where = alert_key(alerts[0])
    queries, sections = collect.load_queries(), []
    for a in alerts[:3]:  # 同類告警取前 3 個當樣本
        kind, part = collect.collect(a, queries)
        tag = next((a["labels"][k] for k in ("pod", "deployment", "statefulset", "daemonset", "job_name",
                                             "persistentvolumeclaim", "container", "service", "node", "instance")
                    if a["labels"].get(k)), "")
        sections += [(f"{tag} {t}".strip(), x) for t, x in part]
        log.info("收集資料 alert=%s kind=%s target=%s sections=%d", name, kind, tag, len(part))
    context = describe(alerts)
    return report(f"[AI 分析] {name} {where}".strip(), f"{name} {where}".strip(), context,
                  f"現在時間（UTC）：{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n請分析以下告警：\n{context}", sections)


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
    found, keys = [], []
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
            if labels.get("namespace") in settings.EXCLUDE_NAMESPACES or covered(labels, alerts):
                continue
            key = (c["title"],) + tuple(sorted((k, v) for k, v in labels.items() if k != "__name__"))
            if patrol_dedupe.first(key):
                keys.append(key)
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
    ok = report(f"[AI 巡檢] 發現 {len(found)} 項異常", f"定時巡檢發現 {len(found)} 項異常", context,
                f"現在時間（UTC）：{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
                f"定時巡檢發現以下異常，請判斷哪些需要處理、哪些可能互相有關：\n{context}", sections)
    if not ok:
        for k in keys:
            patrol_dedupe.forget(k)
    return len(found)


def worker():
    while True:
        key, alerts = jobs.get()
        try:
            if key == "patrol":
                patrol()
            elif not handle(alerts):
                alert_dedupe.forget(key)
        except Exception:
            log.exception("處理失敗 %s", key)
            if key != "patrol":
                alert_dedupe.forget(key)


def patrol_timer():
    time.sleep(60)
    while True:
        try:
            jobs.put_nowait(("patrol", None))
        except queue.Full:
            log.error("佇列已滿，略過這次巡檢")
        time.sleep(settings.PATROL_INTERVAL)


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
            lines = [f"ai_agent_{k}_total {v}" for k, v in stats.items()] + [f"ai_agent_queue_length {jobs.qsize()}"]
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
    if settings.PATROL_INTERVAL > 0:
        threading.Thread(target=patrol_timer, daemon=True).start()
    log.info("AI agent 啟動 model=%s patrol=%ss", settings.LLM_MODEL, settings.PATROL_INTERVAL)
    ThreadingHTTPServer(("", settings.PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
