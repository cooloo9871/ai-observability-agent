"""K8s 常見故障情境。每個情境有自己的 namespace（ait-<名稱>）。

expect：結論必須命中的關鍵字（正規表示式，全部都要符合），用來判斷是否找對原因。
healthy：修復後應該恢復的對象。None 代表需要人提供資訊（例如密碼），只評分析、不評修復。
"""
NGINX, BUSYBOX, PYTHON = "docker.io/library/nginx:1.27-alpine", "busybox:1.36", "docker.io/library/python:3.12-slim"
SCENARIOS = {}


def scenario(name, desc, expect, objects, healthy="deploy/app", ns_labels=None, then=None, delete=None):
    SCENARIOS[name] = dict(desc=desc, expect=expect, objects=objects, healthy=healthy,
                           ns_labels=ns_labels or {}, then=then or [], delete=delete)


def obj(api, kind, name, **body):
    return {"apiVersion": api, "kind": kind, "metadata": {"name": name}, **body}


def ctr(image=NGINX, sh=None, name="app", **kw):
    c = {"name": name, "image": image, **kw}
    if sh:
        c["command"] = ["sh", "-c", sh]
    return c


def hide_code(objects):
    """把 sh -c、python -uc 的程式移到 ConfigMap（agent 讀不到），避免 AI 直接從 command 看到答案。"""
    out, files = [], {}
    for o in objects:
        spec = o.get("spec", {}).get("template", {}).get("spec")
        if not spec:
            continue
        used = False
        for c in spec.get("initContainers", []) + spec["containers"]:
            cmd = c.get("command", [])
            if cmd[:2] in (["sh", "-c"], ["python", "-uc"]):
                f = f"main{len(files)}" + (".sh" if cmd[0] == "sh" else ".py")
                files[f], used = cmd[2], True
                c["command"] = [cmd[0], "/opt/app/" + f] if cmd[0] == "sh" else ["python", "-u", "/opt/app/" + f]
                c["volumeMounts"] = c.get("volumeMounts", []) + [{"name": "code", "mountPath": "/opt/app"}]
        if used:
            spec["volumes"] = spec.get("volumes", []) + [{"name": "code", "configMap": {"name": "CODE"}}]
            out.append(spec)
    return out, files


def deploy(*containers, name="app", replicas=1, **pod):
    return obj("apps/v1", "Deployment", name, spec={
        "replicas": replicas, "selector": {"matchLabels": {"app": name}},
        "template": {"metadata": {"labels": {"app": name}}, "spec": {"containers": list(containers), "terminationGracePeriodSeconds": 1, **pod}}})


def service(name, selector, port=80, target=80):
    return obj("v1", "Service", name, spec={"selector": {"app": selector}, "ports": [{"port": port, "targetPort": target}]})


def client(url):
    """持續呼叫後端，失敗就結束，模擬依賴其他服務的應用。"""
    return ctr(BUSYBOX, "sleep 5; while wget -q -T 5 -O /dev/null $BACKEND_URL 2>/tmp/e; do sleep 5; done; "
                        "echo \"ERROR request to $BACKEND_URL failed: $(cat /tmp/e)\"; exit 1", env=[{"name": "BACKEND_URL", "value": url}])


def job(sh, **spec):
    return obj("batch/v1", "Job", "app", spec={"template": {"spec": {"restartPolicy": "Never", "containers": [ctr(BUSYBOX, sh)]}}, **spec})


SLEEP = "echo INFO started; sleep infinity"

# ---- 映像檔與啟動設定 ----
scenario("image-tag", "映像檔版本不存在", ["notexist"], [deploy(ctr("docker.io/library/nginx:1.99-notexist"))])
scenario("image-auth", "私有 registry 沒有憑證", ["imagePullSecret|憑證|認證|權限|denied|私有"], [deploy(ctr("ghcr.io/cooloo9871/private-demo:1.0"))], None)
scenario("cm-missing", "參照的 ConfigMap 不存在", ["app-config"], [deploy(ctr(BUSYBOX, SLEEP, envFrom=[{"configMapRef": {"name": "app-config"}}]))])
scenario("secret-key", "Secret 存在，但 key 名稱寫錯", ["db-auth", "password"], [
    obj("v1", "Secret", "db-auth", stringData={"pass": "demo-only"}),
    deploy(ctr(BUSYBOX, SLEEP, env=[{"name": "DB_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "db-auth", "key": "password"}}}]))], None)
scenario("volume-missing", "掛載的 Secret 不存在", ["tls-cert"], [
    deploy(ctr(volumeMounts=[{"name": "tls", "mountPath": "/tls"}]), volumes=[{"name": "tls", "secret": {"secretName": "tls-cert"}}])], None)
scenario("bad-command", "執行檔不存在", ["/app/server"], [deploy(ctr(BUSYBOX, command=["/app/server"]))], None)
scenario("env-missing", "缺少必要的環境變數", ["DATABASE_URL"], [
    deploy(ctr(BUSYBOX, '[ -n "$DATABASE_URL" ] || { echo "FATAL: environment variable DATABASE_URL is required"; exit 1; }; sleep infinity'))], None)
scenario("config-syntax", "ConfigMap 內的 nginx 設定語法錯誤", ["listenn|default.conf"], [
    obj("v1", "ConfigMap", "nginx-conf", data={"default.conf": "server {\n  listenn 80;\n  location / { return 200 'ok'; }\n}\n"}),
    deploy(ctr(volumeMounts=[{"name": "c", "mountPath": "/etc/nginx/conf.d"}]), volumes=[{"name": "c", "configMap": {"name": "nginx-conf"}}])], None)
scenario("init-fail", "init container 讀取的檔名錯誤", ["init.sql", "schema", "key|檔名|檔案|內容"], [
    obj("v1", "ConfigMap", "schema", data={"schema.sql": "select 1;"}),
    deploy(ctr(BUSYBOX, SLEEP), initContainers=[ctr(BUSYBOX, "cat /sql/init.sql", name="load-schema", volumeMounts=[{"name": "s", "mountPath": "/sql"}])],
           volumes=[{"name": "s", "configMap": {"name": "schema"}}])], None)
scenario("poststart", "postStart hook 失敗", ["postStart"], [
    deploy(ctr(BUSYBOX, SLEEP, lifecycle={"postStart": {"exec": {"command": ["/scripts/register.sh"]}}}))])
scenario("port-conflict", "同一個 Pod 的兩個 container 搶同一個 port", ["80", "佔用|衝突|in use|相同|同一"], [deploy(ctr(), ctr(name="sidecar"))])

scenario("arch", "映像檔的 CPU 架構與 Node 不符", ["架構|arch|arm64|amd64"], [deploy(ctr("docker.io/arm64v8/busybox:1.36", command=["sleep", "infinity"]))], None)
scenario("not-executable", "掛載的啟動腳本沒有執行權限", ["defaultMode|執行權限|permission"], [
    obj("v1", "ConfigMap", "scripts", data={"start.sh": "#!/bin/sh\necho INFO started\nsleep infinity\n"}),
    deploy(ctr(BUSYBOX, command=["/scripts/start.sh"], volumeMounts=[{"name": "s", "mountPath": "/scripts"}]), volumes=[{"name": "s", "configMap": {"name": "scripts"}}])])
scenario("exit-zero", "一次性工作誤用 Deployment，正常結束後一直重啟", ["Job|結束|exit ?(code)? ?0|exitCode=0|Completed"], [deploy(ctr(BUSYBOX, "echo 'INFO migration finished'"))], None)
# 不測未允許的 sysctl：K8s 會無限重建 Pod，數分鐘內產生上千個，不適合共用環境

# ---- 健康檢查 ----
scenario("slow-start", "啟動慢，還沒好就被 liveness probe 砍掉", ["liveness", "startupProbe|initialDelay"], [
    deploy(ctr(PYTHON, command=["python", "-uc", "import time,http.server as h\nprint('INFO loading model, about 45s')\ntime.sleep(45)\nprint('INFO listening on 8000')\nh.HTTPServer(('',8000),h.SimpleHTTPRequestHandler).serve_forever()"],
               livenessProbe={"httpGet": {"path": "/", "port": 8000}, "initialDelaySeconds": 5, "periodSeconds": 5, "failureThreshold": 3}))])
scenario("liveness-port", "liveness probe 的 port 寫錯", ["8080", "liveness"], [
    deploy(ctr(livenessProbe={"httpGet": {"path": "/", "port": 8080}, "periodSeconds": 3, "failureThreshold": 2}))])
scenario("readiness-path", "readiness probe 的路徑寫錯", ["/ready", "readiness"], [
    deploy(ctr(readinessProbe={"httpGet": {"path": "/ready", "port": 80}, "periodSeconds": 5}))])

# ---- 資源 ----
scenario("oom", "記憶體上限太低", ["記憶體|memory"], [
    deploy(ctr(PYTHON, command=["python", "-uc", "import time\nprint('INFO loading cache')\ntime.sleep(10)\nx=bytearray(150*1024*1024)\nprint('INFO ready')\ntime.sleep(1e6)"],
               resources={"limits": {"memory": "64Mi"}, "requests": {"memory": "32Mi"}}))])
scenario("ephemeral", "暫存空間超過上限被驅逐", ["ephemeral|暫存|臨時"], [
    deploy(ctr(BUSYBOX, "sleep 5; dd if=/dev/zero of=/tmp/cache bs=1M count=60; sleep infinity", resources={"limits": {"ephemeral-storage": "20Mi"}}))])
scenario("cpu-request", "CPU request 超過所有節點", ["cpu", "request|需求|要求|請求"], [deploy(ctr(resources={"requests": {"cpu": "64"}}))])

# ---- 排程 ----
scenario("node-selector", "nodeSelector 沒有符合的節點", ["disktype"], [deploy(ctr(), nodeSelector={"disktype": "ssd"})])
scenario("anti-affinity", "副本數多於節點，反親和性無法滿足", ["affinity|親和"], [
    deploy(ctr(), replicas=7, affinity={"podAntiAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": [
        {"labelSelector": {"matchLabels": {"app": "app"}}, "topologyKey": "kubernetes.io/hostname"}]}})])
scenario("host-port", "hostPort 衝突", ["hostPort|18080"], [
    deploy(ctr(ports=[{"containerPort": 80, "hostPort": 18080}]), replicas=2, nodeSelector={"kubernetes.io/hostname": "w1"})])

scenario("priority-class", "PriorityClass 不存在", ["priority"], [deploy(ctr(), priorityClassName="high-priority")])
scenario("runtime-class", "RuntimeClass 不存在", ["runtimeClass|gvisor"], [deploy(ctr(), runtimeClassName="gvisor")])

# ---- 儲存 ----
scenario("access-mode", "StorageClass 不支援 ReadWriteMany", ["ReadWriteMany|RWX|accessMode"], [
    obj("v1", "PersistentVolumeClaim", "shared", spec={"storageClassName": "local-path", "accessModes": ["ReadWriteMany"], "resources": {"requests": {"storage": "1Gi"}}}),
    deploy(ctr(volumeMounts=[{"name": "d", "mountPath": "/data"}]), volumes=[{"name": "d", "persistentVolumeClaim": {"claimName": "shared"}}])])
scenario("host-path", "hostPath 目錄不存在", ["/data/app-not-exist"], [
    deploy(ctr(volumeMounts=[{"name": "d", "mountPath": "/data"}]), volumes=[{"name": "d", "hostPath": {"path": "/data/app-not-exist", "type": "Directory"}}])])
scenario("storageclass", "StorageClass 不存在", ["fast-ssd"], [
    obj("v1", "PersistentVolumeClaim", "data", spec={"storageClassName": "fast-ssd", "accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}}),
    deploy(ctr(volumeMounts=[{"name": "d", "mountPath": "/data"}]), volumes=[{"name": "d", "persistentVolumeClaim": {"claimName": "data"}}])])
scenario("pvc-missing", "PVC 不存在", ["app-data"], [
    deploy(ctr(volumeMounts=[{"name": "d", "mountPath": "/data"}]), volumes=[{"name": "d", "persistentVolumeClaim": {"claimName": "app-data"}}])])
scenario("readonly-fs", "唯讀檔案系統導致無法寫入", ["read-?only|唯讀"], [deploy(ctr(securityContext={"readOnlyRootFilesystem": True}))])

# ---- 權限與准入控制 ----
scenario("non-root", "要求非 root，但映像檔以 root 執行", ["root"], [deploy(ctr(BUSYBOX, SLEEP, securityContext={"runAsNonRoot": True}))])
scenario("sa-missing", "ServiceAccount 不存在", ["app-sa"], [deploy(ctr(), serviceAccountName="app-sa")])
scenario("pod-security", "違反 Pod Security 標準", ["PodSecurity|Pod Security|restricted"], [deploy(ctr(BUSYBOX, SLEEP))],
         ns_labels={"pod-security.kubernetes.io/enforce": "restricted"})
scenario("quota", "超過 ResourceQuota", ["quota|配額"], [
    obj("v1", "ResourceQuota", "team-quota", spec={"hard": {"requests.cpu": "100m"}}), deploy(ctr(resources={"requests": {"cpu": "300m"}}))])
scenario("limit-range", "超過 LimitRange 上限", ["LimitRange|128Mi"], [
    obj("v1", "LimitRange", "mem-limit", spec={"limits": [{"type": "Container", "max": {"memory": "128Mi"}}]}),
    deploy(ctr(resources={"limits": {"memory": "512Mi"}, "requests": {"memory": "64Mi"}}))])
scenario("webhook", "准入 webhook 的後端不存在", ["webhook"], [
    obj("admissionregistration.k8s.io/v1", "ValidatingWebhookConfiguration", "ait-policy-check", webhooks=[{
        "name": "check.ait.example.com", "admissionReviewVersions": ["v1"], "sideEffects": "None", "failurePolicy": "Fail", "timeoutSeconds": 2,
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ait-webhook"}},
        "clientConfig": {"service": {"name": "policy-server", "namespace": "ait-webhook", "path": "/validate"}},
        "rules": [{"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE"], "resources": ["pods"]}]}]),
    deploy(ctr())], None)
scenario("rbac", "應用呼叫 K8s API 沒有權限", ["pods", "Role|權限|forbidden"], [deploy(ctr(PYTHON, command=["python", "-uc", """
import ssl,sys,time,urllib.request as u,urllib.error
d='/var/run/secrets/kubernetes.io/serviceaccount/'
while True:
    try:
        r=u.Request('https://kubernetes.default.svc/api/v1/namespaces/'+open(d+'namespace').read()+'/pods',headers={'Authorization':'Bearer '+open(d+'token').read()})
        u.urlopen(r,context=ssl.create_default_context(cafile=d+'ca.crt')); print('INFO list pods ok')
    except urllib.error.HTTPError as e:
        print('ERROR',e.read().decode()); sys.exit(1)
    time.sleep(10)
"""]))])

# ---- 網路 ----
scenario("svc-selector", "Service selector 寫錯，沒有後端", ["selector"], [
    deploy(ctr(), name="backend"), service("backend", "back-end"), deploy(client("http://backend"))])
scenario("svc-port", "Service targetPort 寫錯", ["8080|targetPort"], [
    deploy(ctr(), name="backend"), service("backend", "backend", 80, 8080), deploy(client("http://backend"))])
scenario("dns-name", "呼叫的 Service 名稱寫錯", ["backend-svc"], [
    deploy(ctr(), name="backend"), service("backend", "backend"), deploy(client("http://backend-svc"))])
scenario("net-policy", "NetworkPolicy 阻擋連線", ["NetworkPolicy|網路政策"], [
    deploy(ctr(), name="backend"), service("backend", "backend"),
    obj("networking.k8s.io/v1", "NetworkPolicy", "backend-allow", spec={"podSelector": {"matchLabels": {"app": "backend"}}, "policyTypes": ["Ingress"],
        "ingress": [{"from": [{"podSelector": {"matchLabels": {"role": "frontend"}}}]}]}),
    deploy(client("http://backend"))])
scenario("backend-zero", "依賴的服務被縮到 0", ["backend", "副本|replica|scale"], [
    deploy(ctr(), name="backend", replicas=0), service("backend", "backend"), deploy(client("http://backend"))])
scenario("cascade", "連鎖故障：app → backend → 缺少 ConfigMap", ["backend-config"], [
    deploy(ctr(envFrom=[{"configMapRef": {"name": "backend-config"}}]), name="backend"), service("backend", "backend"), deploy(client("http://backend"))], None)
scenario("db-password", "資料庫密碼錯誤", ["密碼|password|認證"], [
    deploy(ctr(BUSYBOX, "sleep 3; echo \"ERROR 1045 (28000): Access denied for user 'app'@'10.245.1.20' (using password: YES)\"; exit 1"))], None)

# ---- Job 與發版 ----
scenario("job-fail", "Job 執行失敗", ["/backup"], [job("[ -d /backup ] || { echo 'ERROR backup target /backup not found'; exit 1; }", backoffLimit=1)], None)
scenario("job-deadline", "Job 超過執行時間上限", ["activeDeadlineSeconds|deadline|時限|時間上限"], [job("echo INFO migrating; sleep 60; echo INFO done", activeDeadlineSeconds=20, backoffLimit=0)], "job/app")
scenario("bad-rollout", "新版本有問題，舊版仍在服務", ["rollout undo|回滾|回復|退回|上一版|前一版|舊版"], [deploy(ctr(), replicas=2)],
         then=[deploy(ctr(sh="echo 'FATAL: unknown config key cache_v2'; exit 1"), replicas=2)])
scenario("hpa", "HPA 因缺少 CPU request 無法運作", ["request"], [
    deploy(ctr()), obj("autoscaling/v2", "HorizontalPodAutoscaler", "app", spec={"scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": "app"},
        "minReplicas": 1, "maxReplicas": 3, "metrics": [{"type": "Resource", "resource": {"name": "cpu", "target": {"type": "Utilization", "averageUtilization": 70}}}]})], "hpa/app")
scenario("finalizer", "Pod 因 finalizer 無法刪除", ["finalizer"], [
    {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "app", "finalizers": ["example.com/cleanup"]}, "spec": {"containers": [ctr()], "terminationGracePeriodSeconds": 1}}],
    "gone/pod/app", delete="pod/app")
