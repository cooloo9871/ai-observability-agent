"""讀取 Kubernetes 物件（資料來自 VictoriaLogs，由各叢集的 collector 送入）並精簡成適合給 LLM 看的內容。不支援 Secret 與 ConfigMap。"""
import json

import clients

KINDS = {
    "pod": ("/api/v1", "pods"), "node": ("/api/v1", "nodes"), "service": ("/api/v1", "services"),
    "persistentvolumeclaim": ("/api/v1", "persistentvolumeclaims"),
    "persistentvolume": ("/api/v1", "persistentvolumes"),
    "namespace": ("/api/v1", "namespaces"), "event": ("/api/v1", "events"),
    "deployment": ("/apis/apps/v1", "deployments"), "replicaset": ("/apis/apps/v1", "replicasets"),
    "statefulset": ("/apis/apps/v1", "statefulsets"), "daemonset": ("/apis/apps/v1", "daemonsets"),
    "job": ("/apis/batch/v1", "jobs"), "cronjob": ("/apis/batch/v1", "cronjobs"),
    "horizontalpodautoscaler": ("/apis/autoscaling/v2", "horizontalpodautoscalers"),
    "endpointslice": ("/apis/discovery.k8s.io/v1", "endpointslices"),
    "networkpolicy": ("/apis/networking.k8s.io/v1", "networkpolicies"),
    "ingress": ("/apis/networking.k8s.io/v1", "ingresses"),
    "storageclass": ("/apis/storage.k8s.io/v1", "storageclasses"),
    # VictoriaMetrics operator 的告警規則與抓取設定：用來查告警來自哪一份規則、服務移除後還留著哪些設定
    "vmrule": ("/apis/operator.victoriametrics.com/v1beta1", "vmrules"),
    "vmservicescrape": ("/apis/operator.victoriametrics.com/v1beta1", "vmservicescrapes"),
    "vmpodscrape": ("/apis/operator.victoriametrics.com/v1beta1", "vmpodscrapes"),
}
OPTIONAL = {"vmrule", "vmservicescrape", "vmpodscrape"}   # 叢集沒裝 operator 或 collector 還沒有這個權限時，略過不算失敗
CLUSTER_SCOPED = {"node", "persistentvolume", "namespace", "storageclass"}


def fetch(kind, namespace=None, name=None, selector=None):
    if kind not in KINDS:
        raise clients.QueryError(f"不支援的 kind: {kind}，可用: {', '.join(sorted(KINDS))}")
    if kind in CLUSTER_SCOPED:
        namespace = None
    elif name and not namespace:
        raise clients.QueryError(f"查詢單一 {kind} 必須指定 namespace")
    want = _parse_selector(selector)
    got = clients.k8s_state(kind, namespace, name)
    if name:
        if not got:
            raise clients.QueryError(f"HTTP 404: {kind} {name} 不存在")
        return got[0]
    return [o for o in got if want.items() <= (o["metadata"].get("labels") or {}).items()]


def _parse_selector(selector):
    """只支援 key=value，多個條件用逗號分隔。"""
    out = {}
    for part in filter(None, (selector or "").split(",")):
        k, eq, v = part.replace("==", "=").partition("=")
        if not eq or k.endswith("!") or "(" in part:
            raise clients.QueryError("label_selector 只支援 key=value，多個條件用逗號分隔")
        out[k.strip()] = v.strip()
    return out


def slim(obj):
    """移除雜訊，並隱藏所有環境變數的值（可能含明文密碼）。"""
    def walk(v, key=None):
        if isinstance(v, dict):
            if key == "env":
                return v
            return {k: walk(x, k) for k, x in v.items()
                    if k not in ("managedFields", "annotations", "uid", "resourceVersion", "selfLink",
                                 "tolerations", "imageID", "containerID", "terminationMessagePath", "terminationMessagePolicy")}
        if isinstance(v, list):
            if key == "env":
                return [e.get("name", "") + ("=***" if "value" in e else " (來自參照)") for e in v]
            return [walk(x) for x in v]
        return v
    return walk(obj)


def dump(obj, limit=6000):
    s = json.dumps(slim(obj), ensure_ascii=False, separators=(",", ":"))
    return s if len(s) <= limit else s[:limit] + "…（已截斷）"


def _state(cs):
    out = []
    for field in ("state", "lastState"):
        for name, d in (cs.get(field) or {}).items():
            bits = [f"{k}={d[k]}" for k in ("reason", "exitCode", "message", "startedAt", "finishedAt") if d.get(k) not in (None, "")]
            out.append(f"{field}={name}({', '.join(bits)})")
    return " ".join(out)


def pod_line(p):
    st, spec = p.get("status", {}), p.get("spec", {})
    res = {c["name"]: c.get("resources", {}) for c in spec.get("containers", [])}
    lines = [f"Pod {p['metadata']['name']} phase={st.get('phase')} node={spec.get('nodeName')} "
             f"created={p['metadata'].get('creationTimestamp')} {st.get('reason', '')} {st.get('message', '')}".rstrip()]
    labels = selector_text(p["metadata"].get("labels"))
    claims = [v["persistentVolumeClaim"]["claimName"] for v in spec.get("volumes", []) if v.get("persistentVolumeClaim")]
    if labels:   # 角色（例如 primary、replica）通常只寫在 label
        lines.append("  labels " + (labels if len(labels) <= 400 else labels[:400] + "…"))
    if claims:   # Pod 重建後這些 PVC 的資料還在
        lines.append("  PVC " + "、".join(claims))
    for c in st.get("conditions", []):
        if c.get("status") != "True" and c.get("reason") != "PodCompleted":
            lines.append(f"  condition {c['type']}={c['status']} {c.get('reason', '')} {c.get('message', '')}")
    for cs in st.get("initContainerStatuses", []) + st.get("containerStatuses", []):
        lines.append(f"  container {cs['name']} image={cs.get('image')} ready={cs.get('ready')} "
                     f"restarts={cs.get('restartCount')} {_state(cs)} resources={json.dumps(res.get(cs['name'], {}))}")
    return "\n".join(lines)


def unhealthy(p):
    st = p.get("status", {})
    if st.get("phase") == "Succeeded":
        return False
    return st.get("phase") != "Running" or any(not c.get("ready") for c in st.get("containerStatuses", []))


def events(namespace, names, limit=20):
    """names 中任一物件（或以其名稱為前綴的物件）的最近事件。"""
    def ts(e):
        return e.get("lastTimestamp") or e.get("eventTime") or e["metadata"].get("creationTimestamp") or ""
    hit = []
    for e in fetch("event", namespace):
        n = e.get("involvedObject", {}).get("name", "")
        if any(n == x or n.startswith(x + "-") for x in names if x):
            hit.append(e)
    hit.sort(key=ts, reverse=True)
    return [f"{ts(e)} {e.get('type')} {e.get('reason')} {e['involvedObject'].get('kind')}/{e['involvedObject'].get('name')} "
            f"x{e.get('count') or 1}: {e.get('message', '')[:400]}" for e in hit[:limit]]


def pending_volumes(pods):
    """Pending 的 Pod 常卡在 PVC，直接附上未綁定 PVC 的設定與事件。"""
    out, seen = [], set()
    for p in pods:
        if p.get("status", {}).get("phase") != "Pending":
            continue
        ns = p["metadata"].get("namespace")
        for v in p.get("spec", {}).get("volumes", []):
            name = (v.get("persistentVolumeClaim") or {}).get("claimName")
            if not name or (ns, name) in seen or len(seen) >= 5:
                continue
            seen.add((ns, name))
            try:
                c = fetch("persistentvolumeclaim", ns, name)
                if c.get("status", {}).get("phase") != "Bound":
                    out.append(f"PVC {ns}/{name} phase={c.get('status', {}).get('phase')} "
                               f"storageClassName={c['spec'].get('storageClassName')}")
                    out += ["  " + e for e in events(ns, [name], 3)]
            except clients.QueryError as e:
                out.append(f"PVC {ns}/{name} 查詢失敗: {e}")
    return "\n".join(out)


def selector_text(labels):
    return ",".join(f"{k}={v}" for k, v in (labels or {}).items())
