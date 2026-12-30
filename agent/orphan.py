"""殘留的告警規則：服務已經被移除，看它的告警規則卻還留著，所以一直告警。

由程式查出三件事，交給 LLM 當成事實，並決定信裡能不能建議刪除規則：
1. 告警來自哪一份規則（vmalert 回報的規則檔 -> VMRule 的 namespace 與名稱）。
2. 規則看的服務現在還在不在（指標、K8s 物件、collector 留下的刪除紀錄）。
3. 是誰在什麼時候用什麼工具刪的（kube-apiserver 的 audit log，有送進 VictoriaLogs 才查得到）。

只提供建議，程式不會刪除任何東西。判斷寧可保守：服務只要還有任何一部分在（縮到 0、Pod 壞掉、節點失聯、
抓不到指標、剛部署或升級），或是有任何一項查不到，就不建議刪除規則。
"""
import json
import logging
import re
import time

import clients
import cluster
import k8s
import notify
import settings
from incidents import workload_of

log = logging.getLogger("agent")

REMOVED, UNSURE, KEEP, UNKNOWN = "removed", "unsure", "keep", "unknown"
SETTLE_SECONDS = 300      # 不見不到這麼久的，可能只是在重新部署
NEW_SECONDS = 1800        # 這麼久以內建立的工作負載，算是剛部署
LOOKBACK = "30d"          # 往前找多久的指標，用來認出規則原本在看誰
MAX_RULES = 6             # 一次最多完整檢查幾條規則
MAX_SIBLINGS = 40         # 同一份規則超過這麼多條就不逐條確認，也就不建議整份刪除
SECTION = "告警規則與服務現況（系統查到的事實）"
ADVICE = "殘留規則的結論與寫法"
WORKLOADS = ("deployment", "statefulset", "daemonset")
KIND_TEXT = {"deployment": "Deployment", "statefulset": "StatefulSet", "daemonset": "DaemonSet", "job": "Job", "pod": "Pod",
             "vmservicescrape": "VMServiceScrape", "vmpodscrape": "VMPodScrape"}
PLURAL = {"deployment": "deployments", "statefulset": "statefulsets", "daemonset": "daemonsets", "job": "jobs", "pod": "pods"}
# 平台自己的規則（alerting/ 和 platform/ 裡的檔案）：要調整得改專案的檔案，不能當成殘留規則刪掉
PLATFORM_RULES = {"generic-alerts", "log-error-recording", "apiserver-recording", "kubernetes-mixin-recording", "node-exporter-recording"}
PLATFORM_NAMESPACE = "monitoring"
NAME = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
# 會移除告警規則或抓取設定的指令；LLM 不可以自己寫，確定是殘留規則時由程式產生
_RULE_KINDS = r"(?:vmrules?|prometheusrules?|vmservicescrapes?|vmpodscrapes?|vmnodescrapes?|vmstaticscrapes?|vmprobes?|servicemonitors?|podmonitors?|probes?)"
RULE_REMOVAL = re.compile(rf"\bkubectl\b[^|;&\n]*\bdelete\b[^|;&\n]*(?<![\w-]){_RULE_KINDS}(?:\.[\w.-]+)?(?![\w-])"
                          rf"|\bkubectl\b[^|;&\n]*\bpatch\b[^|;&\n]*(?<![\w-]){_RULE_KINDS}(?:\.[\w.-]+)?(?![\w-])[^|;&\n]*\"remove\"", re.I)


class Unknown(Exception):
    """查不到足夠的資料來判斷；訊息會寫進給 LLM 的事實。"""


def _iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _ago(seconds):
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return f"{seconds // 60} 分鐘"
    return f"{seconds // 3600} 小時" if seconds < 172800 else f"{seconds // 86400} 天"


# ---------- 規則在看什麼 ----------
_KEYWORDS = {"by", "without", "on", "ignoring", "group_left", "group_right", "and", "or", "unless", "bool", "offset", "default",
             "if", "ifnot", "limit", "keep_metric_names", "inf", "nan", "atan2", "with"}
_LABEL_LISTS = {"by", "without", "on", "ignoring", "group_left", "group_right"}
_IDENT = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]*")


def _closing(text, i, opener, closer):
    """text[i] 是 opener，回傳對應的 closer 位置；字串裡的括號不算。找不到拋出 ValueError。"""
    depth, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in "\"'`":
            i = _string_end(text, i)
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("括號不成對")


def _string_end(text, i):
    quote, i = text[i], i + 1
    while i < len(text):
        if text[i] == "\\" and quote != "`":
            i += 1
        elif text[i] == quote:
            return i
        i += 1
    raise ValueError("引號不成對")


def selectors(expr):
    """運算式用到的序列選擇器（例如 up{job="x"}），不重複。解析不了回傳 []，呼叫端會當成無法判斷。"""
    out, i, text = [], 0, expr or ""
    try:
        while i < len(text):
            ch = text[i]
            if ch in "\"'`":
                i = _string_end(text, i) + 1
            elif ch == "#":
                i = text.find("\n", i) if "\n" in text[i:] else len(text)
            elif ch == "[":
                i = _closing(text, i, "[", "]") + 1
            elif ch == "{":
                end = _closing(text, i, "{", "}")
                out.append(text[i:end + 1])
                i = end + 1
            elif ch.isdigit():   # 數字與時間長度（5m、1e3），不可以把後面的字母當成指標名稱
                i = re.compile(r"[0-9A-Za-z_.]+").match(text, i).end()
            elif _IDENT.match(text, i):
                end = _IDENT.match(text, i).end()
                word, k = text[i:end], end
                while k < len(text) and text[k].isspace():
                    k += 1
                nxt = text[k:k + 1]
                if nxt == "(":
                    i = _closing(text, k, "(", ")") + 1 if word.lower() in _LABEL_LISTS else k + 1
                elif nxt == "{":
                    close = _closing(text, k, "{", "}")
                    out.append(word + text[k:close + 1])
                    i = close + 1
                else:
                    after = _IDENT.match(text, k)   # sum by (a) (x)：後面接 by 的是彙總函式，不是指標
                    if word.lower() not in _KEYWORDS and not (after and after.group().lower() in ("by", "without")):
                        out.append(word)
                    i = end
            else:
                i += 1
    except ValueError:
        return []
    return list(dict.fromkeys(" ".join(s.split()) for s in out))


def _series_now(sel):
    rows = clients.query_metrics(f"count({sel})")
    return int(rows[0][1]) if rows else 0


def _last_seen(sel):
    """[(labels, 最後出現的時間)]，新的在前。"""
    rows = sorted(clients.query_metrics(f"tlast_over_time({sel}[{LOOKBACK}])"), key=lambda r: r[1], reverse=True)
    return [r for r in rows if rows[0][1] - r[1] <= 3600][:30]   # 只看消失前最後那一批；更早就換掉的舊 Pod 不算


def dead(expr):
    """規則用到的每個指標現在都沒有任何序列。解析不了或查詢失敗都回傳 False（當成還在使用）。"""
    sels = selectors(expr)
    try:
        return bool(sels) and all(_series_now(s) == 0 for s in sels)
    except Exception:
        return False


# ---------- 告警來自哪一份規則 ----------
def find_rule(labels, rules):
    """這個告警是哪一條規則發出的：((群組, 規則), "")；找不到或無法確定時是 (None, 原因)。"""
    name = labels.get("alertname")
    found = [(g, r) for g, r in rules if r.get("name") == name and r.get("type") == "alerting"]
    if len(found) > 1:   # 好幾份規則用了同一個名稱：看哪一條規則正在發出這組 label 的告警
        hit = [(g, r) for g, r in found
               if any(all(labels.get(k) == v for k, v in (a.get("labels") or {}).items()) for a in r.get("alerts") or [])]
        found = hit or found
    if not found:
        return None, f"vmalert 沒有名為 {name} 的告警規則（可能由另一個 vmalert 執行，例如 log 規則）"
    if len(found) > 1:
        files = "、".join(dict.fromkeys(_file_name(g) for g, _ in found))
        return None, f"有 {len(found)} 條規則都叫 {name}（規則檔：{files}），無法確定是哪一條發出的"
    return found[0], ""


def _file_name(group):
    return str(group.get("file") or "").rsplit("/", 1)[-1]


def _same(a, b):
    return " ".join(str(a or "").split()) == " ".join(str(b or "").split())


def _in_group(obj, group, rule):
    """VMRule 裡有沒有這個群組的這條規則；回傳 (有沒有, 運算式是否也相同)。"""
    for g in (obj.get("spec") or {}).get("groups") or []:
        for r in g.get("rules") or []:
            if g.get("name") == group.get("name") and (r.get("alert") or r.get("record")) == rule.get("name"):
                return True, _same(r.get("expr"), rule.get("query"))
    return False, False


def source_of(group, rule, rules, look):
    """vmalert 的一條規則 -> 它來自哪個 VMRule。

    回傳 {"file", "group", "namespace", "name", "obj", "note", "rules"}；對不出來時 namespace 與 name 是空字串。
    rules 是同一個 VMRule 裡的所有規則（vmalert 的群組與規則），不知道就是 None。

    新版 Operator 把所有 VMRule 合併成一個 rules.yaml，檔名看不出來源，所以用 collector 收集的 VMRule 內容來對：
    群組名稱、規則名稱都相同的 VMRule。舊版 Operator 一個 VMRule 一個檔案（<namespace>-<name>.yaml），沒有 VMRule 資料時用檔名對。
    對不出唯一的一個就明說，不用猜的。VMRule 一定在 vmalert 所在的叢集。
    """
    out = {"file": _file_name(group), "group": group.get("name", ""), "namespace": "", "name": "", "obj": None, "note": "", "rules": None}
    with cluster.use(settings.CLUSTER_NAME):
        try:
            objs = look.vmrules()
        except Exception as e:
            objs, why = None, str(e)
        if objs is not None:
            hit = [(o, same) for o in objs for found, same in [_in_group(o, group, rule)] if found]
            if len(hit) > 1 and any(same for _, same in hit):   # 好幾個 VMRule 有同名的群組和規則：用運算式分辨
                hit = [(o, same) for o, same in hit if same]
            if len(hit) == 1:
                obj = hit[0][0]
                wanted = {(g.get("name"), r.get("alert") or r.get("record")) for g in (obj.get("spec") or {}).get("groups") or [] for r in g.get("rules") or []}
                out.update(namespace=obj["metadata"].get("namespace", ""), name=obj["metadata"]["name"], obj=obj,
                           rules=[(g, r) for g, r in rules if (g.get("name"), r.get("name")) in wanted])
            elif hit:
                listed = "、".join(f"namespace {o['metadata'].get('namespace')} 的 VMRule {o['metadata']['name']}" for o, _ in hit[:5])
                out["note"] = f"{listed} 都有群組 {out['group']} 的這條規則，無法確定是哪一個"
            else:
                out["note"] = f"沒有任何 VMRule 的群組 {out['group']} 定義這條規則（可能剛被刪除或修改，或規則不是用 VMRule 載入的）"
            return out
        # 沒有 VMRule 的資料：只有「一個 VMRule 一個檔案」的檔名對得出來
        base = re.sub(r"\.ya?ml$", "", out["file"])
        need = "collector 沒有 VMRule 的資料（" + ("還沒有讀取權限，要套用 collector/alert-rules-rbac.yaml" if "收集 vmrule 失敗" in why else why) + "）"
        try:
            spaces = [n["metadata"]["name"] for n in k8s.fetch("namespace")]
        except Exception:
            spaces = []
        found = [(ns, base[len(ns) + 1:]) for ns in spaces if base.startswith(ns + "-") and len(base) > len(ns) + 1]
        if len(found) == 1 and len({g.get("file") for g, _ in rules}) > 1:
            out["namespace"], out["name"] = found[0]
            out["rules"] = [(g, r) for g, r in rules if g.get("file") == group.get("file")]
            out["note"] = need + "，名稱是從規則檔的檔名對出來的，看不到它的 label 和內容"
        elif found:
            listed = "、".join(f"namespace {ns} 的 VMRule {name}" for ns, name in found)
            out["note"] = f"{need}。規則檔是 {out['file']}，可能是 {listed}，無法確定"
        else:
            out["note"] = f"{need}。vmalert 回報的規則檔是 {out['file'] or '（沒有）'}，看不出來自哪個資源"
    return out


def managed_by(obj):
    """物件上看得出來的管理方式（Helm、GitOps、上層物件）；看不出來回傳空字串。"""
    md = (obj or {}).get("metadata") or {}
    labels, notes, out = md.get("labels") or {}, md.get("annotations") or {}, []
    for ref in md.get("ownerReferences") or []:
        out.append(f"由 {ref.get('kind')} {ref.get('name')} 產生（ownerReferences）")
    release = notes.get("meta.helm.sh/release-name") or (labels.get("app.kubernetes.io/instance") if labels.get("app.kubernetes.io/managed-by") == "Helm" else "")
    if release or labels.get("app.kubernetes.io/managed-by") == "Helm" or labels.get("helm.sh/chart"):
        out.append(f"帶有 Helm 的標籤（release {release or '不明'}）")
    argo = labels.get("argocd.argoproj.io/instance") or notes.get("argocd.argoproj.io/tracking-id", "").split(":")[0]
    if argo:
        out.append(f"帶有 Argo CD 的標籤（Application {argo}）")
    flux = labels.get("kustomize.toolkit.fluxcd.io/name") or labels.get("helm.toolkit.fluxcd.io/name")
    if flux:
        out.append(f"帶有 Flux 的標籤（{flux}）")
    if not out and labels.get("app.kubernetes.io/instance"):
        out.append(f"帶有 app.kubernetes.io/instance={labels['app.kubernetes.io/instance']} 標籤，可能由 Helm 或 GitOps 管理")
    return "；".join(out)


def _platform(src, alert):
    return alert.startswith("AIAgent") or (src["namespace"] == PLATFORM_NAMESPACE and src["name"] in PLATFORM_RULES)


def origin_text(labels, rules=None):
    """給「告警規則」那一段用的來源說明。"""
    try:
        rules = clients.alert_rules() if rules is None else rules
        found, why = find_rule(labels, rules)
        if not found:
            return "來源：查不到。" + why
        return _source_line(source_of(*found, rules, _Lookup()))
    except Exception as e:
        return f"來源：查不到（{e}）"


def _source_line(src):
    if not src["name"]:
        return "來源：查不到是哪個資源。" + src["note"]
    text = f"來源：叢集 {settings.CLUSTER_NAME} / namespace {src['namespace']} / VMRule {src['name']}（群組 {src['group']}）"
    how = managed_by(src["obj"])
    return text + (f"\n管理方式：{how}" if how else "") + (f"\n※ {src['note']}" if src["note"] else "")


# ---------- 服務現在還在不在 ----------
class _Lookup:
    """一次檢查裡重複用到的查詢只做一次。"""
    def __init__(self):
        self.memo = {}

    def history(self, kind, ns=None, name=None):
        key = (cluster.current(), kind, ns, name)
        if key not in self.memo:
            self.memo[key] = clients.k8s_history(kind, ns, name)
        return self.memo[key]

    def vmrules(self):
        key = (cluster.current(), "vmrules")
        if key not in self.memo:
            self.memo[key] = clients.k8s_state("vmrule")
        return self.memo[key]

    def pods(self, ns):
        key = (cluster.current(), "pods", ns)
        if key not in self.memo:
            self.memo[key] = k8s.fetch("pod", ns)
        return self.memo[key]


def _owner(look, ns, pod):
    """Pod 所屬的工作負載 (kind, name)；kind 是 None 代表只能從名稱推測。上層是看不到的自訂資源時拋出 Unknown。"""
    entry = look.history("pod", ns, pod).get((ns, pod)) or {}
    refs = ((entry.get("obj") or {}).get("metadata") or {}).get("ownerReferences")
    if entry.get("obj") is None:
        return None, workload_of(pod)
    if not refs:
        return "pod", pod
    kind, name = refs[0].get("kind", ""), refs[0].get("name", "")
    if kind == "ReplicaSet":
        rs = (look.history("replicaset", ns, name).get((ns, name)) or {}).get("obj") or {}
        up = (rs.get("metadata") or {}).get("ownerReferences") or []
        if up and up[0].get("kind") != "Deployment":
            raise Unknown(f"Pod {pod} 由 {up[0].get('kind')} {up[0].get('name')} 管理，系統看不到這種資源的狀態")
        return "deployment", up[0]["name"] if up else name.rsplit("-", 1)[0]
    if kind.lower() in ("statefulset", "daemonset", "job"):
        return kind.lower(), name
    raise Unknown(f"Pod {pod} 由 {kind} {name} 管理，系統看不到這種資源的狀態")


def _claims(kind, name, obj):
    """工作負載用到的 PVC：[(名稱或前綴, 是不是前綴)]。"""
    spec = (obj or {}).get("spec") or {}
    out = [(f"{t['metadata']['name']}-{name}-", True) for t in spec.get("volumeClaimTemplates") or [] if (t.get("metadata") or {}).get("name")]
    pod = spec if kind == "pod" else (spec.get("template") or {}).get("spec") or {}
    return out + [(v["persistentVolumeClaim"]["claimName"], False) for v in pod.get("volumes") or [] if v.get("persistentVolumeClaim")]


def _release(obj):
    md = (obj or {}).get("metadata") or {}
    labels = md.get("labels") or {}
    return (md.get("annotations") or {}).get("meta.helm.sh/release-name") or \
        (labels.get("app.kubernetes.io/instance") if labels.get("app.kubernetes.io/managed-by") == "Helm" else "") or ""


def _alive_text(kind, name, obj, now):
    spec, st, made = obj.get("spec") or {}, obj.get("status") or {}, (obj.get("metadata") or {}).get("creationTimestamp") or ""
    text = f"{KIND_TEXT[kind]} {name} 還在"
    if kind in ("deployment", "statefulset"):
        want = spec.get("replicas", 1)
        text += f"，replicas={want}" + ("（被縮到 0，不是移除）" if want == 0 else f"，Ready {st.get('readyReplicas') or 0} 個")
    elif kind == "daemonset":
        text += f"，應有 {st.get('desiredNumberScheduled', 0)} 個，Ready {st.get('numberReady', 0)} 個"
    try:
        age = now - clients._epoch(made)
        if age < NEW_SECONDS:
            text += f"，{_ago(age)}前才建立（剛部署或升級）"
    except (ValueError, TypeError):
        pass
    return text


def inspect_namespace(look, ns, pods, services, now):
    """namespace 裡這些 Pod、Service 所屬的服務現在的狀態。

    回傳 {"lines", "alive", "gone", "recent", "leftovers", "wanted", "releases", "services", "workloads"}。
    K8s 狀態查不到時 QueryError 會往外拋，上層是自訂資源時拋出 Unknown。
    """
    out = {"lines": [], "alive": [], "gone": [], "recent": [], "leftovers": [], "wanted": set(), "releases": set(),
           "services": {}, "workloads": {}, "untraced": []}
    space = look.history("namespace", None, ns).get(("", ns))
    if space and space["exists"]:
        out["lines"].append(f"namespace {ns}：還在")
    else:
        when = f"，collector 在 {_iso(space['deleted_at'])} 發現它不見" if space and space["deleted_at"] else ""
        out["lines"].append(f"namespace {ns}：已經不存在{when}")
        out["wanted"].add(("namespaces", ns))
    targets = list(dict.fromkeys([_owner(look, ns, p) for p in pods] + [(None, s) for s in services]))
    named = {n for k, n in targets if k}
    targets = [(k, n) for k, n in targets if k or n not in named][:8]
    for kind, name in targets:
        kinds = [kind] if kind else list(WORKLOADS)
        entries = {k: look.history(k, ns, name).get((ns, name)) for k in kinds}
        live = [k for k, e in entries.items() if e and e["exists"]]
        running = [p for p in look.pods(ns) if p["metadata"]["name"] == name or p["metadata"]["name"].startswith(name + "-")]
        for k in live:
            text = _alive_text(k, name, entries[k]["obj"] or {}, now) if k != "pod" else f"Pod {name} 還在"
            out["alive"].append(text)
            out["lines"].append(text)
        if running and not live:
            text = f"還有 {len(running)} 個名稱以 {name} 開頭的 Pod（{'、'.join(p['metadata']['name'] for p in running[:3])}）"
            out["alive"].append(text)
            out["lines"].append(text)
        if live or running:
            continue
        past = [(k, e) for k, e in entries.items() if e]
        if not past and not look.history("service", ns, name).get((ns, name)):
            out["lines"].append(f"找不到叫 {name} 的 {'、'.join(KIND_TEXT[k] for k in kinds)} 或 Service，也沒有它的刪除紀錄")
            out["untraced"].append(name)
        for k, e in past:
            when = e["deleted_at"]
            out["lines"].append(f"{KIND_TEXT[k]} {name}：已經不存在，" + (f"collector 在 {_iso(when)} 發現它不見（{_ago(now - when)}前）" if when else "沒有留下刪除時間"))
            if when and now - when < SETTLE_SECONDS:
                out["recent"].append(f"{KIND_TEXT[k]} {name} {_ago(now - when)}前才不見")
            out["workloads"][(k, name)] = e["obj"]
            out["wanted"].add((PLURAL[k], name))
            if _release(e["obj"]):
                out["releases"].add(_release(e["obj"]))
        if not past:
            out["wanted"] |= {(PLURAL[k], name) for k in kinds}
        out["gone"].append(name)
    if out["gone"] and not out["alive"]:   # 同一個 namespace 剛建立了同一套服務的其他元件：多半是正在重新安裝
        heads = {n.split("-")[0] for n in out["gone"]}
        for kind in WORKLOADS:
            for (_, name), e in sorted(look.history(kind, ns).items()):
                made = ((e["obj"] or {}).get("metadata") or {}).get("creationTimestamp") or ""
                try:
                    age = now - clients._epoch(made)
                except (ValueError, TypeError):
                    continue
                if e["exists"] and age < NEW_SECONDS and (name.split("-")[0] in heads or (_release(e["obj"]) and _release(e["obj"]) in out["releases"])):
                    out["recent"].append(f"同一個 namespace 的 {KIND_TEXT[kind]} {name} {_ago(age)}前才建立")
    # Service 與 PVC：還留著就代表沒有清乾淨，可能還要用
    svc = look.history("service", ns)
    for name in dict.fromkeys(list(services) + [n for _, n in targets]):
        e = svc.get((ns, name))
        if not e:
            continue
        if e["exists"]:
            out["leftovers"].append(f"Service {name}")
            out["lines"].append(f"Service {name}：還在")
        else:
            out["lines"].append(f"Service {name}：已經不存在" + (f"，collector 在 {_iso(e['deleted_at'])} 發現它不見" if e["deleted_at"] else ""))
            out["services"][name] = e["obj"]
            out["wanted"].add(("services", name))
    claims = [c for (k, n), obj in out["workloads"].items() for c in _claims(k, n, obj)]
    if claims:
        for (_, name), e in sorted(look.history("persistentvolumeclaim", ns).items()):
            if not any(name.startswith(c) if prefix else name == c for c, prefix in claims):
                continue
            if e["exists"]:
                out["leftovers"].append(f"PVC {name}")
                out["lines"].append(f"PVC {name}：還在（資料還留著）")
            else:
                out["lines"].append(f"PVC {name}：已經刪除" + (f"，collector 在 {_iso(e['deleted_at'])} 發現它不見" if e["deleted_at"] else ""))
                out["wanted"].add(("persistentvolumeclaims", name))
    return out


# ---------- 誰刪的 ----------
_SYSTEM_USER = re.compile(r"^system:(serviceaccount:|node:|kube-|apiserver|anonymous|unsecured|masters)")
_HELM_SECRET = re.compile(r"^sh\.helm\.release\.v1\.(.+)\.v\d+$")


def _audit_event(row):
    """VictoriaLogs 的一筆 log -> audit 事件的欄位。兩種樣子都支援：JSON 被攤平成欄位，或整筆 JSON 留在 _msg。"""
    if row.get("verb") and (row.get("objectRef.resource") or row.get("objectRef.name")):
        get = row.get
    else:
        try:
            d = json.loads(row.get("_msg") or "")
        except ValueError:
            return None
        if not isinstance(d, dict):
            return None

        def get(path):
            v = d
            for part in path.split("."):
                v = v.get(part) if isinstance(v, dict) else None
            return v
    try:
        at = clients._epoch(str(get("requestReceivedTimestamp") or get("stageTimestamp") or row.get("_time") or ""))
    except ValueError:
        return None
    return {"at": at, "verb": str(get("verb") or ""), "stage": str(get("stage") or ""), "code": str(get("responseStatus.code") or ""),
            "user": str(get("user.username") or ""), "agent": str(get("userAgent") or ""),
            "resource": str(get("objectRef.resource") or ""), "name": str(get("objectRef.name") or ""),
            "namespace": str(get("objectRef.namespace") or "")}


def tool_of(agent):
    first = agent.split("/")[0].split(" ")[0]
    return "helm" if first.lower() == "helm" else first[:40] or "不明的工具"


def deletions(ns, wanted, releases, names, queries):
    """audit log 裡這些物件的刪除紀錄：([{"at", "user", "tool", "what", "human", "kind"}], 查不到時的說明)。"""
    conf = queries.get("audit") or {}
    if not conf.get("query") or not NAME.match(ns):
        return [], "沒有設定 audit log 的查詢"
    try:
        rows = clients.query_logs(conf["query"].replace("$namespace", ns), conf.get("minutes", 10080), conf.get("limit", 500))
    except Exception as e:
        return [], f"查詢 audit log 失敗：{e}"
    out = {}
    for row in rows:
        ev = _audit_event(row)
        if not ev or ev["verb"] not in ("delete", "deletecollection") or ev["stage"] not in ("", "ResponseComplete"):
            continue
        if ev["code"] and not ev["code"].startswith("2"):
            continue
        helm = _HELM_SECRET.match(ev["name"]) if ev["resource"] == "secrets" else None
        if helm:   # Helm 把每個 release 記在一個 Secret 裡，刪掉它就是 helm uninstall
            rel = helm.group(1)
            if rel not in releases and not any(n == rel or n.startswith(rel + "-") for n in names):
                continue
            what, kind = f"Helm release {rel}（helm uninstall）", "release"
        elif ev["resource"] == "namespaces" and ev["name"] == ns and ("namespaces", ns) in wanted:
            what, kind = f"namespace {ns}", "namespace"
        elif (ev["resource"], ev["name"]) in wanted and ev["namespace"] == ns:
            what, kind = f"{ev['resource']}/{ev['name']}", "pvc" if ev["resource"] == "persistentvolumeclaims" else \
                "service" if ev["resource"] == "services" else "workload"
        else:
            continue
        rec = {"at": ev["at"], "user": ev["user"] or "不明的使用者", "tool": tool_of(ev["agent"]), "what": what, "kind": kind,
               "human": bool(ev["user"]) and not _SYSTEM_USER.match(ev["user"])}
        if what not in out or rec["at"] > out[what]["at"]:
            out[what] = rec
    found = sorted(out.values(), key=lambda r: r["at"])
    return found, "" if found else "audit log 裡沒有這些物件的刪除紀錄（kube-apiserver 的 audit log 可能沒有送進 VictoriaLogs，或已超過保留期限）"


# ---------- 殘留的抓取設定 ----------
def _selects(scrape, labels):
    sel = (scrape.get("spec") or {}).get("selector") or {}
    want = sel.get("matchLabels") or {}
    return bool(want) and not sel.get("matchExpressions") and want.items() <= (labels or {}).items()


def _own_namespace(scrape, ns):
    sel = (scrape.get("spec") or {}).get("namespaceSelector") or {}
    return not sel.get("any") and set(sel.get("matchNames") or [ns]) <= {ns}


def leftover_scrapes(look, ns, state):
    """服務移除後還留著、而且現在選不到任何東西的 VMServiceScrape／VMPodScrape：[(kind, name, 管理方式)]。查不到就回傳 []。"""
    out = []
    try:
        living = [e["obj"] for e in look.history("service", ns).values() if e["exists"] and e["obj"]]
        for s in k8s.fetch("vmservicescrape", ns):
            if s["metadata"].get("ownerReferences") or not _own_namespace(s, ns):
                continue
            hit = any(_selects(s, (o or {}).get("metadata", {}).get("labels")) for o in state["services"].values()) or \
                (s["metadata"]["name"] in state["services"] and not any(state["services"].values()))
            if hit and not any(_selects(s, o["metadata"].get("labels")) for o in living):
                out.append(("vmservicescrape", s["metadata"]["name"], managed_by(s)))
        pods = look.pods(ns)
        for s in k8s.fetch("vmpodscrape", ns):
            if s["metadata"].get("ownerReferences") or not _own_namespace(s, ns):
                continue
            hit = any(_selects(s, (((o or {}).get("spec") or {}).get("template") or {}).get("metadata", {}).get("labels"))
                      for o in state["workloads"].values())
            if hit and not any(_selects(s, p["metadata"].get("labels")) for p in pods):
                out.append(("vmpodscrape", s["metadata"]["name"], managed_by(s)))
    except Exception as e:
        log.info("查不到抓取設定: %s", e)
    return out


# ---------- 判斷一條規則 ----------
def assess(rule, queries, look, now=None):
    """檢查一條告警規則看的服務。回傳 None（指標都還在，不是這個問題）或
    {"verdict", "why", "lines", "namespace", "cluster", "scrapes", "records"}。"""
    now = now or time.time()
    sels = selectors(rule.get("query") or "")
    if not sels:
        return None
    seen, lines = [], []
    for sel in sels[:4]:
        if _series_now(sel):
            return None
    for sel in sels[:4]:
        rows = _last_seen(sel)
        if rows:
            who = sorted({" / ".join(f"{k} {lb[k]}" for k in ("namespace", "pod", "service", "job") if lb.get(k)) for lb, _ in rows})
            lines.append(f"指標 {sel}：現在沒有任何序列；最後一次出現在 {_iso(rows[0][1])}，來自 {'；'.join(who[:4]) or '沒有 namespace 標籤的來源'}")
        else:
            lines.append(f"指標 {sel}：現在沒有任何序列，過去 {LOOKBACK} 也沒有出現過")
        seen += rows
    out = {"verdict": UNKNOWN, "why": "", "lines": lines, "namespace": "", "cluster": cluster.current() or "", "scrapes": [], "records": []}
    if not seen:
        out["why"] = "這條規則看的指標從來沒有出現過，系統不知道它原本在看哪個服務"
        return out
    where = {lb.get("cluster") for lb, _ in seen if lb.get("cluster")}
    target = cluster.current()
    if not target:
        if len(where) != 1:
            out["why"] = "無法確定這些指標來自哪個叢集"
            return out
        target = min(where)
    spaces = {lb.get("namespace", "") for lb, _ in seen}
    if len(spaces) != 1 or "" in spaces:
        out["why"] = "這些指標沒有 namespace 標籤，或來自好幾個 namespace，系統對不出是哪個服務" if "" in spaces else \
            f"這些指標來自好幾個 namespace（{'、'.join(sorted(spaces))}），系統不逐一判斷"
        return out
    ns = min(spaces)
    pods = list(dict.fromkeys(lb["pod"] for lb, _ in seen if lb.get("pod")))
    services = list(dict.fromkeys(lb["service"] for lb, _ in seen if lb.get("service")))
    out.update(namespace=ns, cluster=target)
    if not pods and not services:
        out["why"] = "這些指標沒有 pod 或 service 標籤，系統對不出是哪個服務"
        return out
    with cluster.use(target):
        try:
            state = inspect_namespace(look, ns, pods[:6], services[:6], now)
        except Unknown as e:
            out["why"] = str(e)
            return out
        except Exception as e:
            out["why"] = f"查不到 K8s 狀態，無法確認服務還在不在（{e}）"
            return out
        out["lines"] += state["lines"]
        if state["alive"]:
            out.update(verdict=KEEP, why="服務還在叢集裡：" + "；".join(state["alive"][:3]))
            return out
        if not state["gone"]:
            out["why"] = "對不出這些指標原本屬於哪個工作負載"
            return out
        if state["untraced"]:   # 完全沒有紀錄：可能超過保留期限，也可能這些標籤根本不是服務自己的（例如來自 kube-state-metrics）
            out["why"] = (f"namespace {ns} 找不到 {'、'.join(state['untraced'][:3])} 的任何紀錄（超過 {clients.HISTORY_SECONDS // 86400} 天的保留期限，"
                          "或指標的 pod、service 標籤不是服務自己的），無法確認它是不是被移除")
            return out
        if state["recent"]:
            out.update(verdict=KEEP, why="；".join(state["recent"][:3]) + "，可能正在重新部署或升級")
            return out
        records, missing = deletions(ns, state["wanted"], state["releases"], state["gone"], queries)
        out["records"] = records
        out["lines"] += [f"刪除紀錄：{_iso(r['at'])} {r['user']} 用 {r['tool']} 刪除 {r['what']}" for r in records[:12]]
        if missing:
            out["lines"].append("刪除紀錄：" + missing)
        out["scrapes"] = leftover_scrapes(look, ns, state)
    by_hand = [r for r in records if r["human"] and r["kind"] in ("workload", "release", "namespace")]
    if any(now - r["at"] < SETTLE_SECONDS for r in records):
        out.update(verdict=KEEP, why="幾分鐘前才被刪除，可能正在重新部署或升級")
    elif by_hand and not state["leftovers"]:
        who = "、".join(dict.fromkeys(f"{r['user']} 用 {r['tool']}" for r in by_hand))
        out.update(verdict=REMOVED, why=f"服務是 {who} 在 {_iso(by_hand[0]['at'])} 刪除的，之後沒有裝回，相關的物件都已經不在")
    elif state["leftovers"]:
        out.update(verdict=UNSURE, why="服務的工作負載已經不在，但 " + "、".join(state["leftovers"][:4]) + " 還留著，可能之後還要用")
    else:
        out.update(verdict=UNSURE, why="服務已經不在叢集裡，但查不到是人為刪除的紀錄，無法確定是不是刻意移除")
    return out


# ---------- 整批告警 ----------
def _shell(*names):
    return all(isinstance(n, str) and NAME.match(n) for n in names)


def _on(c):
    """指令要在哪個叢集執行；和信件開頭寫的叢集不同時才需要特別註明。"""
    return "" if c == (cluster.current() or "") or not c else f"（在叢集 {c} 執行）"


def _ctx(cmd, c):
    if c and c != (cluster.current() or "") and settings.KUBECTL_CONTEXT:
        return cmd.replace("kubectl ", f"kubectl --context {c} ", 1)
    return cmd


def _patch(obj, alerts):
    """只移除指定告警的 JSON patch：每個 remove 前面都有 test，內容和預期不同就整個失敗，不會刪錯。由後往前刪，位置才不會跑掉。"""
    ops = []
    groups = (obj.get("spec") or {}).get("groups") or []
    for gi in range(len(groups) - 1, -1, -1):
        rules = groups[gi].get("rules") or []
        hit = [ri for ri, r in enumerate(rules) if r.get("alert") in alerts]
        if hit and len(hit) == len(rules):   # 整個群組都要移除；留下空的群組規則會載入失敗
            ops += [{"op": "test", "path": f"/spec/groups/{gi}/name", "value": groups[gi].get("name")}, {"op": "remove", "path": f"/spec/groups/{gi}"}]
            continue
        for ri in reversed(hit):
            ops += [{"op": "test", "path": f"/spec/groups/{gi}/rules/{ri}/alert", "value": rules[ri]["alert"]},
                    {"op": "remove", "path": f"/spec/groups/{gi}/rules/{ri}"}]
    return json.dumps(ops, ensure_ascii=False, separators=(",", ":"))


def _steps(src, alerts, whole, scrapes, target):
    """備份與刪除的步驟，名稱都是實際查到的。來源對不出來時只給查詢的方法，不猜名稱。"""
    central, steps, verify = settings.CLUSTER_NAME, [], ""
    ns, name = src["namespace"], src["name"]
    listed = "、".join(sorted(alerts))
    if not name or not _shell(ns, name):
        steps.append({"step": f"系統對不出 {listed} 來自哪個 VMRule（{src['note'] or '名稱無法確認'}）。先用這個指令找出定義它的資源，確認後再備份、移除。{_on(central)}",
                      "command": _ctx(f"kubectl get vmrule -A -o yaml | grep -n -E 'alert: ({'|'.join(sorted(alerts))})$|^    name:|^    namespace:'", central), "safe": True})
    elif (src["obj"] or {}).get("metadata", {}).get("ownerReferences"):
        ref = src["obj"]["metadata"]["ownerReferences"][0]
        steps.append({"step": f"namespace {ns} 的 VMRule {name} 是由 {ref.get('kind')} {ref.get('name')} 產生的，直接刪 VMRule 會被重新建立。"
                              f"要從 {ref.get('kind')} {ref.get('name')} 移除 {listed}。{_on(central)}", "command": ""})
    else:
        backup = f"vmrule-{ns}-{name}-backup.yaml"
        steps.append({"step": f"先備份 namespace {ns} 的 VMRule {name}。之後要還原就執行 kubectl apply -f {backup}。{_on(central)}",
                      "command": _ctx(f"kubectl -n {ns} get vmrule {name} -o yaml > {backup}", central), "safe": True})
        if whole:
            steps.append({"step": f"刪除 namespace {ns} 的 VMRule {name}。裡面 {whole} 條規則現在都沒有指標可看，刪掉後 {listed} 會在一兩分鐘內解除。{_on(central)}",
                          "command": _ctx(f"kubectl -n {ns} delete vmrule {name}", central)})
            verify = _ctx(f"kubectl -n {ns} get vmrule {name}", central) + "   # 回 NotFound 就是刪掉了；一兩分鐘後告警會解除"
        elif src["obj"]:
            steps.append({"step": f"只從 namespace {ns} 的 VMRule {name} 移除 {listed}。這份 VMRule 還有其他仍在使用的規則，不可以整份刪除。"
                                  f"指令會先核對內容，和現在不一樣就不會動。{_on(central)}",
                          "command": _ctx(f"kubectl -n {ns} patch vmrule {name} --type=json -p '{_patch(src['obj'], alerts)}'", central)})
            verify = _ctx(f"kubectl -n {ns} get vmrule {name} -o yaml | grep -c -E 'alert: ({'|'.join(sorted(alerts))})$'", central) + "   # 0 就是移除了"
        else:
            steps.append({"step": f"從 namespace {ns} 的 VMRule {name} 移除 {listed}。這份 VMRule 還有其他規則，系統看不到它的內容，不可以整份刪除；"
                                  f"請修改它的來源後重新套用。{_on(central)}", "command": ""})
    src_ns = src.get("target_namespace", "")
    gone = [(k, n) for k, n, _ in scrapes if _shell(src_ns, n)]
    for kind in ("vmservicescrape", "vmpodscrape"):
        names = sorted(n for k, n in gone if k == kind)
        if names:
            file = f"{kind}-{src_ns}-backup.yaml"
            steps.append({"step": f"備份 namespace {src_ns} 殘留的 {KIND_TEXT[kind]}：{'、'.join(names)}。它們選的 Service 或 Pod 已經不在了。{_on(target)}",
                          "command": _ctx(f"kubectl -n {src_ns} get {kind} {' '.join(names)} -o yaml > {file}", target), "safe": True})
            steps.append({"step": f"刪除這 {len(names)} 個 {KIND_TEXT[kind]}。{_on(target)}",
                          "command": _ctx(f"kubectl -n {src_ns} delete {kind} {' '.join(names)}", target)})
    return steps, verify


def inspect(alerts, queries, now=None):
    """檢查一批告警是不是殘留規則造成的。

    回傳 {"sections": [(標題, 內容)], "mode": REMOVED／UNSURE／None, "alerts": 可以建議移除規則的告警名稱,
          "steps": 程式產生的步驟, "verify": 確認指令, "covered": 同一件事涵蓋的其他告警（label）}。
    任何一步失敗都只是少了這段資料，不影響原本的分析。
    """
    now = now or time.time()
    empty = {"sections": [], "mode": None, "alerts": set(), "steps": [], "verify": "", "covered": []}
    rules = clients.alert_rules()
    look, picked, checked = _Lookup(), {}, {}
    for a in alerts:
        name = a["labels"].get("alertname")
        if name in picked or len(picked) >= 4:
            continue
        found, _ = find_rule(a["labels"], rules)
        if found:
            picked[name] = found
    for name, (group, rule) in picked.items():
        got = assess(rule, queries, look, now)
        if got:
            checked[name] = {**got, "rule": rule, "src": source_of(group, rule, rules, look)}
    if not checked:
        return empty
    by_source = {}
    for name, c in checked.items():
        by_source.setdefault((c["src"]["namespace"], c["src"]["name"]) if c["src"]["name"] else ("", name), []).append(c)
    # 同一個 VMRule 裡其他正在告警的規則，多半是同一次移除造成的：一起檢查，寫在同一封信
    for items in by_source.values():
        for _, rule in items[0]["src"]["rules"] or []:
            name = rule.get("name")
            if rule.get("type") != "alerting" or name in checked or rule.get("state") not in ("firing", "pending") or len(checked) >= MAX_RULES:
                continue
            got = assess(rule, queries, look, now)
            if got:
                checked[name] = {**got, "rule": rule, "src": items[0]["src"]}
                items.append(checked[name])
    out = dict(empty, alerts=set())
    facts, modes = [], []
    for items in by_source.values():
        src = items[0]["src"]
        siblings = src["rules"]
        text = [f"{'、'.join(c['rule'].get('name') for c in items)}（共 {len(items)} 個告警）", _source_line(src)]
        how = managed_by(src["obj"])
        # 同一份規則、同一個 namespace 裡還有服務在（或無法判斷）：這套服務可能只是部分異常或正在重裝，全部都先不建議移除
        held = [c for c in items if c["verdict"] in (KEEP, UNKNOWN)]
        for c in items:
            block = next((h for h in held if c["verdict"] in (REMOVED, UNSURE) and h["namespace"] in ("", c["namespace"])), None)
            if block:
                c.update(verdict=KEEP, why=f"同一份規則的 {block['rule'].get('name')} 看的服務還在或無法判斷（{block['why']}），這套服務可能沒有完全移除")
        verdicts = [{REMOVED: "已被人為移除、沒有裝回。", UNSURE: "已經不在，但無法確定是不是刻意移除。",
                     KEEP: "不能當成殘留規則。", UNKNOWN: "無法判斷。"}[c["verdict"]] + c["why"] for c in items]
        same = len(set(verdicts)) == 1
        for c, v in zip(items, verdicts):
            text.append(f"－ {c['rule'].get('name')}：{c['rule'].get('query')}" + ("" if same else f"\n  判斷：{v}"))
        if same:
            text.append("判斷：" + verdicts[0])
        lines = list(dict.fromkeys(x for c in items for x in c["lines"]))   # 先指標、再 K8s 物件、最後刪除紀錄
        text += ["系統查到的事實："] + ["  " + x for part in (
            [x for x in lines if x.startswith("指標 ")], [x for x in lines if not x.startswith(("指標 ", "刪除紀錄"))],
            sorted(x for x in lines if x.startswith("刪除紀錄"))) for x in part]
        ok = [c for c in items if c["verdict"] in (REMOVED, UNSURE)]
        if _platform(src, items[0]["rule"].get("name", "")):
            text.append("這是監控平台自己的規則，不可以刪除或修改；要調整請改平台的規則檔。")
            ok = []
        if ok:
            names, whole, used = {c["rule"].get("name") for c in ok}, 0, []
            if siblings is not None:
                rest = [r for _, r in siblings if r.get("name") not in names or r.get("type") != "alerting"]
                used = [r.get("name") for r in rest[:MAX_SIBLINGS] if r.get("state") in ("firing", "pending") or not dead(r.get("query") or "")]
                defined = sum(len(g.get("rules") or []) for g in (src["obj"] or {}).get("spec", {}).get("groups") or []) if src["obj"] else len(siblings)
                if not used and len(rest) <= MAX_SIBLINGS and len(ok) == len(items) and defined == len(siblings):
                    whole = len(siblings)
                    text.append(f"這個 VMRule 共有 {whole} 條規則，現在全部都沒有指標可看。")
                else:
                    text.append(f"這個 VMRule 共有 {defined} 條規則，其中還有仍在使用或無法確認的規則" + (f"（例如 {'、'.join(used[:5])}）" if used else "") + "，不可以整份刪除。")
            scrapes = list(dict.fromkeys(s for c in ok for s in c["scrapes"]))
            if scrapes:
                text.append("殘留的抓取設定：" + "、".join(f"{KIND_TEXT[k]} {n}" for k, n, _ in scrapes))
            steps, verify = _steps({**src, "target_namespace": ok[0]["namespace"]}, names, whole, scrapes, ok[0]["cluster"])
            tracked = "；".join(dict.fromkeys(x for x in [how] + [m for _, _, m in scrapes] if x))
            if tracked:
                steps.append({"step": f"這些資源{tracked}。如果它們還在 Helm chart、Git repo 或 PrometheusRule、ServiceMonitor 這類來源裡，"
                                      "要從來源一併移除，不然下次同步或安裝時會再出現。", "command": ""})
            else:
                steps.append({"step": "刪除後如果又出現，代表有來源（Helm chart、GitOps、PrometheusRule 或 ServiceMonitor）在產生它，要改從來源移除。", "command": ""})
            out["steps"] += steps
            out["verify"] = out["verify"] or verify
            out["alerts"] |= names
            modes += [c["verdict"] for c in ok]
            for c in ok:
                out["covered"] += [a.get("labels") or {} for a in c["rule"].get("alerts") or []] or [{"alertname": c["rule"].get("name")}]
        facts.append("\n".join(text))
    if out["alerts"]:
        out["mode"] = REMOVED if all(m == REMOVED for m in modes) else UNSURE
        listed = "、".join(sorted(out["alerts"]))
        out["sections"].append((notify.LEFTOVER, "\n\n".join(facts)))
        if out["mode"] == REMOVED:
            guide = (f"{listed} 是殘留的告警規則造成的：服務已經被人為移除、沒有裝回，規則卻還留著。\n"
                     "title 和 root_cause 照上面的事實寫：誰、什麼時候、用什麼工具移除了服務，哪一份規則還留著。confidence 填「高」，needs_action 填 true。\n"
                     "「備份後刪除殘留規則」的步驟系統會自己加進信裡當主要做法，你不要寫。你的 solution 只寫備選：其實還要用這個服務時怎麼裝回去，"
                     "1 到 2 步；不知道確切的安裝指令就把 command 留空，不可以編造 chart 或版本。")
        else:
            guide = (f"{listed} 看的服務已經不在叢集裡，但系統無法確定是不是刻意移除的。\n"
                     "title 和 root_cause 照上面的事實寫：服務不在了、哪一份規則還在告警、為什麼無法確定是不是刻意。confidence 填「中」，needs_action 填 true。\n"
                     "信裡會列出兩種做法：「確定不再使用：備份後刪除殘留規則」由系統自己加上，你不要寫。你的 solution 只寫另一種："
                     "還要用這個服務時怎麼裝回去，1 到 2 步；不知道確切的安裝指令就把 command 留空，不可以編造 chart 或版本。")
        out["sections"].append((ADVICE, guide))
    else:
        out["sections"].append((SECTION, "\n\n".join(facts) + "\n\n結論：這不是可以刪掉的殘留規則。不可以建議刪除、停用或修改告警規則和抓取設定，"
                                "照一般流程找出服務為什麼沒有指標，把服務修好。"))
    return out


# ---------- 把結論整理進信裡 ----------
def strip_rule_removal(result):
    """LLM 不可以自己叫人刪告警規則或抓取設定：拿掉這種步驟，回傳被拿掉的指令。"""
    sol = result.get("solution")
    if not isinstance(sol, list):
        return []
    bad = [x for x in sol if isinstance(x, dict) and RULE_REMOVAL.search(str(x.get("command") or ""))]
    result["solution"] = [x for x in sol if x not in bad]
    return [str(x.get("command")) for x in bad]


def removal_errors(result):
    """給 analyze 退回修正用：[(指令, 錯誤)]。"""
    sol = result.get("solution")
    return [(str(x.get("command")), "不可以建議刪除告警規則或抓取設定。服務故障、縮到 0、節點失聯、抓不到指標、部署或升級中，都要修服務；"
             "確定是殘留規則時系統會自己加上刪除步驟。拿掉這一步")
            for x in (sol if isinstance(sol, list) else []) if isinstance(x, dict) and RULE_REMOVAL.search(str(x.get("command") or ""))]


def finish(result, found, alerts):
    """把程式產生的步驟放進結論。確定是殘留規則：刪除是主要做法，裝回去是備選；不確定：兩種都列出來。"""
    dropped = strip_rule_removal(result)
    if dropped:
        log.warning("AI 建議刪除告警規則或抓取設定，已從信裡拿掉：%s", dropped)
    if not found or not found["mode"]:
        return result
    own = [x if isinstance(x, dict) else {"step": str(x)} for x in (result.get("solution") if isinstance(result.get("solution"), list) else [])]
    own = own or [{"step": "把服務裝回去並確認它的指標抓得到，告警就會自己解除，規則不用動。", "command": ""}]
    only = all(a["labels"].get("alertname") in found["alerts"] for a in alerts)
    listed = "、".join(sorted(found["alerts"]))
    head = lambda text: {"step": text, "heading": True}   # noqa: E731
    if not only:
        note = "它們看的服務已經被移除" if found["mode"] == REMOVED else "它們看的服務已經不在；確定不再使用才執行"
        result["solution"] = own + [head(f"另外，{listed} 是殘留的告警規則（{note}）：")] + found["steps"]
    elif found["mode"] == REMOVED:
        result["solution"] = ([head("主要做法｜服務已經確定移除：刪掉殘留的告警規則和抓取設定")] + found["steps"]
                              + [head("備選｜其實還要用這個服務：不要刪規則，把服務裝回去")] + own)
        result["verify"] = found["verify"] or result.get("verify")
    else:
        result["solution"] = ([head("系統無法確定這個服務是不是刻意移除的，請先確認，再依情況選一種做法。")]
                              + [head("做法 A｜確定不再使用這個服務：刪掉殘留的告警規則和抓取設定")] + found["steps"]
                              + [head("做法 B｜還要用這個服務，或不確定：不要刪規則，把服務裝回去")] + own)
        result["verify"] = found["verify"] or result.get("verify")
    result["needs_action"] = True
    return result
