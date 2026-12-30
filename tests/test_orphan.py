"""服務被移除、告警規則卻還留著：由程式判斷並給解法；服務只是壞掉、縮到 0 或在升級時，絕不能建議刪規則。

測試資料取自真實案例（已匿名）：用 helm 移除一個 release 並刪掉 PVC 後，namespace monitoring-system 的 VMRule thanos-rules
（20 條規則，帶 Helm 標籤、沒有 ownerReferences）和三個 VMServiceScrape 還留著，四個告警一直響。
資料的樣子（vmalert 的規則 API、指標的 label、audit log 攤平後的欄位）取自真的 VictoriaMetrics operator 與 VLAgent。
LLM 的回覆是假的。
"""
import copy
import json
import os
import re
import sys
import time
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "agent"))
os.environ["CLUSTER_NAME"] = "lab"
os.environ["QUERIES_FILE"] = os.path.join(ROOT, "config", "queries.toml")

import analyze  # noqa: E402
import clients  # noqa: E402
import cluster  # noqa: E402
import collect  # noqa: E402
import collector  # noqa: E402
import k8s  # noqa: E402
import main  # noqa: E402
import notify  # noqa: E402
import orphan  # noqa: E402
from incidents import Incidents  # noqa: E402

NS = "monitoring-system"
HELM = {"app.kubernetes.io/name": "thanos", "app.kubernetes.io/instance": "thanos", "app.kubernetes.io/managed-by": "Helm"}
FIRING = ["ThanosCompactIsDown", "ThanosQueryIsDown", "ThanosStoreIsDown", "ThanosCompactHasNotRun"]
EXPR = {"ThanosCompactIsDown": 'absent(up{job=~".*thanos.*compact.*"} == 1)',
        "ThanosQueryIsDown": 'absent(up{job=~".*thanos.*query.*"} == 1)',
        "ThanosStoreIsDown": 'absent(up{job=~".*thanos.*store.*"} == 1)',
        "ThanosCompactHasNotRun": '(time() - max(max_over_time(thanos_objstore_bucket_last_successful_upload_time{job=~".*thanos.*compact.*"}[24h]))) / 60 / 60 > 24'}
PARTS = {"compact": ("statefulset", "thanos-compactor", "thanos-compactor-0"),
         "query": ("deployment", "thanos-query", "thanos-query-644f97546b-8n4w4"),
         "store": ("statefulset", "thanos-storegateway", "thanos-storegateway-0")}
REINSTALL = {"title": "Thanos 的 compactor、query、storegateway 都不見了", "needs_action": True, "confidence": "高",
             "summary": "namespace monitoring-system 的 Thanos 元件都不在了，四個告警一直響。",
             "root_cause": "kubernetes-admin 用 helm 把 release thanos 刪掉了。",
             "solution": [{"step": "把 Thanos 裝回去", "command": "helm install thanos <chart> -n monitoring-system"}],
             "verify": "kubectl -n monitoring-system get pod", "evidence": [], "related": []}


def rule(name, expr, state="inactive", group="thanos", kind="alerting", severity="critical", file="/etc/vmalert/rules-out/rules-src-0/rules.yaml"):
    """vmalert /api/v1/rules 的一條規則。新版 Operator 把所有 VMRule 合併成同一個 rules.yaml。"""
    r = {"name": name, "query": expr, "type": kind, "state": state if kind == "alerting" else "", "duration": 300, "lastError": "", "alerts": []}
    if state in ("firing", "pending"):
        r["alerts"] = [{"state": state, "labels": {"alertname": name, "alertgroup": group, "severity": severity}}]
    return {"name": group, "file": file}, r


def vmrule(ns, name, rules, labels=None, owner=None):
    groups = {}
    for g, r in rules:
        key = "alert" if r["type"] == "alerting" else "record"
        groups.setdefault(g["name"], []).append({key: r["name"], "expr": r["query"]})
    md = {"namespace": ns, "name": name, "labels": labels or {}}
    if owner:
        md["ownerReferences"] = [owner]
    return {"metadata": md, "spec": {"groups": [{"name": n, "rules": x} for n, x in groups.items()]}}


def audit(at, user, agent, resource, name, ns=NS, verb="delete"):
    """VLAgent 把 kube-apiserver 的 audit log 攤平成欄位後的樣子。"""
    return {"_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)), "_msg": "missing _msg field", "apiVersion": "audit.k8s.io/v1",
            "kind": "Event", "stage": "ResponseComplete", "verb": verb, "user.username": user, "userAgent": agent,
            "objectRef.resource": resource, "objectRef.namespace": ns, "objectRef.name": name, "responseStatus.code": "200",
            "requestReceivedTimestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime(at)),
            "kubernetes.container_name": "kube-apiserver", "kubernetes.pod_namespace": "kube-system"}


class World:
    """假的監控資料：vmalert 的規則、指標、collector 收集的 K8s 狀態與刪除紀錄、audit log、LLM。"""

    def __init__(self):
        self.now = time.time()
        self.rules, self.series, self.objects, self.logs = [], {}, {}, []
        self.answers, self.prompts, self.mails, self.vmrule_data = [], [], [], True
        for ns in ("default", "kube-system", "monitoring", NS):
            self.put("namespace", "", ns, {"metadata": {"name": ns}})

    # --- 建立資料 ---
    def put(self, kind, ns, name, obj=None, deleted_ago=None, exists=True):
        obj = obj if obj is not None else {"metadata": {"namespace": ns, "name": name}, "spec": {}, "status": {}}
        obj.setdefault("metadata", {}).update({"name": name, **({"namespace": ns} if ns else {})})
        gone = deleted_ago is not None or not exists
        self.objects[(kind, ns, name)] = {"exists": not gone, "deleted_at": self.now - deleted_ago if deleted_ago is not None else None, "obj": obj}

    def seen(self, selector, labels, ago, now=0):
        entry = self.series.setdefault(selector, {"now": 0, "last": []})
        entry["now"] += now
        entry["last"].append(({"cluster": "lab", **labels}, self.now - ago))

    # --- 假的 clients ---
    def query_metrics(self, q):
        m = re.fullmatch(r"count\((.*)\)", q, re.S)
        if m:
            n = self.series.get(m.group(1), {}).get("now", 0)
            return [({}, float(n))] if n else []
        m = re.fullmatch(r"tlast_over_time\((.*)\[30d\]\)", q, re.S)
        return list(self.series.get(m.group(1), {}).get("last", [])) if m else []

    def k8s_history(self, kind, namespace=None, name=None):
        if kind in k8s.OPTIONAL and not self.vmrule_data:
            raise clients.QueryError(f"叢集 lab 最近一次收集 {kind} 失敗")
        return {(ns, n): copy.deepcopy(e) for (k, ns, n), e in self.objects.items()
                if k == kind and (namespace is None or ns == namespace or k == "namespace") and (name is None or n == name)}

    def k8s_state(self, kind, namespace=None, name=None):
        return [e["obj"] for e in self.k8s_history(kind, namespace, name).values() if e["exists"]]

    def query_logs(self, q, minutes=15, limit=50):
        return list(self.logs) if "audit.k8s.io" in q else []

    def chat(self, messages, tools=None, tool_choice=None, timeout=None, effort=None):
        self.prompts.append(copy.deepcopy(messages))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return {"content": json.dumps(answer, ensure_ascii=False), "finish_reason": "stop"}

    def patches(self):
        return [mock.patch.object(clients, "alert_rules", side_effect=lambda: copy.deepcopy(self.rules)),
                mock.patch.object(clients, "query_metrics", side_effect=self.query_metrics),
                mock.patch.object(clients, "k8s_history", side_effect=self.k8s_history),
                mock.patch.object(clients, "k8s_state", side_effect=self.k8s_state),
                mock.patch.object(clients, "query_logs", side_effect=self.query_logs),
                mock.patch.object(clients, "chat", side_effect=self.chat),
                mock.patch.object(clients, "k8s_get", side_effect=clients.QueryError("no API in tests")),
                mock.patch.object(notify, "send", side_effect=lambda subject, text, page: self.mails.append((subject, text, page))),
                mock.patch.object(main, "known", Incidents(14400)),
                mock.patch.object(main, "knowledge", return_value=""),
                mock.patch.dict(cluster._cache, {"at": float("inf"), "names": {"lab"}})]

    # --- 執行 ---
    def alerts(self, names=None):
        out = []
        for _, r in self.rules:
            if r["state"] == "firing" and (names is None or r["name"] in names):
                out.append({"status": "firing", "labels": dict(r["alerts"][0]["labels"]), "annotations": {"summary": r["name"]},
                            "startsAt": "2026-12-30T01:10:00Z"})
        return out

    def inspect(self, names=None):
        with cluster.use("lab"):
            return orphan.inspect(self.alerts(names), collect.load_queries(), self.now)

    def deliver(self, names=None):
        """和正式流程一樣：Batcher 把沒有 namespace 的告警依名稱分批，worker 一批一批處理。回傳各批有沒有寄信。"""
        batcher, sent = main.Batcher(0), []
        for a in self.alerts(names):
            batcher.add(a)
        while True:
            batch = batcher.due()
            if not batch:
                return sent
            before = len(self.mails)
            main.handle(batch)
            sent.append(len(self.mails) > before)

    def first_prompt(self):
        return self.prompts[0][1]["content"]


def thanos(removed_ago=3600, pvc_ago=3000):
    """真實案例：helm uninstall 之後又刪了 PVC，VMRule 與 VMServiceScrape 還留著。removed_ago=None 代表服務還在。"""
    w = World()
    names = [f"Thanos{part}{what}" for part in ("Compact", "Query", "Store", "Sidecar")
             for what in ("HighLatency", "ErrorRate", "Halted", "QueueFull")][:14]
    w.rules = [rule(n, EXPR[n], "firing", severity="warning" if n.endswith("NotRun") else "critical") for n in FIRING]
    w.rules += [rule(n, f'rate(thanos_{n.lower()}_total{{job=~".*thanos.*"}}[5m]) > 0') for n in names]
    w.rules += [rule(f"thanos:{x}:rate5m", f'sum(rate(thanos_{x}_total{{job=~".*thanos.*"}}[5m]))', kind="recording") for x in ("query", "store")]
    w.put("vmrule", NS, "thanos-rules", vmrule(NS, "thanos-rules", w.rules, HELM))
    gone = removed_ago is not None
    for part, (kind, name, pod) in PARTS.items():
        labels = {**HELM, "app.kubernetes.io/component": name.split("-")[1]}
        spec = {"replicas": 1, "template": {"metadata": {"labels": labels}, "spec": {"containers": [{"name": part}]}}}
        if kind == "statefulset":
            spec["volumeClaimTemplates"] = [{"metadata": {"name": "data"}}]
            w.put("persistentvolumeclaim", NS, f"data-{name}-0", deleted_ago=pvc_ago if gone else None)
        made = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(w.now - 30 * 86400))
        w.put(kind, NS, name, {"metadata": {"labels": labels, "creationTimestamp": made, "annotations": {"meta.helm.sh/release-name": "thanos"}},
                               "spec": spec, "status": {"readyReplicas": 1}}, deleted_ago=removed_ago)
        owner = {"kind": "StatefulSet", "name": name} if kind == "statefulset" else {"kind": "ReplicaSet", "name": pod.rsplit("-", 1)[0]}
        w.put("pod", NS, pod, {"metadata": {"labels": labels, "ownerReferences": [owner]}, "spec": {"containers": [{"name": part}]},
                               "status": {"phase": "Running", "containerStatuses": [{"name": part, "ready": True}]}}, deleted_ago=removed_ago)
        if kind == "deployment":
            w.put("replicaset", NS, owner["name"], {"metadata": {"ownerReferences": [{"kind": "Deployment", "name": name}]}}, deleted_ago=removed_ago)
        w.put("service", NS, name, {"metadata": {"labels": labels}, "spec": {"selector": labels}}, deleted_ago=removed_ago)
        w.put("vmservicescrape", NS, name, {"metadata": {"labels": labels}, "spec": {"selector": {"matchLabels": labels}}})
        series = {"namespace": NS, "pod": pod, "service": name, "job": name, "container": part}
        w.seen(f'up{{job=~".*thanos.*{part}.*"}}', series, (removed_ago or 0) + 20, now=0 if gone else 1)
        if part == "compact":
            w.seen('thanos_objstore_bucket_last_successful_upload_time{job=~".*thanos.*compact.*"}', series, (removed_ago or 0) + 20, now=0 if gone else 1)
        if gone:
            w.logs.append(audit(w.now - removed_ago - 5, "kubernetes-admin", "helm/v3.19.0", PLURAL[kind], name))
            w.logs.append(audit(w.now - removed_ago - 5, "kubernetes-admin", "helm/v3.19.0", "services", name))
            if kind == "statefulset":
                w.logs.append(audit(w.now - pvc_ago - 5, "kubernetes-admin", "kubectl/v1.37.0 (linux/amd64) kubernetes/abc", "persistentvolumeclaims", f"data-{name}-0"))
    # 其他服務的東西，絕不能被牽連
    w.put("vmservicescrape", "monitoring", "vmsingle-vmsingle", {"metadata": {"ownerReferences": [{"kind": "VMSingle", "name": "vmsingle"}]},
                                                                 "spec": {"selector": {"matchLabels": {"app": "vmsingle"}}}})
    w.put("service", NS, "grafana", {"metadata": {"labels": {"app": "grafana"}}})
    w.put("vmservicescrape", NS, "grafana", {"metadata": {}, "spec": {"selector": {"matchLabels": {"app": "grafana"}}}})
    if gone:
        w.logs.append(audit(w.now - removed_ago - 4, "kubernetes-admin", "helm/v3.19.0", "secrets", "sh.helm.release.v1.thanos.v1"))
        w.logs.append(audit(w.now - removed_ago - 3, "system:serviceaccount:kube-system:generic-garbage-collector", "kube-controller-manager/v1.37.0", "pods", "thanos-query-644f97546b-8n4w4"))
    w.answers = [copy.deepcopy(REINSTALL)]
    return w


PLURAL = orphan.PLURAL


class Case(unittest.TestCase):
    def run_world(self, w, names=None):
        for p in w.patches():
            p.start()
            self.addCleanup(p.stop)
        return w

    def mail(self, w):
        self.assertEqual(len(w.mails), 1, [s for s, _, _ in w.mails])
        return w.mails[0][1]

    def assertNoRuleRemoval(self, text):
        self.assertIsNone(orphan.RULE_REMOVAL.search(text), text)
        self.assertNotRegex(text, r"delete\s+(vmrule|vmservicescrape|vmpodscrape|prometheusrule|servicemonitor)")
        self.assertNotIn("殘留的告警規則", text)


class RemovedOnPurpose(Case):
    """真實案例：人為移除、沒有裝回。主要解法是刪掉殘留規則，裝回去只是備選。"""

    def setUp(self):
        self.w = self.run_world(thanos())

    def test_facts_given_to_the_ai(self):
        self.w.deliver()
        body = self.w.first_prompt()
        self.assertIn("namespace monitoring-system / VMRule thanos-rules", body)      # 規則來源：不是 monitoring/system-thanos-rules
        self.assertNotIn("VMRule system-thanos-rules", body)
        self.assertIn('absent(up{job=~".*thanos.*compact.*"} == 1)', body)               # 運算式
        self.assertIn("StatefulSet thanos-compactor：已經不存在", body)                   # 對象現在不存在
        self.assertIn("Deployment thanos-query：已經不存在", body)
        self.assertIn("PVC data-thanos-compactor-0：已經刪除", body)
        self.assertRegex(body, r"刪除紀錄：\S+ \S+ kubernetes-admin 用 helm 刪除 Helm release thanos（helm uninstall）")   # 誰、何時、工具
        self.assertRegex(body, r"kubernetes-admin 用 kubectl 刪除 persistentvolumeclaims/data-thanos-storegateway-0")
        self.assertNotIn("generic-garbage-collector", body)                              # 系統自己做的連帶刪除不算
        self.assertIn("這個 VMRule 共有 20 條規則，現在全部都沒有指標可看", body)
        self.assertIn("帶有 Helm 的標籤（release thanos）", body)
        self.assertIn("已被人為移除、沒有裝回", body)
        self.assertNotRegex(body, r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")                    # 時間都由程式換成本地時間

    def test_prompt_forbids_guessing_and_rule_removal(self):
        self.w.deliver(["ThanosCompactIsDown"])
        system = self.w.prompts[0][0]["content"]
        self.assertIn("不可以自己猜資源名稱", system)
        self.assertIn("不要自己寫刪除、停用告警規則或抓取設定的指令", system)
        self.assertIn("你的 solution 只寫備選", self.w.first_prompt())

    def test_mail_deletes_the_leftovers_first_and_reinstall_is_only_an_alternative(self):
        self.w.deliver(["ThanosCompactIsDown"])
        text = self.mail(self.w)
        main_at, backup, delete, other, reinstall = (text.index(x) for x in (
            "主要做法｜服務已經確定移除", "kubectl -n monitoring-system get vmrule thanos-rules -o yaml > vmrule-monitoring-system-thanos-rules-backup.yaml",
            "kubectl -n monitoring-system delete vmrule thanos-rules", "備選｜其實還要用這個服務", "helm install thanos"))
        self.assertTrue(main_at < backup < delete < other < reinstall, text)
        self.assertIn("kubectl -n monitoring-system get vmservicescrape thanos-compactor thanos-query thanos-storegateway -o yaml > vmservicescrape-monitoring-system-backup.yaml", text)
        self.assertIn("kubectl -n monitoring-system delete vmservicescrape thanos-compactor thanos-query thanos-storegateway", text)
        self.assertNotIn("grafana", text)                    # 還在用的抓取設定不動
        self.assertNotIn("vmsingle", text)
        self.assertIn("要從來源一併移除，不然下次同步或安裝時會再出現", text)     # Helm 管理的提醒
        self.assertIn("【殘留的告警規則】", text)
        self.assertIn("kubernetes-admin 用 helm 刪除", text)
        self.assertIn("kubectl -n monitoring-system get vmrule thanos-rules   # 回 NotFound", text)
        for name in FIRING:                                  # 四個告警都寫在這一封
            self.assertIn(name, text)
        self.assertIn("信中的時間都是台灣時間", text)

    def test_backup_is_not_labelled_as_a_change_but_delete_is(self):
        self.w.deliver(["ThanosCompactIsDown"])
        lines = self.mail(self.w).splitlines()
        self.assertNotIn("會變更環境", lines[lines.index("kubectl -n monitoring-system get vmrule thanos-rules -o yaml > vmrule-monitoring-system-thanos-rules-backup.yaml") - 1])
        self.assertIn("會變更環境", lines[lines.index("kubectl -n monitoring-system delete vmrule thanos-rules") - 1])

    def test_four_alerts_from_one_removal_make_one_mail(self):
        self.assertEqual(self.w.deliver(), [True, False, False, False])
        self.assertEqual(len(self.w.prompts), 1)             # 其他三個連 LLM 都不用問

    def test_ai_written_rule_removal_is_replaced_by_the_checked_commands(self):
        bad = copy.deepcopy(REINSTALL)
        bad["solution"] = [{"step": "刪掉規則", "command": "kubectl -n monitoring delete vmrule system-thanos-rules"}]
        self.w.answers = [bad, bad]
        self.w.deliver(["ThanosCompactIsDown"])
        text = self.mail(self.w)
        self.assertNotIn("monitoring delete vmrule", text)
        self.assertIn("kubectl -n monitoring-system delete vmrule thanos-rules", text)
        self.assertIn("不可以建議刪除告警規則或抓取設定", self.w.prompts[1][-1]["content"])   # 先退回給 LLM 改一次

    def test_program_advice_survives_an_llm_failure(self):
        self.w.answers = [clients.QueryError("HTTP 503: LLM down")]
        self.w.deliver(["ThanosCompactIsDown"])
        text = self.mail(self.w)
        self.assertIn("AI 分析失敗", text)
        self.assertIn("namespace monitoring-system / VMRule thanos-rules", text)
        self.assertIn("kubectl -n monitoring-system delete vmrule thanos-rules", text)
        self.assertIn("確定不再使用這個服務才執行", text)

    def test_nothing_is_ever_deleted_by_the_agent(self):
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("the agent must not call any API here")) as opened:
            self.w.deliver()
        opened.assert_not_called()
        self.assertEqual(self.w.objects[("vmrule", NS, "thanos-rules")]["exists"], True)

    def test_remote_cluster_commands_name_the_cluster_of_the_rule(self):
        """服務在別的叢集、VMRule 在中央叢集：刪規則的指令要註明在中央叢集執行。"""
        for e in self.w.series.values():
            e["last"] = [({**lb, "cluster": "edge"}, at) for lb, at in e["last"]]
        with cluster.use("edge"):
            got = orphan.inspect(self.w.alerts(["ThanosCompactIsDown"]), collect.load_queries(), self.w.now)
            steps = "\n".join(s["step"] for s in got["steps"])
        self.assertIn("刪除 namespace monitoring-system 的 VMRule thanos-rules", steps)
        self.assertIn("（在叢集 lab 執行）", steps)


class NotALeftover(Case):
    """最重要的安全條件：服務還在、縮到 0、節點失聯、抓不到指標、部署或升級中，都不可以建議刪規則。"""

    def check(self, w, expect, names=("ThanosCompactIsDown",)):
        self.run_world(w)
        bad = copy.deepcopy(REINSTALL)     # 就算 LLM 堅持要刪規則，信裡也不能出現
        bad["solution"] = [{"step": "規則沒用了，刪掉", "command": "kubectl -n monitoring-system delete vmrule thanos-rules"},
                           {"step": "順便刪抓取設定", "command": "kubectl delete vmservicescrape thanos-compactor -n monitoring-system"},
                           {"step": "看一下 Pod", "command": "kubectl -n monitoring-system rollout restart statefulset/thanos-compactor"}]
        w.answers = [bad, bad]
        w.deliver(list(names))
        text = self.mail(w)
        self.assertNoRuleRemoval(text)
        self.assertIn("rollout restart", text)                       # 其他步驟照常保留
        body = w.first_prompt()
        self.assertIn("不可以建議刪除、停用或修改告警規則和抓取設定", body)
        self.assertIn(expect, body)
        self.assertEqual(w.inspect(list(names))["mode"], None)
        return body

    def broken(self, **status):
        """服務的物件都還在，只是指標沒了。"""
        w = thanos(removed_ago=None)
        for e in w.series.values():
            e["now"] = 0
        w.objects[("statefulset", NS, "thanos-compactor")]["obj"]["status"] = {"readyReplicas": 0}
        pod = w.objects[("pod", NS, "thanos-compactor-0")]["obj"]
        pod["status"] = {"phase": "Running", "containerStatuses": [{"name": "compact", "ready": False}], **status}
        return w

    def test_service_is_failing_but_still_there(self):
        self.check(self.broken(), "StatefulSet thanos-compactor 還在，replicas=1，Ready 0 個")

    def test_scaled_to_zero(self):
        w = self.broken()
        w.objects[("statefulset", NS, "thanos-compactor")]["obj"]["spec"]["replicas"] = 0
        del w.objects[("pod", NS, "thanos-compactor-0")]
        self.check(w, "replicas=0（被縮到 0，不是移除）")

    def test_node_lost_or_scrape_broken(self):
        self.check(self.broken(phase="Unknown", reason="NodeLost"), "StatefulSet thanos-compactor 還在")

    def test_metrics_still_exist(self):
        """up 還在（值是 0）：不是服務被移除，連這段檢查都不會出現，但 LLM 寫的刪除指令一樣會被拿掉。"""
        w = self.run_world(thanos(removed_ago=None))
        bad = copy.deepcopy(REINSTALL)
        bad["solution"] = [{"step": "刪掉規則", "command": "kubectl -n monitoring-system delete vmrule thanos-rules"}]
        w.answers = [bad, bad]
        w.deliver(["ThanosCompactIsDown"])
        self.assertNoRuleRemoval(self.mail(w))
        self.assertNotIn(orphan.SECTION, w.first_prompt())

    def test_just_removed_may_be_a_redeploy(self):
        self.check(thanos(removed_ago=120, pvc_ago=100), "才不見，可能正在重新部署或升級")

    def test_recreated_during_upgrade(self):
        w = thanos(removed_ago=1200)
        made = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(w.now - 90))
        w.put("statefulset", NS, "thanos-compactor", {"metadata": {"creationTimestamp": made}, "spec": {"replicas": 1}, "status": {}})
        self.check(w, "前才建立（剛部署或升級）")

    def test_pod_exists_without_its_workload(self):
        w = thanos()
        w.put("pod", NS, "thanos-compactor-0", {"metadata": {}, "spec": {"containers": []}, "status": {"phase": "Pending"}})
        self.check(w, "還有 1 個名稱以 thanos-compactor 開頭的 Pod")

    def test_k8s_state_unavailable(self):
        w = thanos()
        self.run_world(w)
        with mock.patch.object(clients, "k8s_history", side_effect=clients.QueryError("叢集 lab 沒有最新的 K8s 狀態")):
            got = w.inspect(["ThanosCompactIsDown"])
        self.assertIsNone(got["mode"])
        self.assertIn("查不到 K8s 狀態，無法確認服務還在不在", got["sections"][0][1])

    def test_custom_resource_owner_cannot_be_judged(self):
        """Pod 由 operator 的自訂資源管理（例如資料庫叢集被休眠）：系統看不到那個資源，不能當成已移除。"""
        w = thanos()
        w.objects[("pod", NS, "thanos-compactor-0")]["obj"]["metadata"]["ownerReferences"] = [{"kind": "Cluster", "name": "pg", "apiVersion": "postgresql.cnpg.io/v1"}]
        self.check(w, "系統看不到這種資源的狀態")

    def test_no_record_of_the_service_at_all(self):
        """K8s 紀錄裡完全沒有這個服務：可能超過保留期限，也可能指標的 pod 標籤是 kube-state-metrics 這類轉報者的，不能當成已移除。"""
        w = thanos()
        for key in [k for k in w.objects if k[0] in ("statefulset", "deployment", "pod", "replicaset", "service", "persistentvolumeclaim") and "thanos" in k[2]]:
            del w.objects[key]
        self.check(w, "找不到 thanos-compactor 的任何紀錄")

    def test_metric_never_seen_or_without_namespace(self):
        w = thanos()
        w.series['up{job=~".*thanos.*compact.*"}']["last"] = []
        self.run_world(w)
        self.assertIn("從來沒有出現過", w.inspect(["ThanosCompactIsDown"])["sections"][0][1])
        w.series['up{job=~".*thanos.*compact.*"}']["last"] = [({"job": "external", "instance": "10.0.0.9:9100"}, w.now - 4000)]
        got = w.inspect(["ThanosCompactIsDown"])
        self.assertIsNone(got["mode"])
        self.assertIn("沒有 namespace 標籤", got["sections"][0][1])

    def test_unknown_cluster_is_never_guessed(self):
        w = thanos()
        self.run_world(w)
        w.seen('up{job=~".*thanos.*compact.*"}', {"cluster": "other", "namespace": NS, "pod": "thanos-compactor-0"}, 5000)
        with cluster.use(""):
            got = orphan.inspect(w.alerts(["ThanosCompactIsDown"]), collect.load_queries(), w.now)
        self.assertIsNone(got["mode"])
        self.assertIn("無法確定這些指標來自哪個叢集", got["sections"][0][1])


class NotSure(Case):
    """服務不在了，但沒有人為移除的證據：兩種做法都列出來，寫明各自適用的情況。"""

    def both_ways(self, w, why):
        self.run_world(w)
        w.deliver(["ThanosCompactIsDown"])
        text = self.mail(w)
        a, delete, b, reinstall = (text.index(x) for x in ("做法 A｜確定不再使用這個服務", "kubectl -n monitoring-system delete vmrule thanos-rules",
                                                           "做法 B｜還要用這個服務，或不確定", "helm install thanos"))
        self.assertTrue(a < delete < b < reinstall, text)
        self.assertIn("系統無法確定這個服務是不是刻意移除的", text)
        self.assertNotIn("主要做法", text)
        self.assertIn(why, text)
        self.assertIn("confidence 填「中」", w.first_prompt())
        return text

    def test_no_audit_log(self):
        w = thanos()
        w.logs = []
        self.both_ways(w, "查不到是人為刪除的紀錄")

    def test_deleted_by_a_controller_only(self):
        w = thanos()
        for row in w.logs:
            row["user.username"] = "system:serviceaccount:argocd:argocd-application-controller"
        self.both_ways(w, "查不到是人為刪除的紀錄")

    def test_data_was_kept(self):
        w = thanos()
        w.put("persistentvolumeclaim", NS, "data-thanos-compactor-0")
        text = self.both_ways(w, "PVC data-thanos-compactor-0 還留著，可能之後還要用")
        self.assertNotRegex(text, r"delete\s+pvc|delete\s+persistentvolumeclaim")



class MixedRules(Case):
    """同一個 VMRule 裡還有仍在使用的規則：只移除殘留的那幾條，不可以整份刪除。"""

    def setUp(self):
        self.w = thanos()
        self.w.rules.append(rule("NodeDiskAlmostFull", 'node_filesystem_avail_bytes{fstype!="tmpfs"} < 1e9', group="node"))
        self.w.series['node_filesystem_avail_bytes{fstype!="tmpfs"}'] = {"now": 6, "last": []}
        self.w.put("vmrule", NS, "thanos-rules", vmrule(NS, "thanos-rules", self.w.rules, HELM))
        self.run_world(self.w)

    def test_only_the_orphaned_alerts_are_removed(self):
        self.w.deliver()
        text = self.mail(self.w)
        self.assertNotRegex(text, r"delete vmrule")
        self.assertIn("還有其他仍在使用的規則，不可以整份刪除", text)
        self.assertIn("例如 NodeDiskAlmostFull", text)
        cmd = next(x for x in text.splitlines() if x.startswith("kubectl -n monitoring-system patch vmrule thanos-rules --type=json -p '"))
        ops = json.loads(cmd.split("-p '", 1)[1][:-1])
        obj = copy.deepcopy(self.w.objects[("vmrule", NS, "thanos-rules")]["obj"])
        for op in ops:     # 照 JSON patch 的規則執行：test 不符就失敗
            *path, last = op["path"].strip("/").split("/")
            node = obj
            for p in path:
                node = node[int(p)] if isinstance(node, list) else node[p]
            if op["op"] == "test":
                self.assertEqual(node[int(last)] if isinstance(node, list) else node[last], op["value"], op)
            else:
                del node[int(last)]
        left = [r.get("alert") or r.get("record") for g in obj["spec"]["groups"] for r in g["rules"]]
        self.assertEqual(len(left), 21 - 4)
        self.assertFalse(set(FIRING) & set(left))
        self.assertIn("NodeDiskAlmostFull", left)
        self.assertTrue(all(g["rules"] for g in obj["spec"]["groups"]))      # 不留空的群組

    def test_whole_group_is_removed_when_every_rule_in_it_goes(self):
        obj = {"spec": {"groups": [{"name": "a", "rules": [{"alert": "X"}, {"alert": "Y"}]}, {"name": "b", "rules": [{"alert": "Z"}, {"record": "r"}]}]}}
        self.assertEqual(json.loads(orphan._patch(obj, {"X", "Y", "Z"})), [
            {"op": "test", "path": "/spec/groups/1/rules/0/alert", "value": "Z"}, {"op": "remove", "path": "/spec/groups/1/rules/0"},
            {"op": "test", "path": "/spec/groups/0/name", "value": "a"}, {"op": "remove", "path": "/spec/groups/0"}])

    def test_another_firing_alert_in_the_same_rule_keeps_it(self):
        """同一個 VMRule 裡另一個正在告警、但服務還在的規則：不能整份刪除。"""
        self.w.rules.append(rule("GrafanaDown", 'absent(up{job="grafana"} == 1)', "firing", group="grafana"))
        self.w.seen('up{job="grafana"}', {"namespace": "dashboards", "pod": "grafana-0", "service": "grafana"}, 600)
        self.w.put("namespace", "", "dashboards", {"metadata": {}})
        self.w.put("statefulset", "dashboards", "grafana", {"metadata": {}, "spec": {"replicas": 1}, "status": {"readyReplicas": 0}})
        self.w.put("vmrule", NS, "thanos-rules", vmrule(NS, "thanos-rules", self.w.rules, HELM))
        got = self.w.inspect(["ThanosCompactIsDown"])
        self.assertEqual(got["mode"], orphan.REMOVED)
        self.assertNotIn("GrafanaDown", got["alerts"])
        text = "\n".join(str(s.get("command")) for s in got["steps"])
        self.assertNotIn("delete vmrule", text)
        self.assertNotIn("GrafanaDown", text)

    def test_a_live_service_in_the_same_namespace_blocks_all_advice(self):
        """同一份規則、同一個 namespace 還有服務在告警而且沒被移除：這套服務可能沒有完全移除，什麼都不建議刪。"""
        self.w.rules.append(rule("GrafanaDown", 'absent(up{job="grafana"} == 1)', "firing", group="grafana"))
        self.w.seen('up{job="grafana"}', {"namespace": NS, "pod": "grafana-0", "service": "grafana"}, 600)
        self.w.put("statefulset", NS, "grafana", {"metadata": {}, "spec": {"replicas": 1}, "status": {"readyReplicas": 0}})
        self.w.put("vmrule", NS, "thanos-rules", vmrule(NS, "thanos-rules", self.w.rules, HELM))
        got = self.w.inspect(["ThanosCompactIsDown"])
        self.assertIsNone(got["mode"])
        self.assertEqual(got["steps"], [])
        self.assertIn("這套服務可能沒有完全移除", got["sections"][0][1])


class PlatformRules(Case):
    """平台自己的規則（monitoring 的 generic-alerts 等）不可以建議刪除，就算它看的東西真的被移除了。"""

    def test_generic_alerts_are_never_removed(self):
        w = thanos()
        w.rules = [rule(n, EXPR[n], "firing", group="generic.target") for n in FIRING[:1]]
        del w.objects[("vmrule", NS, "thanos-rules")]
        w.put("vmrule", "monitoring", "generic-alerts", vmrule("monitoring", "generic-alerts", w.rules))
        self.run_world(w)
        got = w.inspect()
        self.assertIsNone(got["mode"])
        self.assertEqual(got["steps"], [])
        self.assertIn("這是監控平台自己的規則，不可以刪除或修改", got["sections"][0][1])
        w.deliver()
        self.assertNoRuleRemoval(self.mail(w))

    def test_platform_rule_names_match_the_repository(self):
        import yaml
        names = set()
        for folder in ("alerting", "platform"):
            for f in sorted(os.listdir(os.path.join(ROOT, folder))):
                if f.startswith("vmrule"):
                    with open(os.path.join(ROOT, folder, f), encoding="utf-8") as fh:
                        names |= {d["metadata"]["name"] for d in yaml.safe_load_all(fh) if d and d.get("kind") == "VMRule"}
        self.assertEqual(names, orphan.PLATFORM_RULES)


try:
    import yaml  # noqa: F401
except ImportError:   # CI 在這個步驟之後才安裝 PyYAML；規則測試（tests/rules）一定有它
    PlatformRules.test_platform_rule_names_match_the_repository = unittest.skip("needs PyYAML")(PlatformRules.test_platform_rule_names_match_the_repository)


class UnknownSource(Case):
    """查不到規則來自哪個資源：明講，不讓 AI 猜名稱，信裡也不會出現猜的刪除指令。"""

    def no_names(self, w, why):
        self.run_world(w)
        guess = copy.deepcopy(REINSTALL)
        guess["solution"] = [{"step": "刪掉規則", "command": "kubectl -n monitoring delete vmrule thanos"}]
        w.answers = [guess, guess]
        w.deliver(["ThanosCompactIsDown"])
        text = self.mail(w)
        self.assertNotRegex(text, r"(delete|patch) vmrule")
        self.assertNotRegex(text, r"-n \S+ get vmrule")
        self.assertIn("系統對不出 ThanosCompactIsDown", text)
        self.assertIn("kubectl get vmrule -A -o yaml | grep", text)
        self.assertIn(why, text)
        self.assertIn("來源：查不到是哪個資源", w.first_prompt())
        return text

    def test_collector_has_no_permission_for_vmrules(self):
        w = thanos()
        w.vmrule_data = False
        text = self.no_names(w, "collector 沒有 VMRule 的資料")
        self.assertIn("collector/alert-rules-rbac.yaml", text)
        self.assertNotIn("delete vmservicescrape", text)

    def test_two_vmrules_define_the_same_rule(self):
        w = thanos()
        w.put("vmrule", "monitoring", "thanos-copy", copy.deepcopy(w.objects[("vmrule", NS, "thanos-rules")]["obj"]))
        self.no_names(w, "無法確定是哪一個")

    def test_rule_is_not_in_any_vmrule(self):
        w = thanos()
        del w.objects[("vmrule", NS, "thanos-rules")]
        self.no_names(w, "沒有任何 VMRule 的群組 thanos 定義這條規則")

    def test_rule_not_loaded_by_this_vmalert(self):
        w = self.run_world(thanos())
        with cluster.use("lab"):
            self.assertEqual(collect.rule_section({"alertname": "LogErrorBurst"}), "")
            self.assertIn("來源：查不到", orphan.origin_text({"alertname": "LogErrorBurst"}))

    def test_same_alert_name_in_two_rules(self):
        w = thanos()
        w.rules.append(rule("ThanosCompactIsDown", "absent(up{job='other'})", group="other"))
        self.run_world(w)
        with cluster.use("lab"):
            found, _ = orphan.find_rule(w.alerts(["ThanosCompactIsDown"])[0]["labels"], w.rules)   # 正在發出這組 label 的那一條
            self.assertEqual(found[0]["name"], "thanos")
            w.rules[-1][1].update(state="firing", alerts=[{"labels": {"alertname": "ThanosCompactIsDown"}}])
            found, why = orphan.find_rule(w.alerts(["ThanosCompactIsDown"])[0]["labels"], w.rules)
        self.assertIsNone(found)
        self.assertIn("無法確定是哪一條", why)

    def test_old_operator_one_file_per_vmrule(self):
        """舊版 Operator 一個 VMRule 一個檔案：沒有 VMRule 資料時，檔名對得出唯一的 namespace 才用，對不出來就不猜。"""
        w = thanos()
        w.vmrule_data = False
        for g, _ in w.rules:
            g["file"] = "/etc/vmalert/config/vm-vmalert-rulefiles-0/monitoring-system-thanos-rules.yaml"
        w.rules.append(rule("Other", "up == 0", file="/etc/vmalert/config/vm-vmalert-rulefiles-0/default-other.yaml"))
        self.run_world(w)
        with cluster.use("lab"):   # monitoring 和 monitoring-system 都存在：monitoring/system-thanos-rules 也說得通
            self.assertIn("無法確定", orphan.origin_text({"alertname": "ThanosCompactIsDown"}))
            del w.objects[("namespace", "", "monitoring")]
            self.assertIn("namespace monitoring-system / VMRule thanos-rules", orphan.origin_text({"alertname": "ThanosCompactIsDown"}))


class ManagedBy(Case):
    def test_owner_reference_means_remove_the_source(self):
        w = thanos()
        w.objects[("vmrule", NS, "thanos-rules")]["obj"]["metadata"]["ownerReferences"] = [{"kind": "PrometheusRule", "name": "thanos-rules"}]
        self.run_world(w)
        got = w.inspect(["ThanosCompactIsDown"])
        text = "\n".join(s["step"] + str(s.get("command")) for s in got["steps"])
        self.assertIn("由 PrometheusRule thanos-rules 產生的，直接刪 VMRule 會被重新建立", text)
        self.assertNotIn("delete vmrule", text)

    def test_labels(self):
        for md, want in [({"labels": {"argocd.argoproj.io/instance": "obs"}}, "Argo CD 的標籤（Application obs）"),
                         ({"labels": {"kustomize.toolkit.fluxcd.io/name": "infra"}}, "Flux 的標籤（infra）"),
                         ({"annotations": {"meta.helm.sh/release-name": "thanos"}}, "Helm 的標籤（release thanos）"),
                         ({"labels": {"app.kubernetes.io/instance": "x"}}, "可能由 Helm 或 GitOps 管理"), ({}, "")]:
            self.assertIn(want, orphan.managed_by({"metadata": md}))

    def test_unmanaged_rule_gets_the_general_warning(self):
        w = thanos()
        for key in [k for k in w.objects if k[0] in ("vmrule", "vmservicescrape")]:
            w.objects[key]["obj"]["metadata"]["labels"] = {}
        self.run_world(w)
        self.assertIn("刪除後如果又出現，代表有來源", "\n".join(s["step"] for s in w.inspect(["ThanosCompactIsDown"])["steps"]))


class Parts(unittest.TestCase):
    def test_selectors(self):
        for expr, want in [
            ('absent(up{job=~".*thanos.*compact.*"} == 1)', ['up{job=~".*thanos.*compact.*"}']),
            ('sum by (cluster, namespace) (rate(http_requests_total{code=~"5.."}[5m])) / on (cluster) group_left() sum by (cluster) (rate(http_requests_total[5m])) > 0.1',
             ['http_requests_total{code=~"5.."}', "http_requests_total"]),
            ('max by (a) (x{y="}{"}) unless on (a) foo:bar:sum offset 5m', ['x{y="}{"}', "foo:bar:sum"]),
            ('{__name__=~"a|b"} > 1e3 and on() vector(1)', ['{__name__=~"a|b"}']),
            ("time() - kube_pod_created < 600", ["kube_pod_created"]),
            ('absent(up{job="a"', []), ("", []),
        ]:
            self.assertEqual(orphan.selectors(expr), want, expr)

    def test_every_project_rule_can_be_parsed(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("needs PyYAML")
        words = {"sum", "max", "min", "count", "avg", "by", "on", "rate", "time", "vector", "or", "and", "unless", "without", "increase", "label_set"}
        for folder in ("alerting", "platform"):
            for f in sorted(os.listdir(os.path.join(ROOT, folder))):
                if f.startswith("vmrule"):
                    with open(os.path.join(ROOT, folder, f), encoding="utf-8") as fh:
                        for d in yaml.safe_load_all(fh):
                            for g in d["spec"]["groups"]:
                                for r in g["rules"]:
                                    found = orphan.selectors(r["expr"])
                                    self.assertTrue(found, r)
                                    self.assertFalse({x.split("{")[0] for x in found} & words, r)

    def test_rule_removal_commands_are_recognised(self):
        for cmd in ["kubectl -n monitoring-system delete vmrule thanos-rules", "kubectl delete vmservicescrape x -n a", "kubectl delete -n a prometheusrules.monitoring.coreos.com x",
                    "kubectl -n a delete servicemonitor,podmonitor x", "kubectl --context c -n a delete VMRule/x",
                    """kubectl -n a patch vmrule x --type=json -p '[{"op":"remove","path":"/spec/groups/0"}]'"""]:
            self.assertTrue(orphan.RULE_REMOVAL.search(cmd), cmd)
        for cmd in ["kubectl -n a get vmrule x -o yaml", "kubectl -n a delete pod vmrule-test-0", "kubectl -n a describe vmservicescrape x",
                    """kubectl -n a patch vmrule x --type=merge -p '{"metadata":{"labels":{"a":"b"}}}'""", "kubectl -n a delete deploy x && kubectl get vmrule -A"]:
            self.assertFalse(orphan.RULE_REMOVAL.search(cmd), cmd)

    def test_audit_log_in_both_shapes(self):
        flat = audit(1798600000, "kubernetes-admin", "helm/v3.19.0", "statefulsets", "thanos-compactor")
        raw = {"_time": "2026-12-30T03:00:00Z", "_msg": json.dumps({
            "kind": "Event", "apiVersion": "audit.k8s.io/v1", "stage": "ResponseComplete", "verb": "delete", "user": {"username": "kubernetes-admin"},
            "userAgent": "helm/v3.19.0", "objectRef": {"resource": "statefulsets", "namespace": NS, "name": "thanos-compactor"},
            "responseStatus": {"code": 200}, "requestReceivedTimestamp": "2026-12-30T03:06:40.000000Z"})}
        for row in (flat, raw):
            ev = orphan._audit_event(row)
            self.assertEqual((ev["verb"], ev["user"], ev["resource"], ev["name"], ev["namespace"], ev["code"]),
                             ("delete", "kubernetes-admin", "statefulsets", "thanos-compactor", NS, "200"))
        self.assertIsNone(orphan._audit_event({"_msg": "not an audit line"}))

    def test_only_successful_deletes_by_people_count(self):
        want = {("statefulsets", "thanos-compactor")}
        rows = [audit(100, "kubernetes-admin", "kubectl/v1.37", "statefulsets", "thanos-compactor", verb="get"),
                {**audit(200, "dev", "kubectl/v1.37", "statefulsets", "thanos-compactor"), "responseStatus.code": "403"},
                audit(300, "dev", "kubectl/v1.37", "statefulsets", "thanos-compactor", ns="other"),
                audit(400, "dev", "kubectl/v1.37", "secrets", "sh.helm.release.v1.unrelated.v3"),
                audit(500, "system:node:w1", "kubelet/v1.37", "statefulsets", "thanos-compactor"),
                audit(450, "system:admin", "Helm/3.14", "secrets", "sh.helm.release.v1.thanos.v2")]
        with mock.patch.object(clients, "query_logs", return_value=rows):
            got, missing = orphan.deletions(NS, want, {"thanos"}, ["thanos-compactor"], collect.load_queries())
        self.assertEqual(missing, "")
        self.assertEqual([(r["user"], r["tool"], r["human"], r["kind"]) for r in got],
                         [("system:admin", "helm", True, "release"), ("system:node:w1", "kubelet", False, "workload")])
        with mock.patch.object(clients, "query_logs", side_effect=clients.QueryError("HTTP 500")):
            self.assertIn("查詢 audit log 失敗", orphan.deletions(NS, want, set(), [], collect.load_queries())[1])

    def test_audit_query_is_configured(self):
        conf = collect.load_queries()["audit"]
        self.assertIn("$namespace", conf["query"])
        self.assertIn('verb:~"^delete"', conf["query"])

    def test_headings_and_safe_steps_in_the_mail(self):
        text = notify._solution({"solution": [{"step": "主要做法", "heading": True}, {"step": "備份", "command": "kubectl -n a get vmrule x -o yaml > b.yaml", "safe": True},
                                              {"step": "刪除", "command": "kubectl -n a delete vmrule x"}]}, "lab")
        self.assertEqual(text.splitlines(), ["# 以下指令請在叢集 lab 執行", "", "■ 主要做法", "1. 備份", "kubectl -n a get vmrule x -o yaml > b.yaml", "",
                                             "2. 刪除", "# 會變更環境，執行前請確認", "kubectl -n a delete vmrule x"])


class History(unittest.TestCase):
    """collector 留在 VictoriaLogs 的紀錄 -> 物件還在不在、什麼時候不見的。"""

    def rows(self, *rows):
        return [{"_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)), "cluster": "lab", "kind": "deployment", "namespace": "a", "name": name,
                 "_msg": json.dumps({"metadata": {"name": name}}) if not gone else "{}", **({"deleted": "true"} if gone else {})} for at, name, gone in rows]

    def test_exists_deleted_and_lost_while_the_collector_was_down(self):
        now = time.time()
        rows = self.rows((now - 50, "alive", False), (now - 4000, "removed", False), (now - 900, "removed", True),
                         (now - 9000, "vanished", False), (now - 5000, "back", True), (now - 40, "back", False))
        with mock.patch.object(clients, "k8s_sync", return_value={"lab": (now, {"deployment": now - 60})}), \
                mock.patch.object(clients, "_state_query", return_value=rows), cluster.use("lab"):
            got = clients.k8s_history("deployment", "a")
        self.assertEqual({n: (e["exists"], bool(e["deleted_at"]), bool(e["obj"])) for (_, n), e in got.items()},
                         {"alive": (True, False, True), "removed": (False, True, True), "vanished": (False, False, True), "back": (True, False, True)})
        self.assertAlmostEqual(got[("a", "removed")]["deleted_at"], now - 900, delta=2)

    def test_stale_state_is_an_error_not_an_empty_answer(self):
        now = time.time()
        with mock.patch.object(clients, "k8s_sync", return_value={"lab": (now - 3600, {"deployment": now - 3600})}), \
                mock.patch.object(cluster, "mismatches", return_value=[]), cluster.use("lab"):
            with self.assertRaises(clients.QueryError):
                clients.k8s_history("deployment", "a")
        with mock.patch.object(clients, "k8s_sync", return_value={"lab": (now, {"pod": now})}), cluster.use("lab"):
            with self.assertRaises(clients.QueryError):      # 沒有權限收集的種類：不可以當成「沒有這個物件」
                clients.k8s_history("vmrule")


class CollectorPermission(unittest.TestCase):
    """新增的唯讀權限是選用的：沒有它、或叢集沒裝 operator，collector 照常運作，只是少了這三種資料。"""

    def cycle(self, error):
        def get(path, params=None):
            if "operator.victoriametrics.com" in path:
                if error:
                    raise clients.QueryError(error)
                return {"items": [{"metadata": {"namespace": "a", "name": "r"}, "spec": {"groups": []}}]}
            return {"items": []}
        pushed = []
        with mock.patch.object(clients, "k8s_get", side_effect=get), mock.patch.object(clients, "push_state", side_effect=pushed.extend):
            c = collector.Collector("lab")
            with self.assertLogs("collector", "WARNING") if error and "500" not in error else contextlib_null():
                first = c.cycle(1_800_000_000)
            second = c.cycle(1_800_000_060)
        return first, second, [json.loads(r["_msg"]) for r in pushed if r["kind"] == "sync"], pushed

    def test_forbidden_or_missing_crd_is_skipped_quietly(self):
        for error in ("HTTP 403: forbidden", "HTTP 404: not found"):
            first, second, sync, _ = self.cycle(error)
            self.assertEqual((first[1], second[1]), ([], []), error)
            self.assertFalse(set(sync[-1]) & k8s.OPTIONAL)
            self.assertIn("pod", sync[-1])

    def test_other_errors_still_count_as_failures(self):
        first, _, _, _ = self.cycle("HTTP 500: boom")
        self.assertEqual(set(first[1]), k8s.OPTIONAL)

    def test_collected_when_permitted(self):
        _, _, sync, pushed = self.cycle("")
        self.assertTrue(k8s.OPTIONAL <= set(sync[-1]))
        self.assertIn(("vmrule", "a", "r"), {(r["kind"], r["namespace"], r["name"]) for r in pushed})

    def test_manifest_grants_read_only_access_to_exactly_these_kinds(self):
        with open(os.path.join(ROOT, "collector", "alert-rules-rbac.yaml"), encoding="utf-8") as f:
            text = f.read()
        self.assertEqual([set(json.loads(x)) for x in re.findall(r"resources: (\[.*\])", text)], [{k8s.KINDS[k][1] for k in k8s.OPTIONAL}])
        self.assertEqual(re.findall(r"verbs: (\[.*\])", text), ['["get", "list"]'])
        self.assertEqual(re.findall(r"apiGroups: (\[.*\])", text), ['["operator.victoriametrics.com"]'])
        with open(os.path.join(ROOT, "collector", "kustomization.yaml"), encoding="utf-8") as f:
            self.assertIn("alert-rules-rbac.yaml", f.read())


class contextlib_null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Guide(unittest.TestCase):
    def test_guide_stays_under_the_size_limit(self):
        with open(os.path.join(ROOT, "docs", "deploy", "ai-observability-deploy.md"), encoding="utf-8") as f:
            self.assertLess(len(f.read()), 90000)


if __name__ == "__main__":
    unittest.main()
