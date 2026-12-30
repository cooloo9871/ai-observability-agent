"""第一段：依告警的 label 判斷對象類型，執行固定的查詢範本。不認識任何特定服務。"""
import re
import tomllib

import clients
import k8s
import settings
import tz
from mask import secret_name

SAFE = re.compile(r"^[\w.:/-]{1,253}$")
WORKLOADS = ("deployment", "statefulset", "daemonset")
KIND_TEXT = {"deployment": "Deployment", "statefulset": "StatefulSet", "daemonset": "DaemonSet", "replicaset": "ReplicaSet", "job": "Job",
             "pod": "Pod", "service": "Service", "horizontalpodautoscaler": "HPA", "persistentvolumeclaim": "PVC"}


def load_queries():
    with open(settings.QUERIES_FILE, "rb") as f:
        return tomllib.load(f)


def _deleted(kind, ns, name):
    """已刪除或正在刪除。查不到狀態時一律當作還在，寧可多寄也不漏掉。"""
    try:
        return bool(k8s.fetch(kind, ns, name)["metadata"].get("deletionTimestamp"))
    except clients.QueryError as e:
        return "HTTP 404" in str(e)
    except Exception:
        return False


def _still_firing(labels):
    match = ",".join(f'{k}="{v}"' for k, v in sorted(labels.items())
                     if k in ("alertname", "namespace", *WORKLOADS, "job_name", "horizontalpodautoscaler", "persistentvolumeclaim", "service"))
    try:
        return bool(clients.query_metrics('ALERTS{alertstate="firing",' + match + "}"))
    except Exception:
        return True


def gone(labels):
    """告警對象已被刪除，不需要再分析。

    Pod 和 container 的告警：對象不在就略過，換新的 Pod 後仍有問題會有新的告警。
    其他告警：可能就是在通知「服務不見了」（例如 absent()），所以還要確認告警已經解除。
    """
    if any(x and not SAFE.match(x) for k, x in labels.items() if k in ("namespace", "pod")):
        return False
    if labels.get("alertname") == "PodStuckTerminating" or labels.get("alert_target") == "node" or not labels.get("namespace"):
        return False
    kind, v = target_of(labels)
    ns = v["namespace"]
    ns_gone = _deleted("namespace", None, ns)
    if kind == "pod":
        return ns_gone or _deleted("pod", ns, v["pod"])
    if kind == "container":
        return ns_gone
    if not ns_gone:
        name = {"workload": ("workload_kind", "workload"), "hpa": (None, "horizontalpodautoscaler"), "pvc": (None, "persistentvolumeclaim")}.get(kind)
        if not name or not _deleted(v.get(name[0]) or name[1], ns, v[name[1]]):
            return False
    return not _still_firing(labels)


def render(template, values):
    """把 $name 換成值；缺少任何一個值就回傳 None（跳過這條查詢）。"""
    missing = []

    def sub(m):
        v = values.get(m.group(1))
        if not v:
            missing.append(m.group(1))
            return ""
        return v
    out = re.sub(r"\$([a-z_]+)", sub, template)
    return None if missing else out


def target_of(labels):
    """label -> (對象類型, 查詢用的值)。順序代表優先權，越具體越前面。"""
    v = {k: x for k, x in labels.items() if SAFE.match(x or "")}
    if v.get("persistentvolumeclaim"):
        return "pvc", v
    for k in WORKLOADS:
        if v.get(k):
            return "workload", {**v, "workload": v[k], "workload_kind": k}
    if v.get("job_name"):
        return "workload", {**v, "workload": v["job_name"], "workload_kind": "job"}
    if v.get("horizontalpodautoscaler"):
        return "hpa", v
    if v.get("pod") and labels.get("alert_target") != "node":
        return "pod", v
    if v.get("node") or labels.get("alert_target") == "node":
        return "node", v
    if v.get("container") and v.get("namespace"):
        return "container", v
    if v.get("service") and v.get("namespace"):
        return "service", v
    if v.get("namespace"):
        return "namespace", v
    return "generic", v


_EPOCH_METRIC = re.compile(r"(_created|_time|_timestamp)(_seconds)?$")   # 值是 Unix 時間的指標，例如 kube_pod_created、node_boot_time_seconds


def fmt_metrics(rows, limit=20):
    drop = {"__name__", "cluster", "prometheus", "endpoint", "uid", "id", "name", "image"}
    out = []
    for labels, value in rows[:limit]:
        tag = ",".join(f"{k}={x}" for k, x in sorted(labels.items()) if k not in drop)
        when = ""
        if _EPOCH_METRIC.search(labels.get("__name__", "")) and 946684800 <= value < 4102444800:   # 2000 到 2100 年
            when = f"（{tz.at(value)}）"     # 6 位有效數字只準到小時，LLM 也不該自己換算
        out.append(f"{{{tag}}} {value:.6g}{when}")
    if len(rows) > limit:
        out.append(f"…另有 {len(rows) - limit} 筆")
    return "\n".join(out) or "（無資料）"


LOG_META = {"_time", "_msg", "_stream", "_stream_id", "level", "output_stream"}
NOTE_MARK = "※ "   # 以此開頭的行代表資料沒有看完，main 會整理進信件的「注意」
_WORD = re.compile(r"[^\W\d_]{2,}")
_VARIABLE = re.compile(r"\b[0-9a-fA-F-]{8,}\b|\d+")


def _cut(text, limit):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "…"


def _log_fields(r):
    """一筆 log 在 _msg 以外的欄位，句子類的排前面。

    結構化 log 的錯誤內容常常不在 _msg（例如 _msg 只是固定字樣，訊息放在巢狀欄位），所以每個欄位都要看，
    不認特定的欄位名稱。kubernetes.* 是收集器加的，只有 Pod 與 container 名稱會放進開頭。
    """
    pod = r.get("kubernetes.pod_name", "")
    items = [(k, "***" if secret_name(k) else str(v)) for k, v in r.items()
             if k not in LOG_META and not k.startswith("kubernetes.") and str(v).strip() and str(v) != pod]
    text = [(k, v) for k, v in items if len(v.split()) >= 2 and len(_WORD.findall(v)) >= 2]   # 至少兩個字的句子；ID 和時間不算
    return text, [(k, v) for k, v in items if (k, v) not in text]


def _log_line(r):
    text, other = _log_fields(r)
    who = "/".join(x for x in (r.get("kubernetes.pod_name", ""), r.get("kubernetes.container_name", "")) if x)
    parts = [x for x in (who, r.get("level", ""), _cut(r.get("_msg", ""), 500)) if x]
    parts += [f"{k}={_cut(v, 300)}" for k, v in text]
    return " ".join(parts) + (" " + _cut(" ".join(f"{k}={_cut(v, 80)}" for k, v in other), 300) if other else "")


def _log_key(r):
    """內容相同（只差在數字、ID、時間）的 log 會得到同一個 key。"""
    text, _ = _log_fields(r)
    raw = " ".join([r.get("kubernetes.container_name", ""), r.get("level", ""), str(r.get("_msg", ""))[:300]] + [v[:200] for _, v in text])
    return _VARIABLE.sub("N", raw)


def fmt_logs(rows, limit=9000, order="time", fetch_limit=None):
    """把查到的 log 整理成給 LLM 的文字：內容相同的合併成一行並標上次數，超過長度就整行捨棄並說明。

    order="time"：照時間，新的在前；order="count"：出現次數多的在前。fetch_limit 是查詢的筆數上限，查滿代表還有更早的沒看。
    """
    groups = {}
    for r in rows:
        g = groups.setdefault(_log_key(r), {"n": 0, "row": r, "first": r.get("_time", "")})
        g["n"] += 1
        if r.get("_time", "") > g["row"].get("_time", ""):
            g["row"] = r
        g["first"] = min(g["first"], r.get("_time", ""))
    found = list(groups.values())
    if order == "count":
        found.sort(key=lambda g: (-g["n"], g["row"].get("_time", "")))
    else:
        found.sort(key=lambda g: g["row"].get("_time", ""), reverse=True)
    out, size = [], 0
    for g in found:
        head = g["row"].get("_time", "")
        if g["n"] > 1:
            head = f"×{g['n']} 最近 {head} 最早 {g['first']}"
        line = f"{head} {_log_line(g['row'])}".strip()
        if size + len(line) > limit and out:
            break
        out.append(line)
        size += len(line) + 1
    notes = []
    if len(out) < len(found):
        notes.append(f"{NOTE_MARK}內容太長，還有 {len(found) - len(out)} 種 log 沒有列出")
    if fetch_limit and len(rows) >= fetch_limit:
        notes.append(f"{NOTE_MARK}這段時間的 log 超過 {fetch_limit} 筆，只看了最新的 {fetch_limit} 筆")
    return "\n".join(out + notes) or "（無資料）"


def _try(sections, title, fn):
    try:
        text = fn()
    except Exception as e:  # 單一查詢失敗不可中斷整個分析
        text = f"查詢失敗: {e}"
    if text:
        sections.append((title, text))


def _pods_text(pods):
    bad = [p for p in pods if k8s.unhealthy(p)]
    good = [p for p in pods if not k8s.unhealthy(p)]
    shown = bad[:6] + good[:max(0, 4 - len(bad))]
    return f"共 {len(pods)} 個 Pod，異常 {len(bad)} 個\n" + "\n".join(
        [k8s.pod_line(p) for p in shown] + [x for x in (k8s.pending_volumes(shown),) if x])


def _workload_text(kind, ns, name):
    obj = k8s.fetch(kind, ns, name)
    sel = k8s.selector_text(obj["spec"].get("selector", {}).get("matchLabels"))
    tpl = obj["spec"].get("template", {}).get("spec", {})
    text = f"{kind}/{name} status={k8s.dump(obj.get('status', {}), 1500)} replicas={obj['spec'].get('replicas')}"
    if tpl:
        text += "\nPod template=" + k8s.dump(tpl, 4000)
    if sel:
        text += "\n" + _pods_text(k8s.fetch("pod", ns, selector=sel))
        if kind == "deployment":
            rs = sorted(k8s.fetch("replicaset", ns, selector=sel),
                        key=lambda r: r["metadata"]["creationTimestamp"], reverse=True)[:3]
            for r in rs:
                images = [c["image"] for c in r["spec"]["template"]["spec"]["containers"]]
                text += (f"\n版本 {r['metadata']['name']} 建立於 {r['metadata']['creationTimestamp']} "
                         f"replicas={r['spec'].get('replicas')} images={images}")
    return text


def owner_of(pod, ns):
    """Pod -> (kind, name)，ReplicaSet 會再往上找到 Deployment。"""
    refs = pod["metadata"].get("ownerReferences") or []
    if not refs:
        return None
    kind, name = refs[0]["kind"].lower(), refs[0]["name"]
    if kind not in k8s.KINDS:   # 自訂資源（例如 operator 的物件）：保留原本的寫法並標出 API group，才不會被當成別的東西
        group = refs[0].get("apiVersion", "").rpartition("/")[0]
        kind = refs[0]["kind"] + (f"（{group} 的自訂資源）" if group else "")
    if kind == "replicaset":
        up = k8s.fetch("replicaset", ns, name)["metadata"].get("ownerReferences") or []
        if up:
            return up[0]["kind"].lower(), up[0]["name"]
    return kind, name


def _pods_of_container(ns, container):
    return [p for p in k8s.fetch("pod", ns) if any(c["name"] == container for c in p["spec"]["containers"] + p["spec"].get("initContainers", []))]


def _owners(pods, ns):
    """這些 Pod 所屬的上層物件（不重複）；同一個上層只查一次。"""
    out, seen = [], set()
    for p in pods:
        key = ((p["metadata"].get("ownerReferences") or [{}])[0]).get("name") or p["metadata"]["name"]
        if key in seen or len(seen) >= 8:
            continue
        seen.add(key)
        o = owner_of(p, ns) or ("pod", p["metadata"]["name"])
        if o not in out:
            out.append(o)
    return out


def locate(labels):
    """告警對象的完整位置，例如：namespace shop / Deployment api / Pod api-x / container app。直接查 K8s，不靠 LLM。"""
    kind, v = target_of(labels)
    if kind == "generic":
        return ""
    if kind == "node":
        v = node_from_instance(v)
        return f"Node {v.get('node') or v.get('instance', '')}".strip()
    ns, parts = v.get("namespace"), []
    if kind == "pod":
        parts = [("pod", v["pod"])]
        try:
            owner = owner_of(k8s.fetch("pod", ns, v["pod"]), ns)
            parts = [owner] * bool(owner) + parts
        except Exception:   # 查不到上層時只寫 Pod
            pass
    elif kind == "container":
        try:
            owners = _owners(_pods_of_container(ns, v["container"]), ns)
        except Exception:
            owners = []
        parts = [(k, "、".join(n for kk, n in owners if kk == k)) for k in dict.fromkeys(k for k, _ in owners)]
    elif kind == "workload":
        parts = [(v["workload_kind"], v["workload"])]
    elif kind in ("hpa", "pvc", "service"):
        key = {"hpa": "horizontalpodautoscaler", "pvc": "persistentvolumeclaim"}.get(kind, kind)
        parts = [(key, v[key])]
    if kind in ("pod", "container") and v.get("container"):
        parts.append(("container", v["container"]))
    return " / ".join(f"{KIND_TEXT.get(k, k)} {n}" for k, n in [("namespace", ns)] * bool(ns) + parts)


def k8s_sections(kind, v):
    out, ns = [], v.get("namespace")
    if kind == "pod":
        found = {}

        def pod():
            found["pod"] = k8s.fetch("pod", ns, v["pod"])
            return "\n".join(x for x in (k8s.pod_line(found["pod"]), k8s.pending_volumes([found["pod"]])) if x)
        _try(out, "Pod 狀態", pod)
        names = [v["pod"]]

        def owner():
            o = owner_of(found["pod"], ns) if found else None
            if not o or o[0] not in WORKLOADS:
                return ""
            names.append(o[1])
            return _workload_text(o[0], ns, o[1])
        _try(out, "所屬工作負載", owner)
        _try(out, "K8s Events", lambda: "\n".join(k8s.events(ns, names)) or "（無事件）")
    elif kind == "workload":
        _try(out, "工作負載狀態", lambda: _workload_text(v["workload_kind"], ns, v["workload"]))
        _try(out, "K8s Events", lambda: "\n".join(k8s.events(ns, [v["workload"]])) or "（無事件）")
    elif kind == "node":
        _try(out, "節點狀態", lambda: k8s.dump(
            {k: x for k, x in k8s.fetch("node", name=v["node"])["status"].items()
             if k in ("conditions", "allocatable", "capacity", "nodeInfo")}, 4000))
        _try(out, "節點 Events", lambda: "\n".join(k8s.events(None, [v["node"]])) or "（無事件）")
    elif kind == "pvc":
        _try(out, "PVC 狀態", lambda: k8s.dump(k8s.fetch("persistentvolumeclaim", ns, v["persistentvolumeclaim"]), 3000))
        _try(out, "K8s Events", lambda: "\n".join(k8s.events(ns, [v["persistentvolumeclaim"]])) or "（無事件）")
    elif kind == "hpa":
        def hpa():
            h = k8s.fetch("horizontalpodautoscaler", ns, v["horizontalpodautoscaler"])
            ref = h["spec"]["scaleTargetRef"]
            text = k8s.dump({"spec": h["spec"], "status": h.get("status", {})}, 3000)
            return text + "\n" + _workload_text(ref["kind"].lower(), ns, ref["name"])
        _try(out, "HPA 與目標工作負載", hpa)
        _try(out, "K8s Events", lambda: "\n".join(k8s.events(ns, [v["horizontalpodautoscaler"]])) or "（無事件）")
    elif kind == "service":
        def service():
            svc = k8s.fetch("service", ns, v["service"])
            sel = svc["spec"].get("selector") or {}
            text = f"service/{v['service']} selector={sel}"
            for wk in WORKLOADS:
                for w in k8s.fetch(wk, ns):
                    tl = w["spec"]["template"]["metadata"].get("labels") or {}
                    if sel and all(tl.get(a) == b for a, b in sel.items()):
                        name = w["metadata"]["name"]
                        text += "\n" + _workload_text(wk, ns, name)
                        text += "\nEvents:\n" + ("\n".join(k8s.events(ns, [name])) or "（無事件）")
            return text
        _try(out, "Service 與後端工作負載", service)
    elif kind in ("container", "namespace"):
        def pods():
            return _pods_text(_pods_of_container(ns, v["container"]) if kind == "container" else k8s.fetch("pod", ns))
        _try(out, "相關 Pod", pods)
        if kind == "container":   # 帶出 Pod template，才看得到設定來自哪個 ConfigMap
            _try(out, "所屬工作負載", lambda: "\n".join(
                _workload_text(k, ns, n) for k, n in _owners(_pods_of_container(ns, v["container"]), ns)[:2] if k in WORKLOADS))
    return out


def node_from_instance(v):
    """node-exporter 的告警只有 instance=IP:port，換算成節點名稱。"""
    if v.get("node") or not v.get("instance"):
        return v
    ip = v["instance"].split(":")[0]
    for labels, _ in clients.query_metrics(f'kube_node_info{{internal_ip="{ip}"}}'):
        return {**v, "node": labels.get("node", "")}
    return v


def rule_section(labels):
    """告警規則的內容與來源，讓 LLM 知道這個告警在量什麼、定義在哪個資源；自訂告警沒有 namespace 時特別重要。

    來源是程式對出來的（哪個 namespace 的哪個 VMRule），對不出來就明說，LLM 不可以自己猜。"""
    import orphan
    rules = clients.alert_rules()
    found, _ = orphan.find_rule(labels, rules)
    r = found[1] if found else next((r for _, r in rules if r.get("name") == labels.get("alertname") and r.get("type") == "alerting"), None)
    if not r:
        return ""
    return (f"query: {r.get('query')}\n持續時間: {r.get('duration')} 秒" + (f"\n規則執行錯誤: {r['lastError']}" if r.get("lastError") else "")
            + "\n" + orphan.origin_text(labels, rules))


def collect(alert, queries, log_limit=9000):
    """回傳 [(標題, 內容)]。log_limit：每一段 log 最多幾個字元，一次分析多個對象時由呼叫端調低。"""
    kind, v = target_of(alert.get("labels", {}))
    if kind == "node":
        try:
            v = node_from_instance(v)
        except Exception:
            pass
        if v.get("node"):
            v = {**v, "node_ip": v.get("instance", "").split(":")[0]}
    out = k8s_sections(kind, v)
    for q in queries.get("metrics", {}).get(kind, []):
        promql = render(q["query"], v)
        if promql:
            _try(out, "指標｜" + q["title"], lambda p=promql: fmt_metrics(clients.query_metrics(p)))
    for q in queries.get("logs", {}).get(kind, []):
        logsql = render(q["query"].replace("$ERRORS", queries["errors"]), v)
        if logsql:
            _try(out, "Log｜" + q["title"],
                 lambda p=logsql, q=q: fmt_logs(clients.query_logs(p, q.get("minutes", 15), q.get("limit", 30)),
                                                log_limit, q.get("order", "time"),
                                                q.get("limit", 30) if q.get("order") == "count" else None))   # 「最後 N 筆」的標題已經說明只看 N 筆
    return kind, out
