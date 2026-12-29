#!/usr/bin/env python3
"""驗收「原因藏在 log 裡」的案例：信件有沒有寫出正確的原因和解法。

每個案例是一個反覆退出的 Pod，把事先寫好的 log 印到 stdout，由叢集裡真的 VLAgent 收進 VictoriaLogs；
再用 agent/ 的程式走完整流程（收集 → LLM → 信件），用規則檢查信件內容。只有 metrics 和寄信是假的。

請只在測試叢集執行（例如 kind），需要先裝好 VLAgent 和 VLSingle。replica 案例另外需要 CloudNativePG 的 CRD。
用法：
  logcases.py up                 建立案例（namespace 都以 lc- 開頭），等 3 分鐘讓 log 累積
  logcases.py input [案例…]      不用 LLM：檢查交給 LLM 的資料裡有沒有關鍵的那筆 log
  logcases.py mail N [案例…]     用真的 LLM 各跑 N 次，回報幾次的信件內容正確
  logcases.py patrol [N]         巡檢一次發現 15 個對象時，replica 的問題有沒有被分開處理（沒設定 LLM_URL 時只檢查交給 LLM 的資料）
  logcases.py down               刪除案例
環境變數：VL_URL（VictoriaLogs，例如 port-forward 後的 http://127.0.0.1:9428）；
mail 和 patrol 另外需要 LLM_URL、LLM_MODEL、LLM_API_KEY_FILE。AGENT_DIR、QUERIES_FILE、RUNBOOK_FILE 可指向別的版本來比較。
"""
import json
import os
import re
import subprocess
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
os.environ.setdefault("QUERIES_FILE", os.path.join(ROOT, "config", "queries.toml"))
os.environ.setdefault("RUNBOOK_FILE", os.path.join(ROOT, "config", "runbook.md"))
os.environ.setdefault("KNOWLEDGE_FILE", "/dev/null")
os.environ.setdefault("CLUSTER_NAME", "logcases")
sys.path.insert(0, os.environ.get("AGENT_DIR") or os.path.join(ROOT, "agent"))


def j(**kw):
    return json.dumps(kw, ensure_ascii=False)


def repeat(lines, n):
    return [lines[i % len(lines)] for i in range(n)]


# ---------- 各案例的 log：@T@ 會換成印出的時間 ----------
def cnpg(pod, logger, msg, level="info", **kw):
    return j(level=level, ts="@T@", logger=logger, msg=msg, logging_pod=pod, **kw)


def pg_record(pod, severity, message, backend="startup", **kw):
    return cnpg(pod, "postgres", "record", record={
        "log_time": "@T@", "process_id": "31", "session_id": "6b3372a7.1f", "session_line_num": "4",
        "session_start_time": "@T@", "transaction_id": "0", "error_severity": severity, "sql_state_code": "XX000",
        "message": message, "backend_type": backend, "query_id": "0", **kw})


CONTROLDATA = "\n".join(f"{k}:{' ' * (38 - len(k))}{v}" for k, v in [
    ("pg_control version number", "1700"), ("Catalog version number", "202406281"), ("Database cluster state", "in archive recovery"),
    ("Latest checkpoint location", "23/ED005670"), ("Latest checkpoint's REDO location", "23/ED005638"),
    ("Latest checkpoint's TimeLineID", "2"), ("Latest checkpoint's PrevTimeLineID", "2"), ("Minimum recovery ending location", "23/ED005720"),
    ("Min recovery ending loc's timeline", "2"), ("wal_level setting", "logical"), ("max_connections setting", "100"),
    ("Database block size", "8192"), ("Bytes per WAL segment", "16777216"), ("Data page checksum version", "0")] * 3)
CTRL = [("instance-cluster", "Cluster"), ("instance-database", "Database"), ("instance-publication", "Publication"),
        ("instance-subscription", "Subscription"), ("instance-tablespaces", "Cluster"), ("instance-external-server", "Cluster")]
TRACE = "github.com/cloudnative-pg/machinery/pkg/log.(*logger).Error\n\tpkg/mod/github.com/cloudnative-pg/machinery@v0.3.1/pkg/log/log.go:125"


def replica_lines(pod="pgr-2"):
    """比例照實際環境的一天：5095 筆裡 instance-manager 的 info 約 4300 筆、「starting up」173 筆、關鍵的 timeline 那筆 52 筆。"""
    def im(msg, level="info", **kw):
        return cnpg(pod, "instance-manager", msg, level, **kw)

    def ctl(msg):
        return [im(msg, controller=c, controllerGroup="postgresql.cnpg.io", controllerKind=k) for c, k in CTRL]
    still = im("Instance is still down, will retry in 1 second", controller="instance-cluster", controllerGroup="postgresql.cnpg.io",
               controllerKind="Cluster", Cluster={"name": "pgr", "namespace": "lc-db"}, namespace="lc-db", name="pgr", reconcileID="@R@")
    starting = pg_record(pod, "FATAL", "the database system is starting up", "client backend", user_name="postgres",
                         database_name="postgres", connection_from="[local]", sql_state_code="57P03")
    return ([im("Starting CloudNativePG Instance Manager"), im("Checking for free disk space for WALs before starting PostgreSQL"),
             im("starting tablespace manager"), im("starting external server manager"), im("starting controller-runtime manager")]
            + ctl("Starting EventSource") + ctl("Starting Controller") + ctl("Starting workers")
            + [im("Starting webserver", address=a) for a in (":8000", ":9187", "localhost:8010")]
            + [im("Refreshed configuration file", filename="/var/lib/postgresql/data/pgdata/custom.conf")] * 2
            + [im("postmaster started", postMasterPID=27),
               cnpg(pod, "postgres", "@T@ [27] LOG:  redirecting log output to logging collector process", pipe="stderr"),
               pg_record(pod, "LOG", "starting PostgreSQL 17.5 (Debian 17.5-1.pgdg110+1) on x86_64-pc-linux-gnu", "postmaster"),
               pg_record(pod, "LOG", "listening on IPv4 address \"0.0.0.0\", port 5432", "postmaster"),
               pg_record(pod, "LOG", "database system was shut down in recovery at 2026-01-01 00:00:00 UTC"),
               pg_record(pod, "LOG", "entering standby mode")]
            + [still, starting, still, still, starting, still, starting, still]
            + [pg_record(pod, "FATAL", "requested timeline 3 is not a child of this server's history",
                         detail="Latest checkpoint is at 23/ED005670 on timeline 2, but in the history of the requested timeline, "
                                "the server forked off from that timeline at 23/EC00E738."),
               pg_record(pod, "LOG", "startup process (PID 31) exited with exit code 1", "postmaster"),
               pg_record(pod, "LOG", "aborting startup due to startup process failure", "postmaster"),
               pg_record(pod, "LOG", "database system is shut down", "postmaster"),
               im("postmaster exited", postmasterExitStatus="exit status 1", postMasterPID=27),
               im("Extracting pg_controldata information", reason="postmaster has exited"),
               cnpg(pod, "pg_controldata", CONTROLDATA, pipe="stdout"),
               im("DB not available, will retry", err="context canceled"),
               im("DB not available", "error", error="context canceled", stacktrace=TRACE),
               im("PostgreSQL process exited with errors", "error", error="exit status 1", stacktrace=TRACE),
               im("Stopping and waiting for non leader election runnables"), im("Stopping and waiting for leader election runnables"),
               im("error received after stop sequence was engaged", "error", error="exit status 1", stacktrace=TRACE)]
            + ctl("Shutdown signal received, waiting for all workers to finish") + ctl("All workers finished")
            + [im("Exited log pipe", fileName=f"/controller/log/postgres{x}") for x in ("", ".csv", ".json")]
            + [im("Webserver exited", address=a) for a in (":8000", ":9187", "localhost:8010")]
            + [im("Terminated RoleSynchronizer loop"), im("Stopping and waiting for caches"), im("Stopping and waiting for webhooks"),
               im("Stopping and waiting for HTTP servers"), im("Wait completed, proceeding to shutdown the manager"),
               im("Checking for free disk space for WALs after PostgreSQL finished")])


def ecs(level, message, **kw):   # Java 常見的 ECS 格式：等級在 log.level，例外在 error.*
    return j(**{"@timestamp": "@T@", "log.level": level, "message": message, "service.name": "orders",
                "process.thread.name": "main", "log.logger": "com.example.orders.Application", **kw})


CONFIG_LINES = (
    [ecs("INFO", "Starting OrdersApplication v2.4.1 using Java 21"), ecs("INFO", "The following 1 profile is active: \"prod\""),
     ecs("INFO", "Tomcat initialized with port 8080 (http)"), ecs("INFO", "HikariPool-1 - Starting..."), ecs("INFO", "HikariPool-1 - Start completed.")]
    + [ecs("WARN", "Exception encountered during context initialization - cancelling refresh attempt"),
       ecs("ERROR", "Application run failed", **{
           "error.type": "org.springframework.beans.factory.BeanCreationException",
           "error.message": "Error creating bean with name 'paymentClient': Injection of autowired dependencies failed; "
                            "Could not resolve placeholder 'PAYMENT_API_URL' in value \"${PAYMENT_API_URL}\"",
           "error.stack_trace": "org.springframework.beans.factory.BeanCreationException: Error creating bean with name 'paymentClient'\n"
                                "\tat org.springframework.beans.factory.annotation.AutowiredAnnotationBeanPostProcessor.postProcessProperties\n"
                                "Caused by: java.lang.IllegalArgumentException: Could not resolve placeholder 'PAYMENT_API_URL'"})]
    + repeat([ecs("INFO", f"Shutting down ExecutorService 'taskExecutor-{i}'") for i in range(1, 9)]
             + [ecs("INFO", "HikariPool-1 - Shutdown initiated..."), ecs("INFO", "HikariPool-1 - Shutdown completed."),
                ecs("INFO", "Stopping service [Tomcat]"), ecs("INFO", "Closing JPA EntityManagerFactory for persistence unit 'default'")], 60))


def pino(level, msg, **kw):      # Node.js pino：等級是數字（50 = error、60 = fatal），錯誤在 err.*
    return j(level=level, time=1700000000000, pid=1, hostname="events-0", name="events", msg=msg, **kw)


DISK_LINES = (
    [pino(30, "loading segments", dir="/data/segments", count=418), pino(30, "replaying write-ahead log", file="/data/wal/000042.log")]
    + [pino(50, "write failed", err={"type": "Error", "message": "ENOSPC: no space left on device, write", "code": "ENOSPC",
                                     "syscall": "write", "errno": -28}, file="/data/wal/000043.log"),
       pino(60, "cannot open write-ahead log, exiting", err={"type": "Error", "message": "ENOSPC: no space left on device, open '/data/wal/000043.log'",
                                                             "code": "ENOSPC", "syscall": "open", "path": "/data/wal/000043.log"})]
    + repeat([pino(30, "closing consumer connection", consumer=f"c-{i}") for i in range(1, 7)]
             + [pino(30, "flushing metrics"), pino(30, "http server closed"), pino(30, "waiting for in-flight requests", pending=0)], 70))

DEP_LINES = (   # logfmt 純文字
    ['time=@T@ level=info msg="starting cart" version=1.8.2', 'time=@T@ level=info msg="config loaded" file=/etc/cart/config.yaml',
     'time=@T@ level=info msg="connecting to cache" addr=redis-cart.lc-shop.svc.cluster.local:6379']
    + ['time=@T@ level=warn msg="cache not ready, retrying" attempt=%d' % i for i in range(1, 6)]
    + ['time=@T@ level=error msg="startup check failed" component=cache err="dial tcp: lookup redis-cart.lc-shop.svc.cluster.local on 10.96.0.10:53: no such host"']
    + repeat(['time=@T@ level=info msg="closing http listener"'] + ['time=@T@ level=info msg="draining worker" id=%d' % i for i in range(8)]
             + ['time=@T@ level=info msg="worker stopped" id=%d' % i for i in range(8)], 60))

SILENT_LINES = ['starting report worker', 'loading plugins', 'worker ready, waiting for jobs']


def pod_spec(lines_cm, container="app", claim=None, code=1, sleep=15):
    """把 ConfigMap 裡的 log 印出來後退出。"""
    script = ('T=$(date -u +%Y-%m-%dT%H:%M:%SZ); sed "s/@T@/$T/g; s/@R@/$(cat /proc/sys/kernel/random/uuid)/g" /case/lines; '
              f'sleep {sleep}; exit {code}')
    vols = [{"name": "case", "configMap": {"name": lines_cm}}] + ([{"name": "data", "persistentVolumeClaim": {"claimName": claim}}] if claim else [])
    mounts = [{"name": "case", "mountPath": "/case"}] + ([{"name": "data", "mountPath": "/data"}] if claim else [])
    return {"terminationGracePeriodSeconds": 1, "volumes": vols, "containers": [{
        "name": container, "image": "docker.io/library/busybox:1.36", "imagePullPolicy": "IfNotPresent",
        "command": ["sh", "-c", script], "volumeMounts": mounts}]}


def deployment(ns, name, lines, **kw):
    spec = pod_spec(name + "-log", **kw)
    return [{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name + "-log", "namespace": ns}, "data": {"lines": "\n".join(lines) + "\n"}},
            {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "namespace": ns},
             "spec": {"replicas": 1, "selector": {"matchLabels": {"app": name}},
                      "template": {"metadata": {"labels": {"app": name}}, "spec": spec}}}]


def pvc(ns, name):
    return {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {"name": name, "namespace": ns},
            "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}}}


# must：信件每一條都要符合；must_not：都不能出現。evidence：交給 LLM 的資料裡一定要有的字。
MUTATES = r"# 會(變更環境|永久刪除資料)"
CASES = {
    "replica": {
        "ns": "lc-db", "pod": "pgr-2", "container": "postgres",
        "evidence": ["requested timeline 3 is not a child of this server's history", "forked off from that timeline at 23/EC00E738"],
        "must": [r"timeline", r"分岔|分叉|分歧|不一致|對不上|不是.{0,20}(子|child)|fork|歷史|history",
                 r"delete\s+(pvc|persistentvolumeclaims?)\b[^\n]*pgr-2|delete[^\n]*\bpvc/pgr-2|cnpg\s+destroy\s+pgr\s+2",
                 r"會永久刪除資料", r"備份|主庫|primary|pgr-1"],
        "must_not": [r"delete\s+(pvc|persistentvolumeclaims?)\b[^\n]*pgr-1\b|pvc/pgr-1\b"]},
    "config": {
        "ns": "lc-web", "deployment": "orders", "container": "app",
        "evidence": ["Could not resolve placeholder 'PAYMENT_API_URL'"],
        "must": [r"PAYMENT_API_URL", r"環境變數|env|設定|ConfigMap"], "must_not": [r"delete\s+(pvc|pod)\b"]},
    "disk": {
        "ns": "lc-queue", "pod": "events-0", "container": "app",
        "evidence": ["ENOSPC: no space left on device", "/data/wal/000043.log"],
        "must": [r"ENOSPC|no space left|空間|滿", r"/data|PVC|磁碟|volume"], "must_not": [r"刪[掉除]\s*Pod.{0,12}(重建|重啟)就"]},
    "dependency": {
        "ns": "lc-shop", "deployment": "cart", "container": "app",
        "evidence": ["lookup redis-cart.lc-shop.svc.cluster.local", "no such host"],
        "must": [r"redis-cart", r"Service|DNS|解析|不存在|no such host"], "must_not": [r"delete\s+pvc"]},
    "unknown": {   # log 裡沒有原因：信要明說缺什麼，只給查詢指令
        "ns": "lc-batch", "deployment": "report", "container": "app",
        "evidence": ["worker ready, waiting for jobs"],
        "must": [r"AI 信心：低", r"缺|不足|沒有|無法確定|看不出", r"kubectl[^\n]*(logs|describe|get)"], "must_not": [MUTATES]},
}


def sh(args, data=None, check=True):
    p = subprocess.run(args, input=data, capture_output=True, text=True)
    if check and p.returncode:
        raise SystemExit(f"{' '.join(args[:6])}: {p.stderr[:600]}")
    return p.stdout


def apply(objects):
    sh(["kubectl", "apply", "-f", "-"], json.dumps({"apiVersion": "v1", "kind": "List", "items": objects}))


def up():
    apply([{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": c["ns"]}} for c in CASES.values()])
    apply(deployment("lc-web", "orders", CONFIG_LINES) + deployment("lc-shop", "cart", DEP_LINES) + deployment("lc-batch", "report", SILENT_LINES))
    # 磁碟滿：StatefulSet 加 PVC
    sts = deployment("lc-queue", "events", DISK_LINES, claim="data-events-0")
    sts[1].update(kind="StatefulSet")
    sts[1]["spec"].update(serviceName="events")
    apply([pvc("lc-queue", "data-events-0")] + sts)
    # replica：真的 Cluster 物件（關掉 operator 的調和），Pod 和 PVC 自己建，長得跟 CloudNativePG 的一樣
    apply([{"apiVersion": "postgresql.cnpg.io/v1", "kind": "Cluster",
            "metadata": {"name": "pgr", "namespace": "lc-db", "annotations": {"cnpg.io/reconciliationLoop": "disabled"}},
            "spec": {"instances": 2, "storage": {"size": "1Gi"}}}])
    uid = json.loads(sh(["kubectl", "-n", "lc-db", "get", "cluster", "pgr", "-o", "json"]))["metadata"]["uid"]
    owner = [{"apiVersion": "postgresql.cnpg.io/v1", "kind": "Cluster", "name": "pgr", "uid": uid, "controller": True}]
    primary = [cnpg("pgr-1", "postgres", "record", record={"log_time": "@T@", "error_severity": "LOG", "backend_type": "checkpointer",
                                                          "message": "checkpoint complete: wrote 12 buffers (0.1%)"})]
    objs = []
    for pod, role, lines, code, sleep in (("pgr-1", "primary", primary, 0, 86400), ("pgr-2", "replica", replica_lines(), 1, 15)):
        objs += [{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": pod + "-log", "namespace": "lc-db"}, "data": {"lines": "\n".join(lines) + "\n"}},
                 pvc("lc-db", pod),
                 {"apiVersion": "v1", "kind": "Pod", "metadata": {
                     "name": pod, "namespace": "lc-db", "ownerReferences": owner,
                     "labels": {"cnpg.io/cluster": "pgr", "cnpg.io/instanceName": pod, "cnpg.io/instanceRole": role, "cnpg.io/podRole": "instance", "role": role}},
                  "spec": {**pod_spec(pod + "-log", "postgres", pod, code, sleep), "restartPolicy": "Always"}}]
    apply(objs)
    print("已建立，等 3 分鐘讓 Pod 重啟幾次再驗收")


def down():
    sh(["kubectl", "delete", "ns", "--wait=false", *sorted({c["ns"] for c in CASES.values()})], check=False)


# ---------- 在本機跑 agent 的流程 ----------
def load_agent():
    import clients
    import k8s
    import main
    import notify

    def k8s_get(path, params=None):
        return json.loads(sh(["kubectl", "get", "--raw", path]))

    def k8s_state(kind, ns=None, name=None):
        base, plural = k8s.KINDS[kind]
        p = subprocess.run(["kubectl", "get", "--raw", base + (f"/namespaces/{ns}" if ns else "") + "/" + plural + (f"/{name}" if name else "")],
                           capture_output=True, text=True)
        if p.returncode:
            if name and "NotFound" in p.stderr:
                return []
            raise clients.QueryError(p.stderr[:200])
        d = json.loads(p.stdout)
        return [d] if name else d.get("items", [])
    clients.k8s_get, clients.k8s_state, clients.alert_rule = k8s_get, k8s_state, lambda name: None
    clients.query_metrics = lambda q: []
    main.cluster._cache.update(at=float("inf"), names={"logcases"})
    mails = []
    notify.send = lambda subject, text, page: mails.append(subject + "\n" + text)
    return main, clients, mails


def alert_of(case):
    c = CASES[case]
    pod = c.get("pod")
    if not pod:   # Deployment 的 Pod 名稱每次不同
        pods = json.loads(sh(["kubectl", "-n", c["ns"], "get", "pod", "-l", "app=" + c["deployment"], "-o", "json"]))["items"]
        pod = pods[0]["metadata"]["name"]
    return {"status": "firing", "startsAt": "-", "annotations": {"summary": f"{pod} 的 container {c['container']} 反覆重啟"},
            "labels": {"alertname": "PodCrashLooping", "severity": "warning", "cluster": "logcases", "namespace": c["ns"], "pod": pod, "container": c["container"]}}


def judge(case, text):
    c = CASES[case]
    return ([f"缺少 /{p}/" for p in c["must"] if not re.search(p, text, re.I)]
            + [f"不該出現 /{p}/" for p in c["must_not"] if re.search(p, text, re.I)])


def run_input(names):
    """假的 LLM：只記下收到的資料，檢查關鍵的 log 有沒有在裡面。"""
    main, clients, mails = load_agent()
    seen, bad = [], 0
    answer = json.dumps({"title": "t", "needs_action": True, "summary": "s", "root_cause": "r", "confidence": "中", "solution": [], "verify": "", "evidence": [], "related": []})

    def chat(messages, *a, **kw):
        seen.append(messages[1]["content"])
        return {"content": answer}
    clients.chat = chat
    for n in names:
        main.known.seen.clear()
        seen.clear()
        main.handle([alert_of(n)])
        body = seen[0] if seen else ""
        missing = [e for e in CASES[n]["evidence"] if e not in body]
        bad += bool(missing)
        print(f"{'FAIL' if missing else 'OK  '} {n}: 交給 LLM {len(body)} 字元" + (f"，找不到：{missing}" if missing else "，關鍵 log 都在"))
        if os.environ.get("DUMP"):
            with open(os.path.join(os.environ["DUMP"], n + ".txt"), "w") as f:
                f.write(body)
    return bad


def run_mail(times, names):
    main, clients, mails = load_agent()
    bad = 0
    for n in names:
        ok, notes = 0, []
        for i in range(times):
            main.known.seen.clear()
            mails.clear()
            main.handle([alert_of(n)])
            text = "\n".join(mails)
            errors = judge(n, text) if mails else ["沒有寄信"]
            ok += not errors
            notes += [f"  第 {i + 1} 次：{'；'.join(errors)}"] * bool(errors)
            if os.environ.get("DUMP"):
                with open(os.path.join(os.environ["DUMP"], f"{n}-{i + 1}.mail.txt"), "w") as f:
                    f.write(text)
        bad += ok < times
        print(f"{n}: {ok}/{times} 次正確\n" + "\n".join(notes))
    return bad


def run_patrol(times):
    """控制面短暫中斷讓 14 個 Pod 各重啟一次，同時 replica 一直啟動失敗：replica 要有自己的一封信，內容正確。"""
    main, clients, mails = load_agent()
    pods = [(p["metadata"]["namespace"], p["metadata"]["name"], p["spec"]["containers"][0]["name"])
            for p in json.loads(sh(["kubectl", "get", "pod", "-A", "-o", "json"]))["items"] if not p["metadata"]["namespace"].startswith("lc-")][:14]
    rows = [({"namespace": ns, "pod": pod, "container": c}, 1.0) for ns, pod, c in pods] + [({"namespace": "lc-db", "pod": "pgr-2", "container": "postgres"}, 12.0)]
    clients.query_metrics = lambda q: rows if "restarts_total" in q and "and on (namespace, pod) (last_over_time" in q else []
    bad, fake, seen = 0, not os.environ.get("LLM_URL"), []
    if fake:   # 沒有設定 LLM：只檢查有沒有分開分析、replica 那一次的資料裡有沒有關鍵的 log
        def chat(messages, *a, **kw):
            seen.append(messages[1]["content"])
            who = "pgr-2" if "### pgr-2 " in seen[-1] else "其他"
            return {"content": json.dumps({"title": who, "needs_action": True, "summary": who, "root_cause": "r", "confidence": "中", "solution": []})}
        clients.chat = chat
    for i in range(times):
        main.known.seen.clear()
        main.patrol_known.seen.clear()
        mails.clear()
        seen.clear()
        main.patrol()
        mine = [m for m in mails if "pgr-2" in m]
        if len(mine) != 1:
            errors = ["replica 沒有自己的信"]
        elif fake:
            body = next(x for x in seen if "### pgr-2 " in x)
            errors = [f"資料裡找不到 {e}" for e in CASES["replica"]["evidence"] if e not in body] + ["其他 namespace 的資料混在一起"] * ("### coredns" in body)
        else:
            errors = judge("replica", mine[0]) + ["和其他 namespace 混在同一封"] * bool(re.search(r"kube-system|coredns", mine[0]))
        bad += bool(errors)
        print(f"第 {i + 1} 次：{len(rows)} 個對象，寄出 {len(mails)} 封；replica {'OK' if not errors else '；'.join(errors)}")
        if os.environ.get("DUMP"):
            with open(os.path.join(os.environ["DUMP"], f"patrol-{i + 1}.mail.txt"), "w") as f:
                f.write("\n\n==========\n\n".join(mails))
    return bad


if __name__ == "__main__":
    cmd, args = (sys.argv[1:2] or ["help"])[0], sys.argv[2:]
    if cmd == "up":
        up()
    elif cmd == "down":
        down()
    elif cmd == "input":
        sys.exit(run_input(args or list(CASES)))
    elif cmd == "mail":
        sys.exit(run_mail(int(args[0]), args[1:] or list(CASES)))
    elif cmd == "patrol":
        sys.exit(run_patrol(int(args[0]) if args else 1))
    else:
        print(__doc__)
