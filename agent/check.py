"""寄出前檢查 AI 給的 kubectl 指令：目標是否存在、patch 的欄位與型別是否符合 K8s 的 OpenAPI 定義。只讀取，不執行。"""
import json
import re
import shlex

import clients
import k8s

ALIAS = {"deploy": "deployment", "sts": "statefulset", "ds": "daemonset", "svc": "service", "po": "pod", "no": "node",
         "pvc": "persistentvolumeclaim", "pv": "persistentvolume", "ns": "namespace", "hpa": "horizontalpodautoscaler",
         "netpol": "networkpolicy", "ing": "ingress", "rs": "replicaset", "cj": "cronjob", "sc": "storageclass"}
KIND_NAME = {"deployment": "Deployment", "statefulset": "StatefulSet", "daemonset": "DaemonSet", "service": "Service", "pod": "Pod",
             "persistentvolumeclaim": "PersistentVolumeClaim", "horizontalpodautoscaler": "HorizontalPodAutoscaler",
             "networkpolicy": "NetworkPolicy", "ingress": "Ingress", "job": "Job", "cronjob": "CronJob", "namespace": "Namespace",
             "replicaset": "ReplicaSet", "node": "Node"}
TARGETED = {"patch", "scale", "set", "rollout", "delete", "label", "annotate", "edit", "autoscale"}
FLAGS_WITH_VALUE = {"-n", "--namespace", "-p", "--patch", "--type", "-c", "--containers", "-l", "--selector", "-f", "--filename",
                    "--replicas", "--limits", "--requests", "--timeout", "--to-revision", "-o", "--output", "--serviceaccount"}
PLACEHOLDER = re.compile(r"<[^<>\n]*[^\x00-\x7f][^<>\n]*>|<[A-Za-z][\w -]*>")
POD_MUTABLE = re.compile(r"^/spec/((init)?[cC]ontainers/\d+/image|activeDeadlineSeconds|tolerations(/.*)?)$")
POD_FIXED = "Pod 建立後不能修改這個欄位，指令會被拒絕；"
CREATE_KINDS = {"clusterrole", "clusterrolebinding", "configmap", "cm", "cronjob", "cj", "deployment", "deploy", "ingress", "ing", "job",
                "namespace", "ns", "poddisruptionbudget", "pdb", "priorityclass", "pc", "quota", "resourcequota", "role", "rolebinding",
                "secret", "service", "svc", "serviceaccount", "sa", "token"}
_schemas = {}


def normalize(kind):
    kind = kind.lower().split(".")[0]
    kind = ALIAS.get(kind, kind)
    if kind not in k8s.KINDS:
        for suffix, repl in (("ies", "y"), ("ses", "s"), ("s", "")):
            if kind.endswith(suffix) and kind[:-len(suffix)] + repl in k8s.KINDS:
                return kind[:-len(suffix)] + repl
    return kind


def _schema(kind):
    """回傳 (該 API group 的所有定義, 這個 kind 的定義)。"""
    base = k8s.KINDS[kind][0]
    if base not in _schemas:
        _schemas[base] = clients.k8s_get("/openapi/v3" + base)["components"]["schemas"]
    group, version = (base.split("/")[2], base.split("/")[3]) if base.startswith("/apis/") else ("", "v1")
    want = {"group": group, "kind": KIND_NAME[kind], "version": version}
    for s in _schemas[base].values():
        if want in s.get("x-kubernetes-group-version-kind", []) and "spec" in s.get("properties", {}):
            return _schemas[base], s
    raise clients.QueryError("找不到定義: " + kind)


def _resolve(defs, s):
    for _ in range(5):
        if "$ref" in s:
            s = defs[s["$ref"].rsplit("/", 1)[1]]
        elif len(s.get("allOf", [])) == 1:
            s = s["allOf"][0]
        else:
            break
    return s


def _int_or_string(s):
    return s.get("format") == "int-or-string" or s.get("x-kubernetes-int-or-string") or \
        {x.get("type") for x in s.get("oneOf", [])} == {"integer", "string"}


def validate(defs, schema, value, path):
    """回傳錯誤訊息，沒問題則回傳 None。"""
    s = _resolve(defs, schema)
    if value is None:
        return None
    if _int_or_string(s):
        if isinstance(value, str) and value.isdigit():
            return f"{path} 的值要用數字 {value}，不可加引號"
        return None
    if isinstance(value, dict):
        props = s.get("properties")
        if s.get("type") not in (None, "object"):
            return f"{path} 應該是 {s.get('type')}，不是物件"
        for k, v in value.items():
            if k.startswith("$"):
                continue
            if props and k in props:
                err = validate(defs, props[k], v, f"{path}.{k}")
            elif isinstance(s.get("additionalProperties"), dict):
                err = validate(defs, s["additionalProperties"], v, f"{path}.{k}")
            elif props:
                err = f"{path} 沒有 {k} 這個欄位，可用欄位：{', '.join(sorted(props)[:40])}"
            else:
                err = None
            if err:
                return err
        return None
    if isinstance(value, list):
        if s.get("type") not in (None, "array"):
            return f"{path} 應該是 {s.get('type')}，不是陣列"
        for i, v in enumerate(value):
            err = validate(defs, s.get("items", {}), v, f"{path}[{i}]")
            if err:
                return err
        return None
    want = s.get("type")
    got = "boolean" if isinstance(value, bool) else "integer" if isinstance(value, int) else "number" if isinstance(value, float) else "string"
    if want in ("object", "array") or (want in ("string", "boolean", "integer") and got != want and s.get("format") != "quantity"
                                       and not (want == "string" and "Quantity" in str(schema))):
        return f"{path} 的型別應該是 {want}，不是 {got}"
    return None


def _json_patch(defs, schema, obj, ops):
    for op in ops if isinstance(ops, list) else [ops]:
        tokens = [t.replace("~1", "/").replace("~0", "~") for t in str(op.get("path", "")).split("/")[1:]]
        s, cur, path = schema, obj, ""
        for i, t in enumerate(tokens):
            s, last = _resolve(defs, s), i == len(tokens) - 1
            if "items" in s:
                s = s["items"]
                size = len(cur) if isinstance(cur, list) else 0
                ok = t == "-" or (t.isdigit() and int(t) < size + (1 if last and op.get("op") == "add" else 0))
                if not ok:
                    return f"路徑 {op.get('path')} 不存在（{path or '/'} 只有 {size} 個項目）"
                cur = cur[int(t)] if isinstance(cur, list) and t.isdigit() and int(t) < size else None
            else:
                props = s.get("properties")
                if props is not None and t not in props:
                    return f"{path or '/'} 沒有 {t} 這個欄位，可用欄位：{', '.join(sorted(props)[:40])}"
                s = props[t] if props else s.get("additionalProperties") if isinstance(s.get("additionalProperties"), dict) else {}
                exists = isinstance(cur, dict) and t in cur
                if not exists and not (last and op.get("op") == "add"):
                    return f"路徑 {op.get('path')} 不存在，目前物件沒有 {path}/{t}" + ("，要新增請用 op=add" if last and op.get("op") == "replace" else "，要從這一層開始 add")
                cur = cur.get(t) if exists else None
            path += "/" + t
        if op.get("op") in ("add", "replace"):
            err = validate(defs, s, op.get("value"), path)
            if err:
                return err
    return None


def _parse(words):
    """kubectl 參數 -> (位置參數, 旗標)。"""
    args, flags, i = [], {}, 1
    while i < len(words):
        w = words[i]
        if w == "--":
            break
        if w.startswith("-") and len(w) > 1:
            if "=" in w:
                k, v = w.split("=", 1)
                flags[k] = v
            elif w in FLAGS_WITH_VALUE and i + 1 < len(words):
                flags[w] = words[i + 1]
                i += 1
            else:
                flags[w] = ""
        else:
            args.append(w)
        i += 1
    return args, flags


def _check_set(sub, rest, flags, obj):
    """kubectl set image / env / resources 的參數寫法與 container 名稱。"""
    extra = rest[1:] if "/" in rest[0] else rest[2:]
    bad = [x for x in extra if "=" not in x and not (sub == "env" and x.endswith("-"))]
    if bad:
        return f"kubectl set {sub} 的參數 {bad[0]} 寫法不正確" + ("，指定 container 要用 -c" if sub != "image" else "，格式是 <container>=<image>")
    spec = obj.get("spec", {}).get("template", {}).get("spec", {})
    have = {c["name"] for c in spec.get("containers", []) + spec.get("initContainers", [])}
    want = [x.split("=", 1)[0] for x in extra] if sub == "image" else [x for k in ("-c", "--containers") for x in flags.get(k, "").split(",") if x]
    for c in want:
        if have and c not in have and "*" not in c and not PLACEHOLDER.search(c):
            return f"沒有名為 {c} 的 container，可用：{', '.join(sorted(have))}"
    return None


def _pod_immutable(obj, patch):
    """Pod 建立後幾乎所有 spec 欄位都不能改，只有 image 等少數例外。"""
    if isinstance(patch, list):
        bad = any(str(op.get("path", "")).startswith("/spec") and op.get("op") != "test" and not POD_MUTABLE.match(str(op["path"])) for op in patch)
    else:
        spec = patch.get("spec") or {}
        cs = (spec.get("containers") or []) + (spec.get("initContainers") or [])
        bad = bool(set(spec) - {"containers", "initContainers", "activeDeadlineSeconds", "tolerations"}) or any(set(c) - {"name", "image"} for c in cs)
    if not bad:
        return None
    return POD_FIXED + ("請改它上層的 Deployment / StatefulSet / DaemonSet / Job" if obj.get("metadata", {}).get("ownerReferences")
                        else "這個 Pod 沒有上層物件，要用 kubectl get pod -o yaml 匯出、修改後刪除重建")


def check_one(words):
    if not words or words[0] != "kubectl":
        return None
    args, flags = _parse(words)
    if args[:1] == ["create"] and len(args) > 1 and args[1].lower() not in CREATE_KINDS:
        return f"kubectl create 不支援 {args[1]}，請改用 kubectl apply -f - 搭配 heredoc"
    if not args or args[0] not in TARGETED:
        return None
    verb, rest = args[0], args[1:]
    if verb in ("set", "rollout"):
        rest = rest[1:]
    if not rest:
        return None
    if "/" in rest[0]:
        kind, name = rest[0].split("/", 1)
    elif len(rest) > 1:
        kind, name = rest[0], rest[1]
    else:
        return None
    kind = normalize(kind)
    if kind in ("configmap", "cm", "secret") and verb == "patch" and flags.get("--type") != "json":
        # 沒有讀取這兩種物件的權限，只檢查最外層欄位
        raw = flags.get("-p") or flags.get("--patch") or ""
        extra = set(json.loads(raw)) - {"data", "binaryData", "stringData", "immutable", "metadata", "type"} if raw.startswith("{") else set()
        return f"{kind} 沒有 {', '.join(sorted(extra))} 這個欄位" if extra else None
    if kind not in k8s.KINDS or PLACEHOLDER.search(name):
        return None
    ns = flags.get("-n") or flags.get("--namespace")
    if not ns and kind not in k8s.CLUSTER_SCOPED:
        return "沒有指定 namespace，請加上 -n"
    try:
        obj = k8s.fetch(kind, ns, name)
    except clients.QueryError as e:
        return f"{ns or ''}/{kind}/{name} 不存在" if "HTTP 404" in str(e) else None
    if verb == "set" and kind == "pod" and args[1] in ("env", "resources"):
        return _pod_immutable(obj, {"spec": {"env": 1}})
    if verb == "set":
        return _check_set(args[1], rest, flags, obj) if args[1] in ("image", "env", "resources") else None
    raw = flags.get("-p") or flags.get("--patch")
    if verb != "patch" or not raw or PLACEHOLDER.search(raw):
        return None
    try:
        patch = json.loads(raw)
    except ValueError as e:
        return None if not raw.lstrip().startswith(("{", "[")) else f"patch 不是正確的 JSON: {e}"
    if kind == "pod":
        err = _pod_immutable(obj, patch)
        if err:
            return err
    if kind not in KIND_NAME:
        return None
    defs, schema = _schema(kind)
    if flags.get("--type") == "json":
        return _json_patch(defs, schema, obj, patch)
    return validate(defs, schema, patch, kind)


def check(command):
    """回傳錯誤訊息，沒問題或無法檢查時回傳 None。"""
    if "<<" in command:
        return None
    for part in re.split(r"\s*(?:&&|;|\n)\s*", command) if "'" not in command and '"' not in command else [command]:
        try:
            words = shlex.split(part, comments=True)
        except ValueError as e:
            return f"指令引號不成對: {e}"
        groups, cur = [], []
        for w in words:
            if w in ("&&", ";", "|"):
                groups.append(cur)
                cur = []
            else:
                cur.append(w)
        for g in groups + [cur]:
            try:
                err = check_one(g)
            except (clients.QueryError, ValueError, KeyError, IndexError, TypeError, AttributeError, OSError):
                err = None   # 檢查本身失敗時不影響分析
            if err:
                return err
    return None


def check_solution(result):
    """檢查所有步驟，回傳 [(指令, 錯誤)]。前面步驟建立的物件此時還不存在，之後的步驟不檢查。"""
    out = []
    sol = result.get("solution")
    for x in sol if isinstance(sol, list) else []:
        cmd = str((x or {}).get("command") or "").strip() if isinstance(x, dict) else ""
        err = check(cmd) if cmd else None
        if err:
            x["check"] = err
            out.append((cmd, err))
        if re.search(r"\bkubectl\b.*\b(create|apply|replace|run|expose)\b", cmd):
            break
    return out
