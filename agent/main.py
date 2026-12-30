"""進入點：接收 Alertmanager webhook、定時巡檢、依序分析並寄信。"""
import calendar
import fnmatch
import json
import logging
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import analyze
import clients
import cluster
import collect
import k8s
import notify
import orphan
import settings
import tz
from incidents import Incidents, names, scope, where
from mask import mask

log = logging.getLogger("agent")
stats = {"alerts_received": 0, "alerts_skipped": 0, "analysis_ok": 0, "analysis_failed": 0, "no_action": 0, "target_gone": 0,
         "mail_sent": 0, "mail_failed": 0, "patrols": 0, "patrol_failed": 0, "patrol_findings": 0}
known = Incidents(settings.DEDUPE_SECONDS)
patrol_known = Incidents(settings.PATROL_REPEAT_SECONDS)


class Batcher:
    """同一叢集、同一 namespace 的告警先累積 wait 秒，再一起交給 worker。"""
    def __init__(self, wait, clock=time.monotonic):
        self.wait, self.clock, self.groups, self.lock = wait, clock, {}, threading.Lock()

    def add(self, alert):
        lb = alert["labels"]
        key = (*scope(lb), "" if where(lb) else "/".join(sorted(names(lb))))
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
llm = {"up": None, "at": None, "error": ""}   # 最近一次 LLM 檢查的結果；at 是 None 代表檢查沒有啟用
analyzing = threading.Event()
SKIP_LOG_SECONDS = 3600
PATROL_GROUPS = 6    # 一次巡檢最多分成幾組來分析
STILL_BROKEN_SECONDS = 600
SKIP_LOG_NAMES = ("pod", "deployment", "statefulset", "daemonset", "job_name", "persistentvolumeclaim", "service",
                  "horizontalpodautoscaler", "container", "node", "instance")
skip_logged, skip_lock = {}, threading.Lock()   # 略過的告警上次寫 log 的時間
mismatch = []   # 最近一次比對出來、名稱不一致的設定


def excluded(labels):
    """EXCLUDE_NAMESPACES 支援萬用字元，例如 test-*。"""
    return any(fnmatch.fnmatchcase(labels.get("namespace") or "", p) for p in settings.EXCLUDE_NAMESPACES)


def log_skip(labels, reason):
    """略過告警時留一行 log。Alertmanager 會重送還在觸發的告警，同一個告警一小時內只寫一次。"""
    now, key = time.monotonic(), json.dumps(labels, sort_keys=True)
    with skip_lock:
        for k in [k for k, at in skip_logged.items() if now - at >= SKIP_LOG_SECONDS]:
            del skip_logged[k]
        if key in skip_logged:
            return
        skip_logged[key] = now
    name = next((labels[k] for k in SKIP_LOG_NAMES if labels.get(k)), "")
    log.info("略過告警 alert=%s target=%s reason=%s", labels.get("alertname"), "/".join(x for x in (where(labels), name) if x) or "-", reason)


def accept(payload):
    """接收 webhook，略過已處理過的事件，回傳排入的告警數。"""
    n = 0
    for a in payload.get("alerts", []):
        lb = a.get("labels") or {}
        if a.get("status") != "firing":
            continue
        stats["alerts_received"] += 1
        skip = "namespace 被排除" if excluded(lb) else "同一件事已處理過" if known.known(lb) else ""
        if skip:
            stats["alerts_skipped"] += 1
            log_skip(lb, skip)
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


def report(fallback_title, level, context, task, sections, still_needed=None, leftover=None, alerts=()):
    """分析並寄信，回傳 (是否處理完成, 結論)。LLM 失敗時仍寄出查到的原始資料。

    leftover：orphan.inspect 的結果。不論它有沒有內容，AI 自己寫的「刪除告警規則」都會被拿掉；確定是殘留規則時由程式加上步驟。"""
    result, steps, start = None, [], time.monotonic()
    analyzing.set()
    try:
        result, steps = analyze.analyze(task, sections, knowledge(), orphan.removal_errors)
        result = orphan.finish(result, leftover, alerts)
        stats["analysis_ok"] += 1
    except Exception as e:
        stats["analysis_failed"] += 1
        log.error("AI 分析失敗: %s", e)
    finally:
        analyzing.clear()
    title = notify.label_names(str((result or {}).get("title") or fallback_title), sections)
    log.info("分析完成 title=%r ok=%s steps=%d sec=%.1f", mask(title), bool(result), len(steps), time.monotonic() - start)
    if not result and leftover and leftover["steps"]:   # AI 失敗時，程式查到的做法仍然要寄出去
        sections = sections + [("系統建議的做法（確定不再使用這個服務才執行）", "\n".join(
            x["step"] + ("\n" + x["command"] if x.get("command") else "") for x in leftover["steps"]))]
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
    c = cluster.current() or notify.NO_CLUSTER
    text, page = notify.render(title, context, result, sections, cluster.current())
    subject = f"[{level}][{c}] " + notify.unify_terms(mask(title if result else f"AI 分析失敗：{title}"))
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


def locations(labels_list, limit=5):
    """告警對象的位置，放進信件與 LLM 的資料。"""
    out, prefix = [], f"叢集 {cluster.current()}" if cluster.current() else notify.NO_CLUSTER
    for lb in labels_list[:20]:
        try:
            x = collect.locate(lb)
        except Exception:   # 查不到不影響分析
            x = ""
        x = f"{prefix} / {x}" if x else prefix
        if x not in out:
            out.append(x)
    if len(out) > 1:
        out = [x for x in out if x != prefix]
    return "\n".join(out[:limit] + [f"…另有 {len(out) - limit} 個"] * (len(out) > limit))


def place_sections(labels_list):
    """對象位置；查不到 K8s 狀態時加上提醒，讓收信的人知道分析依據不完整。"""
    out = [(notify.PLACE, locations(labels_list))]
    if not cluster.current():
        return out + [(notify.NOTE, "這個告警規則沒有保留 cluster 標籤，所屬叢集由 AI 判斷，執行指令前請先確認。建議在規則的 by (...) 加上 cluster。")]
    try:
        clients.k8s_state("namespace")
    except Exception as e:
        log.warning("查不到 K8s 狀態: %s", e)
        out.append((notify.NOTE, f"查不到 K8s 物件與 Events，這次只根據 metrics 和 log 分析，結果可能不完整。原因：{e}"))
    return out


def cluster_hint():
    c = cluster.current()
    if c:
        return f"叢集：{c}（所有查詢都只會看到這個叢集的資料；K8s 狀態約每分鐘更新一次）\n"
    return f"這個告警沒有標示叢集，現有叢集：{'、'.join(sorted(cluster.known()))}。呼叫工具時用 cluster 參數指定叢集，找出是哪一個，並在 summary 寫明。\n"


def _tag(labels):
    return "/".join(sorted(names(labels), key=len)[-1:])


def data_note(sections, skipped=()):
    """資料沒有看完時（log 太多、對象太多），在信裡說明，收信的人才知道結論的依據不完整。"""
    out = [f"- {t}：{line[len(collect.NOTE_MARK):]}" for t, x in sections for line in x.splitlines() if line.startswith(collect.NOTE_MARK)]
    skipped = list(dict.fromkeys(skipped))
    if skipped:
        out.append(f"- 對象太多，這 {len(skipped)} 個只看了告警內容，沒有查它們的狀態和 log：{'、'.join(skipped[:10])}" + "…" * (len(skipped) > 10))
    return [(notify.NOTE, "AI 沒有看完所有資料，結論可能有遺漏：\n" + "\n".join(out[:12]))] if out else []


def leftover_rules(alerts, queries):
    """告警是不是服務移除後留下的規則造成的（見 orphan.py）。查詢失敗只是少了這段資料，不影響原本的分析。"""
    try:
        found = orphan.inspect(alerts, queries)
    except Exception as e:
        log.warning("殘留規則檢查失敗: %s", e)
        return None
    if found["sections"]:
        log.info("殘留規則檢查 alerts=%s mode=%s removable=%s", ",".join(sorted({a["labels"].get("alertname", "") for a in alerts})),
                 found["mode"] or "-", ",".join(sorted(found["alerts"])) or "-")
    return found


def prepare(alerts):
    """收集資料，回傳 (告警說明, 給 LLM 的任務, 基本資料)。"""
    return _prepare(alerts)[:3]


def _prepare(alerts):
    """prepare 加上殘留規則的檢查結果。"""
    queries, sections = collect.load_queries(), place_sections([a["labels"] for a in alerts])
    picked, data = samples(alerts), []
    for a in picked:
        kind, part = collect.collect(a, queries, 9000 // min(len(picked), 2))
        tag = _tag(a["labels"])
        data += [(f"{tag} {t}".strip(), x) for t, x in part]
        log.info("收集資料 alert=%s kind=%s target=%s sections=%d", a["labels"].get("alertname"), kind, tag, len(part))
    done = {_tag(a["labels"]) for a in picked}
    leftover = leftover_rules(alerts, queries)
    sections += (leftover["sections"] if leftover else []) + data_note(data, [t for t in (_tag(a["labels"]) for a in alerts) if t not in done]) + data
    first = {}
    for a in alerts:
        first.setdefault(a["labels"].get("alertname"), a["labels"])
    for labels in list(first.values())[:4]:
        try:
            text = collect.rule_section(labels)
        except Exception:   # 查不到規則不影響分析
            text = ""
        if text:
            sections.append((f"告警規則 {labels.get('alertname')}", text))
    context = describe(alerts)
    task = (f"現在{tz.label()}：{tz.now_text()}\n{cluster_hint()}請分析以下告警：\n{context}")
    return context, task, sections, leftover


def handle(alerts):
    """alerts 都屬於同一個叢集。"""
    with cluster.use(cluster.of(alerts[0]["labels"])):
        _handle(alerts)


def _handle(alerts):
    for a in alerts:
        if known.known(a["labels"]):   # 等待期間可能已被其他事件涵蓋
            log_skip(a["labels"], "同一件事已處理過")
    alerts = [a for a in alerts if not known.known(a["labels"])]
    alerts = drop_gone(alerts)
    if not alerts:
        return
    context, task, sections, leftover = _prepare(alerts)
    level = "嚴重" if any(a["labels"].get("severity") == "critical" for a in alerts) else "警告"
    first = alerts[0]["labels"]
    done, result = report(f"{first.get('alertname')} {where(first)}".strip(), level, context, task, sections,
                          lambda: bool(drop_gone(alerts)), leftover, alerts)
    if done:
        known.record([a["labels"] for a in alerts], related(result))
        if leftover and leftover["mode"]:   # 同一份殘留規則的其他告警已經寫在這封信裡，不再各寄一封
            for labels in leftover["covered"]:
                known.record([{"cluster": cluster.current() or "", **labels}])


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
    """每個叢集分開巡檢。回傳發現的異常數。"""
    stats["patrols"] += 1
    total = 0
    for name in sorted(cluster.known(10)) or [""]:   # 用最新的清單：剛改名的叢集不會用舊名稱再巡檢一次
        with cluster.use(name):
            total += _patrol(name)
    return total


def _patrol(name):
    """執行巡檢查詢，排除已經在告警的項目，有新異常才分析。"""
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
            labels = {**labels, "cluster": name} if name else labels
            if excluded(labels) or covered(labels, alerts):
                continue
            if not known.known(labels) and not patrol_known.known(labels) and not collect.gone(labels):
                found.append((c["title"], labels, value))
    if not found:
        log.info("巡檢完成，沒有新的異常 cluster=%s", name)
        return 0
    stats["patrol_findings"] += len(found)
    # 現在還壞著的，每個 namespace 分開分析；已經恢復的（例如控制面短暫中斷造成的一輪重啟）合成一組。
    # 這樣真正壞掉的那一個有自己的資料和信，不會被一堆短暫的異常蓋掉。
    by = {}
    for item in found:
        by.setdefault(where(item[1]) if _broken_now(item[1]) else None, []).append(item)
    recovered = by.pop(None, [])
    groups = [by[k] for k in sorted(by)]
    if len(groups) >= PATROL_GROUPS:   # 太多時最後幾組合併，避免一次巡檢分析太久
        groups = groups[:PATROL_GROUPS - 2] + [[x for g in groups[PATROL_GROUPS - 2:] for x in g]]
    for group in groups + [recovered] * bool(recovered):
        _patrol_report(group, [x for x in found if x not in group], group is recovered)
    return len(found)


def _broken_now(labels):
    """巡檢發現的 Pod 現在是不是還有問題。不是 Pod 或查不到狀態時，一律當作還有。

    反覆退出的 container 在兩次退出之間是 Ready 的，只看 Ready 會把它當成已經恢復，所以 10 分鐘內退出過也算。
    """
    if not labels.get("pod") or not labels.get("namespace"):
        return True
    try:
        pod = k8s.fetch("pod", labels["namespace"], labels["pod"])
        if k8s.unhealthy(pod):
            return True
        for cs in pod.get("status", {}).get("initContainerStatuses", []) + pod.get("status", {}).get("containerStatuses", []):
            ended = ((cs.get("lastState") or {}).get("terminated") or {}).get("finishedAt") or ""
            if ended and time.time() - calendar.timegm(time.strptime(ended[:19], "%Y-%m-%dT%H:%M:%S")) < STILL_BROKEN_SECONDS:
                return True
        return False
    except Exception:
        return True


def _patrol_text(found, limit=15):
    by = {}
    for title, labels, value in found:
        by.setdefault(title, []).append((labels, value))
    return "\n\n".join(f"{t}：\n{collect.fmt_metrics(r, limit)}" for t, r in by.items())


def _patrol_report(found, others, recovered=False):
    """分析一組巡檢結果並寄信；others 是同一次巡檢的其他發現，只當成背景告訴 LLM。"""
    context = _patrol_text(found)
    queries, sections = collect.load_queries(), place_sections([lb for _, lb, _ in found])
    data, tag = [], lambda lb: lb.get("pod") or lb.get("container") or lb.get("node") or lb.get("instance") or ""
    for title, labels, _ in found[:4]:
        _, part = collect.collect({"labels": labels}, queries, 9000 // min(len(found), 2))
        data += [(f"{tag(labels)} {t}".strip(), x) for t, x in part]
    sections += data_note(data, [tag(lb) for _, lb, _ in found[4:] if tag(lb)]) + data
    task = (f"現在{tz.label()}：{tz.now_text()}\n{cluster_hint()}"
            f"定時巡檢發現以下異常，請判斷哪些需要處理、哪些可能互相有關：\n{context}")
    if recovered:
        task += "\n\n上面這些 Pod 現在都已經恢復正常。"
    if others:
        task += ("\n\n同一次巡檢還發現下面這些，會另外分析，這裡只當背景（例如判斷是不是同一時間的共同原因），"
                 "不要把它們寫進結論的解決方法：\n" + _patrol_text(others, 8))
    done, result = report(f"巡檢發現 {len(found)} 項異常", "巡檢", context, task, sections)
    if done:
        patrol_known.record([lb for _, lb, _ in found])
        if not result or result.get("needs_action") is not False:
            known.record([lb for _, lb, _ in found], related(result), level=2)   # 已寄信，後續相同告警不再寄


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


def check_llm():
    """確認 LLM 可用並記下結果，供 AIAgentLLMDown 告警使用。分析進行中先等它結束，不跟它搶 LLM；最多等一個間隔。"""
    for _ in range(settings.LLM_CHECK_INTERVAL):
        if not analyzing.is_set():
            break
        time.sleep(1)
    try:
        clients.llm_check()
        up, error = 1, ""
    except Exception as e:
        up, error = 0, str(e) or type(e).__name__
    if (up, error) != (llm["up"], llm["error"]):   # 狀態改變才寫 log，避免每次檢查都洗版
        if up:
            log.info("LLM 檢查正常 model=%s", settings.LLM_MODEL)
        else:
            log.warning("LLM 檢查失敗 model=%s: %s", settings.LLM_MODEL, mask(error))
    llm.update(up=up, at=time.monotonic(), error=error)


def llm_watch():
    """獨立的執行緒，LLM 再慢也不會卡住告警分析。"""
    llm["at"] = time.monotonic()
    while True:
        try:
            check_llm()
        except Exception:
            log.exception("LLM 檢查失敗")
        time.sleep(settings.LLM_CHECK_INTERVAL)


def llm_metrics():
    """ai_agent_llm_up：1 可用、0 不可用。檢查太久沒有結果（卡住）也算不可用，不會一直停在舊的 1。"""
    if llm["at"] is None:
        return []
    stale = time.monotonic() - llm["at"] > 3 * settings.LLM_CHECK_INTERVAL + settings.LLM_CHECK_TIMEOUT
    if llm["up"] and not stale:
        return ["ai_agent_llm_up 1"]
    if llm["up"] is None and not stale:   # 剛啟動，第一次檢查還沒做完
        return []
    reason = "檢查沒有回應" if stale else re.sub(r"[\\\s]+", " ", mask(llm["error"]).replace('"', "'")).strip()[:150]
    return ["ai_agent_llm_up 0", f'ai_agent_llm_check_failed{{reason="{reason}"}} 1']


def state_age():
    """各叢集的 K8s 狀態多久沒更新，供 K8sStateStale 告警使用。"""
    try:
        return [f'ai_agent_k8s_state_age_seconds{{target_cluster="{c}"}} {max(0, time.time() - at):.0f}' for c, (at, _) in clients.k8s_sync().items()]
    except clients.QueryError:
        return []


def watch_names():
    """每分鐘比對各叢集的名稱，結果供 AIAgentClusterNameConflict 告警使用。獨立的執行緒，查詢再慢也不會卡住 /metrics。"""
    while True:
        try:
            wrong = cluster.mismatches()
            if wrong and wrong != mismatch:
                log.warning("叢集名稱不一致 %s", " ".join(f"{who}={name}，metrics={metrics}" for who, name, metrics in wrong))
            elif mismatch and not wrong:
                log.info("叢集名稱已經一致")
            mismatch[:] = wrong
        except Exception:
            log.exception("比對叢集名稱失敗")
        time.sleep(60)


def mismatch_metrics():
    return [f'ai_agent_cluster_name_mismatch{{component="{who}", name="{name}", metrics_name="{metrics}"}} 1' for who, name, metrics in mismatch]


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
            lines = [f"ai_agent_{k}_total {v}" for k, v in stats.items()] + [f"ai_agent_queue_length {len(batches)}"] + llm_metrics() + state_age() + mismatch_metrics()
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
    missing = [k for k in ("LLM_URL", "LLM_MODEL", "LLM_API_KEY", "SMTP_USER", "SMTP_PASSWORD", "MAIL_TO", "CLUSTER_NAME") if not getattr(settings, k)]
    if missing:
        raise SystemExit("缺少設定: " + ", ".join(missing))
    if not cluster.VALID.match(settings.CLUSTER_NAME):
        raise SystemExit("CLUSTER_NAME 格式不正確，只能使用英數字、-、_、.")
    if settings.SMTP_TLS_SKIP_VERIFY:
        log.warning("SMTP_TLS_SKIP_VERIFY=true，寄信時不驗證 SMTP server 的憑證")
    collect.load_queries()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=watch_names, daemon=True).start()
    if settings.LLM_CHECK_INTERVAL > 0:
        threading.Thread(target=llm_watch, daemon=True).start()
    log.info("AI agent 啟動 cluster=%s model=%s patrol=%ss", settings.CLUSTER_NAME, settings.LLM_MODEL, settings.PATROL_INTERVAL)
    ThreadingHTTPServer(("", settings.PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
