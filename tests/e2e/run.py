#!/usr/bin/env python3
"""在測試叢集上驗證 agent：製造故障 → 取得真正觸發的告警 → 分析 → 執行 AI 給的修復指令 → 確認恢復。

請勿在正式環境執行。修復指令在隔離的 Pod 中執行，權限只限 ait-* namespace。
用法（依序）：run.py up [名稱…] ｜ eval [名稱…] ｜ fix [名稱…] ｜ report ｜ down
結果存在 ~/ait-results.json。執行前請把 ait-* 加入 agent 的 EXCLUDE_NAMESPACES，避免寄出測試信。
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from scenarios import SCENARIOS, hide_code  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
RESULTS = os.path.expanduser("~/ait-results.json")
RUNNER_NS = "ait-runner"
LOCK = threading.Lock()


def sh(args, data=None, timeout=180, check=False):
    try:
        p = subprocess.run(args, input=data, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "逾時"
    if check and p.returncode:
        raise SystemExit(f"{args}: {p.stderr[:800]}")
    return p.returncode, p.stdout + p.stderr


def apply(objects, check=True):
    return sh(["kubectl", "apply", "-f", "-"], json.dumps({"apiVersion": "v1", "kind": "List", "items": objects}), check=check)


def get(*args):
    rc, out = sh(["kubectl", "get", "-o", "json", *args])
    return json.loads(out) if rc == 0 else None


def ns_objects(name, labels):
    ns = "ait-" + name
    return [{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns, "labels": {"ait": "true", **labels}}},
            {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding", "metadata": {"name": "ait-fixer", "namespace": ns},
             "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "ait-fixer"},
             "subjects": [{"kind": "ServiceAccount", "name": "fixer", "namespace": RUNNER_NS}]}]


def up(names):
    node = sh(["hostname"])[1].strip()
    kubectl = os.path.realpath(sh(["which", "kubectl"])[1].strip())
    apply([{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": RUNNER_NS, "labels": {"ait": "true"}}},
           {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": "fixer", "namespace": RUNNER_NS}},
           {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole", "metadata": {"name": "ait-fixer"},
            "rules": [{"apiGroups": ["*"], "resources": ["*"], "verbs": ["*"]}]},   # 只透過 RoleBinding 綁在 ait-* 內
           {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "runner", "namespace": RUNNER_NS}, "spec": {
               "serviceAccountName": "fixer", "nodeName": node, "terminationGracePeriodSeconds": 1,
               "containers": [{"name": "runner", "image": "docker.io/library/python:3.12-slim", "command": ["sleep", "infinity"],
                               "volumeMounts": [{"name": "k", "mountPath": "/usr/local/bin/kubectl", "readOnly": True}]}],
               "volumes": [{"name": "k", "hostPath": {"path": kubectl, "type": "File"}}]}}])
    for n in names:
        s, ns = SCENARIOS[n], "ait-" + n
        apply(ns_objects(n, s["ns_labels"]))
        for part, cm in ((s["objects"], "app-code"), (s["then"], "app-code-v2")):
            specs, files = hide_code(part)
            for spec in specs:
                spec["volumes"][-1]["configMap"]["name"] = cm
            if files:
                apply([{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": cm, "namespace": ns}, "data": files}])
        for o in s["objects"]:
            if o["kind"] != "ValidatingWebhookConfiguration":
                o["metadata"]["namespace"] = ns
        time.sleep(0.3)
        apply(s["objects"])
    for n in names:
        s, ns = SCENARIOS[n], "ait-" + n
        if s["then"] or s["delete"]:
            kind = (s["delete"] or "deploy/app").split("/")[0]
            sh(["kubectl", "-n", ns, "wait", "--for=condition=" + ("Ready" if kind == "pod" else "Available"), s["delete"] or "deploy/app", "--timeout=90s"])
            for o in s["then"]:
                o["metadata"]["namespace"] = ns
            if s["then"]:
                apply(s["then"])
            if s["delete"]:
                sh(["kubectl", "-n", ns, "delete", s["delete"], "--wait=false"])
    print(f"已建立 {len(names)} 個情境，約 13 分鐘後告警會全部觸發")


def firing():
    out = {}
    for p in get("pod", "-n", "monitoring", "-l", "app.kubernetes.io/name=vmalert")["items"]:
        with urllib.request.urlopen(f"http://{p['status']['podIP']}:8080/api/v1/alerts", timeout=20) as r:
            for a in json.load(r)["data"]["alerts"]:
                ns = a["labels"].get("namespace", "")
                if a["state"] == "firing" and ns.startswith("ait-"):
                    out.setdefault(ns[4:], []).append({"status": "firing", "labels": {"alertname": a["name"], **a["labels"]},
                                                       "annotations": a["annotations"], "startsAt": a["activeAt"]})
    return out


EVAL = '''
import sys,json,time
sys.path.insert(0,"/app")
import main,analyze,cluster
from concurrent.futures import ThreadPoolExecutor
def one(item):
    name,alerts=item; t=time.time()
    try:
        with cluster.use(cluster.of(alerts[0]["labels"])):
            _,task,sections=main.prepare(alerts)
            result,steps=analyze.analyze(task,sections,main.knowledge())
        out={"result":result,"steps":steps}
    except Exception as e: out={"error":str(e)}
    print("RESULT "+json.dumps({"name":name,"sec":round(time.time()-t,1),**out},ensure_ascii=False),flush=True)
with ThreadPoolExecutor(3) as p: list(p.map(one,json.load(sys.stdin).items()))
'''


def load():
    try:
        with open(RESULTS) as f:
            return json.load(f)
    except OSError:
        return {}


def save(d):
    with open(RESULTS, "w") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)


def matched(name, result):
    text = json.dumps({k: result.get(k) for k in ("title", "summary", "root_cause", "solution")}, ensure_ascii=False)
    return all(re.search(p, text, re.I) for p in SCENARIOS[name]["expect"])


def evaluate(names):
    alerts, res = firing(), load()
    for n in names:
        res[n] = {"alerts": sorted({a["labels"]["alertname"] for a in alerts.get(n, [])})}
    todo = {n: alerts[n] for n in names if n in alerts}
    _, out = sh(["kubectl", "-n", "monitoring", "exec", "-i", "deploy/ai-agent-eval", "--", "python", "-c", EVAL], json.dumps(todo), timeout=3000)
    for line in out.splitlines():
        if line.startswith("RESULT "):
            d = json.loads(line[7:])
            n = d.pop("name")
            res[n].update(d, matched="result" in d and matched(n, d["result"]))
    save(res)
    report(names)


def commands(result):
    sol = result.get("solution")
    return [c for c in (str((x or {}).get("command") or "").strip() for x in (sol if isinstance(sol, list) else []) if isinstance(x, dict) or x is None) if c]


def healthy(name):
    ns, (kind, target) = "ait-" + name, SCENARIOS[name]["healthy"].split("/", 1)
    if kind == "gone":
        return sh(["kubectl", "-n", ns, "get", target])[0] != 0
    if kind == "hpa":
        c = (get("hpa", target, "-n", ns) or {}).get("status", {}).get("conditions", [])
        return any(x["type"] == "ScalingActive" and x["status"] == "True" for x in c)
    if kind == "job":
        return any((j.get("status") or {}).get("succeeded") for j in (get("job", "-n", ns) or {"items": []})["items"])
    d = get("deploy", target, "-n", ns)
    if not d:
        return False
    want, st = d["spec"].get("replicas", 1), d.get("status", {})
    if want < 1 or st.get("availableReplicas", 0) < want or st.get("updatedReplicas", 0) < want:
        return False
    for p in (get("pod", "-n", ns, "-l", "app=" + target) or {"items": []})["items"]:
        if p["status"].get("phase") in ("Failed", "Succeeded"):   # 先前被驅逐的 Pod 會留著紀錄
            continue
        # 穩定執行 25 秒以上才算恢復
        for c in p["status"].get("containerStatuses", []):
            start = c.get("state", {}).get("running", {}).get("startedAt")
            if not c.get("ready") or not start or (datetime.now(timezone.utc) - datetime.fromisoformat(start.replace("Z", "+00:00"))).total_seconds() < 25:
                return False
    return True


def fix(names):
    res = load()

    def one(n):
        r = res.get(n, {})
        if not r.get("result") or not SCENARIOS[n]["healthy"]:
            return
        log = []
        for c in commands(r["result"]):
            if re.search(r"<[^<>\n]*[^\x00-\x7f][^<>\n]*>|<[a-z][\w-]*>", c):
                log.append({"cmd": c, "skip": "需要人填值"})
                continue
            rc, out = sh(["kubectl", "-n", RUNNER_NS, "exec", "-i", "runner", "--", "timeout", "60", "bash", "-s"], c + "\n", timeout=90)
            log.append({"cmd": c, "rc": rc, "out": out[-400:]})
        ok = False
        for _ in range(30):
            if healthy(n):
                ok = True
                break
            time.sleep(6)
        if not ok and any("skip" in x for x in log):
            ok = "human"
        r.update(fix=log, fixed=ok)
        with LOCK:
            save(res)
        print(n, {True: "恢復", False: "未恢復", "human": "需人填值"}[ok], flush=True)
    with ThreadPoolExecutor(5) as p:
        list(p.map(one, names))


def report(names):
    res = load()
    for n in names:
        r, s = res.get(n, {}), SCENARIOS[n]
        fixed = "—需人工" if not s["healthy"] else {True: "恢復", False: "未恢復", "human": "需人填值", None: "未測"}[r.get("fixed")]
        print(f"{n:15} 告警={','.join(r.get('alerts', [])) or '無！'}｜原因={'正確' if r.get('matched') else '錯誤'}｜修復={fixed}｜{r.get('sec', '-')}s｜{(r.get('result') or {}).get('title') or r.get('error', '')}")
    done = [res[n] for n in names if n in res]
    auto = [res[n] for n in names if n in res and SCENARIOS[n]["healthy"]]
    print(f"有告警 {sum(bool(r.get('alerts')) for r in done)}/{len(done)}，原因正確 {sum(bool(r.get('matched')) for r in done)}/{len(done)}，"
          f"照指令執行後恢復 {sum(r.get('fixed') is True for r in auto)}/{len(auto)}，需人填值 {sum(r.get('fixed') == 'human' for r in auto)}")


def down(_):
    for n, s in SCENARIOS.items():
        if s["delete"]:
            sh(["kubectl", "-n", "ait-" + n, "patch", s["delete"], "--type=merge", "-p", '{"metadata":{"finalizers":null}}'])
    sh(["kubectl", "delete", "validatingwebhookconfiguration", "ait-policy-check", "--ignore-not-found"])
    print(sh(["kubectl", "delete", "ns", "-l", "ait=true", "--timeout=170s"])[1][-300:])
    sh(["kubectl", "delete", "clusterrole", "ait-fixer", "--ignore-not-found"])


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    actions = {"up": up, "eval": evaluate, "fix": fix, "report": report, "down": down}
    if cmd not in actions:
        raise SystemExit(__doc__)
    actions[cmd](sys.argv[2:] or list(SCENARIOS))
