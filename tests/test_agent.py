import contextlib
import json
import os
import re
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "agent"))
os.environ["CLUSTER_NAME"] = "lab"
os.environ["QUERIES_FILE"] = os.path.join(ROOT, "config", "queries.toml")

import analyze  # noqa: E402
import check  # noqa: E402
import clients  # noqa: E402
import cluster  # noqa: E402
import collect  # noqa: E402
import collector  # noqa: E402
import k8s  # noqa: E402
import kmsg  # noqa: E402
import main  # noqa: E402
import notify  # noqa: E402
from mask import mask  # noqa: E402


@contextlib.contextmanager
def k8s_api(get):
    """get(path, params) 模擬 K8s API；agent 讀到的狀態與 OpenAPI 都由它提供。"""
    def call(path, params=None):
        if isinstance(get, Exception):
            raise get
        return get(path, params)

    def state(kind, ns=None, name=None):
        base, plural = k8s.KINDS[kind]
        path = base + (f"/namespaces/{ns}" if ns else "") + "/" + plural + (f"/{name}" if name else "")
        try:
            d = call(path)
        except clients.QueryError as e:
            if name and "HTTP 404" in str(e):
                return []
            raise
        return [d] if name else d.get("items", [])
    with mock.patch.object(clients, "k8s_get", side_effect=call), mock.patch.object(clients, "k8s_state", side_effect=state):
        yield


def clusters(*names):
    """假裝目前有這些叢集。"""
    return mock.patch.dict(cluster._cache, {"at": float("inf"), "names": set(names)})


def setUpModule():
    p = clusters("lab")
    p.start()
    unittest.addModuleCleanup(p.stop)


def alert(**labels):
    return {"status": "firing", "labels": labels, "annotations": {}}


class MaskTest(unittest.TestCase):
    def test_hides_secrets(self):
        for raw, secret in [
            ('password=hunter2 ok', 'hunter2'), ('{"db_password":"p@ss w0rd","a":1}', 'p@ss w0rd'),
            ('{\\"apiKey\\":\\"abc123\\"}', 'abc123'), ('Authorization: Bearer abcdefgh12345', 'abcdefgh12345'),
            ('postgres://app:s3cr3t@db:5432/x', 's3cr3t'), ('MYSQL_ROOT_PASSWORD: root123', 'root123'),
            ('key sk-0123456789abcdef0123456789', 'sk-0123456789abcdef'), ('user bob@example.com', 'bob@example.com'),
            ('-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----', 'MIIabc'),
        ]:
            self.assertNotIn(secret, mask(raw), raw)

    def test_keeps_diagnostics(self):
        s = 'dial tcp 10.0.0.5:3306: connect: connection refused pod=order-api-7d9f exitCode=137'
        self.assertEqual(mask(s), s)
        self.assertIn('"a":1', mask('{"token":"x","a":1}'))


class CollectTest(unittest.TestCase):
    def test_target_kinds(self):
        for labels, kind in [
            ({"namespace": "a", "pod": "p"}, "pod"), ({"namespace": "a", "deployment": "d"}, "workload"),
            ({"namespace": "a", "job_name": "j", "pod": "ksm"}, "workload"),
            ({"instance": "1.2.3.4:9100", "alert_target": "node", "pod": "node-exporter-x"}, "node"),
            ({"namespace": "a", "container": "c"}, "container"), ({"namespace": "a", "service": "s"}, "service"),
            ({"namespace": "a", "persistentvolumeclaim": "v"}, "pvc"), ({"namespace": "a"}, "namespace"), ({}, "generic"),
        ]:
            self.assertEqual(collect.target_of(labels)[0], kind, labels)

    def test_locate_names_every_object_type(self):
        def pod(name, rs):
            return {"metadata": {"name": name, "namespace": "shop", "ownerReferences": [{"kind": "ReplicaSet", "name": rs}]},
                    "spec": {"containers": [{"name": "app"}]}}

        def get(path, params=None):
            if path.endswith("/pods"):
                return {"items": [pod("web-1-a", "web-1"), pod("web-1-b", "web-1")]}
            if "/replicasets/" in path:
                return {"metadata": {"ownerReferences": [{"kind": "Deployment", "name": "web"}]}}
            if path.endswith("/pods/web-1-a"):
                return pod("web-1-a", "web-1")
            raise clients.QueryError("HTTP 404: x")
        with k8s_api(get):
            self.assertEqual(collect.locate({"namespace": "shop", "container": "app"}), "namespace shop / Deployment web / container app")
            self.assertEqual(collect.locate({"namespace": "shop", "pod": "web-1-a", "container": "app"}),
                             "namespace shop / Deployment web / Pod web-1-a / container app")
            self.assertEqual(collect.locate({"namespace": "shop", "pod": "gone"}), "namespace shop / Pod gone")
            self.assertEqual(collect.locate({"namespace": "shop", "persistentvolumeclaim": "data"}), "namespace shop / PVC data")
            self.assertEqual(collect.locate({"node": "w1"}), "Node w1")
            self.assertEqual(collect.locate({"alertname": "X"}), "")
            self.assertEqual(main.locations([{"node": "w1"}, {"node": "w1"}]), "未標示叢集 / Node w1")

    def test_title_names_get_their_type(self):
        s = [("對象", "namespace shop / Deployment web、api / Pod web-1-a / container app\nnamespace shop / Deployment same / container same")]
        for raw, want in [("app 連不到主機名稱 foo", "container app 連不到主機名稱 foo"), ("shop 的 web 拉不到 image", "namespace shop 的 Deployment web 拉不到 image"),
                          ("Deployment web 壞了", "Deployment web 壞了"), ("web-1-a 重啟", "Pod web-1-a 重啟"), ("my-app 與 shop/app:v1 無關", "my-app 與 shop/app:v1 無關"),
                          ("修好same", "修好 Deployment same"), ("image 打錯", "image 打錯")]:
            self.assertEqual(notify.label_names(raw, s), want)
        self.assertEqual(notify.label_names("app 壞了", []), "app 壞了")
        node = [("對象", "叢集 a / Node w3")]
        for raw, want in [("w3 節點檔案系統唯讀", "w3 Node 檔案系統唯讀"), ("w3 Node 壞了", "w3 Node 壞了"), ("w3 kernel 出錯", "Node w3 kernel 出錯"), ("節點 w3 kernel 出錯", "Node w3 kernel 出錯")]:
            self.assertEqual(notify.label_names(raw, node), want)

    def test_unsafe_label_is_dropped(self):
        kind, v = collect.target_of({"namespace": 'a"} or up{x="', "pod": "p"})
        self.assertNotIn("namespace", v)
        self.assertIsNone(collect.render('up{namespace="$namespace"}', v))

    def test_one_failed_query_does_not_stop_collection(self):
        with k8s_api(clients.QueryError("down")), \
             mock.patch.object(clients, "query_metrics", return_value=[({"container": "c"}, 1.0)]), \
             mock.patch.object(clients, "query_logs", side_effect=clients.QueryError("down")):
            kind, sections = collect.collect(alert(namespace="a", pod="p"), collect.load_queries())
        self.assertEqual(kind, "pod")
        self.assertTrue(any("{container=c} 1" in t for _, t in sections))
        self.assertTrue(any("查詢失敗" in t for _, t in sections))


class K8sTest(unittest.TestCase):
    def test_env_values_hidden(self):
        s = k8s.dump({"spec": {"containers": [{"name": "c", "env": [{"name": "DB_PASS", "value": "topsecret"}]}]}})
        self.assertNotIn("topsecret", s)
        self.assertIn("DB_PASS=***", s)

    def test_pending_pod_shows_pvc_problem(self):
        pod = {"metadata": {"name": "db-0", "namespace": "a"}, "status": {"phase": "Pending"},
               "spec": {"volumes": [{"persistentVolumeClaim": {"claimName": "data"}}, {"emptyDir": {}}]}}
        pvc = {"spec": {"storageClassName": "fast"}, "status": {"phase": "Pending"}}
        ev = {"items": [{"metadata": {}, "involvedObject": {"kind": "PersistentVolumeClaim", "name": "data"}, "message": "fast not found"}]}
        with k8s_api(lambda p, q=None: ev if p.endswith("events") else pvc):
            text = k8s.pending_volumes([pod])
        self.assertIn("storageClassName=fast", text)
        self.assertIn("fast not found", text)

    def test_secret_kind_rejected(self):
        for kind in ("secret", "configmap"):
            with self.assertRaises(clients.QueryError):
                k8s.fetch(kind, "default")


def reply(content=None, calls=None):
    m = {"role": "assistant", "content": content}
    if calls:
        m["tool_calls"] = [{"id": str(i), "type": "function", "function": {"name": n, "arguments": a}} for i, (n, a) in enumerate(calls)]
    return m


GOOD = json.dumps({"summary": "壞了", "root_cause": "x", "confidence": "高"})


class AnalyzeTest(unittest.TestCase):
    def test_tool_loop_returns_errors_to_model(self):
        replies = [reply(calls=[("query_metrics", '{"query":"bad("}')]), reply("```json\n" + GOOD + "\n```")]
        with mock.patch.object(clients, "chat", side_effect=replies) as chat, \
             mock.patch.object(clients, "query_metrics", side_effect=clients.QueryError("parse error")):
            result, steps = analyze.analyze("t", [("s", "password=abc")])
        self.assertEqual(result["summary"], "壞了")
        self.assertIn("失敗", steps[0])
        sent = json.dumps(chat.call_args_list[1].args[0], ensure_ascii=False)
        self.assertIn("parse error", sent)
        self.assertNotIn("password=abc", sent)

    def test_llm_error_is_retried_once(self):
        with mock.patch.object(clients, "chat", side_effect=[clients.QueryError("timeout"), reply(GOOD)]), \
             mock.patch.object(analyze.time, "sleep"):
            self.assertEqual(analyze.analyze("t", [])[0]["summary"], "壞了")

    def test_empty_reply_lowers_reasoning_effort(self):
        with mock.patch.object(clients, "chat", side_effect=[reply(""), reply(GOOD)]) as chat:
            self.assertEqual(analyze.analyze("t", [])[0]["summary"], "壞了")
        self.assertEqual([c.args[-1] for c in chat.call_args_list], [None, "low"])
        self.assertIn("沒有收到任何輸出", chat.call_args_list[1].args[0][-1]["content"])

    def test_unsupported_effort_is_dropped(self):
        with mock.patch.object(clients, "chat", side_effect=[reply(""), clients.QueryError("HTTP 400: reasoning_effort"), reply(GOOD)]) as chat, \
             mock.patch.object(analyze.time, "sleep"):
            self.assertEqual(analyze.analyze("t", [])[0]["summary"], "壞了")
        self.assertIsNone(chat.call_args_list[-1].args[-1])

    def test_rounds_are_limited(self):
        loop = reply(calls=[("get_events", '{"namespace":"a","name":"b"}')])
        with mock.patch.object(clients, "chat", return_value=loop) as chat, \
             k8s_api(lambda p, q=None: {"items": []}):
            with self.assertRaises(clients.QueryError):
                analyze.analyze("t", [])
        self.assertEqual(chat.call_count, analyze.settings.MAX_TOOL_ROUNDS + 3)


class CheckTest(unittest.TestCase):
    R = "#/components/schemas/"
    DEFS = {"Svc": {"x-kubernetes-group-version-kind": [{"group": "", "kind": "Service", "version": "v1"}],
                    "properties": {"spec": {"allOf": [{"$ref": R + "Spec"}]}}},
            "Spec": {"type": "object", "properties": {"ports": {"type": "array", "items": {"$ref": R + "Port"}},
                                                      "selector": {"type": "object", "additionalProperties": {"type": "string"}}}},
            "Port": {"type": "object", "properties": {"port": {"type": "integer"}, "targetPort": {"format": "int-or-string", "oneOf": []}}}}
    OBJ = {"spec": {"ports": [{"port": 80, "targetPort": 8080}], "selector": {"app": "x"}}}

    def run_check(self, cmd):
        def get(path, params=None):
            if path.startswith("/openapi"):
                return {"components": {"schemas": self.DEFS}}
            if path.endswith("/gone"):
                raise clients.QueryError("HTTP 404: not found")
            return self.OBJ
        check._schemas.clear()
        with k8s_api(get):
            return check.check(cmd)

    def test_patch(self):
        j = "kubectl -n a patch svc b --type=json -p '[%s]'"
        self.assertIsNone(self.run_check(j % '{"op":"replace","path":"/spec/ports/0/targetPort","value":80}'))
        self.assertIn("數字", self.run_check(j % '{"op":"replace","path":"/spec/ports/0/targetPort","value":"80"}'))
        self.assertIn("沒有 runAs", self.run_check(j % '{"op":"add","path":"/spec/runAs","value":1}'))
        self.assertIn("不存在", self.run_check(j % '{"op":"replace","path":"/spec/ports/3/port","value":1}'))
        self.assertIsNone(self.run_check("""kubectl patch service b -n a -p '{"spec":{"selector":{"app":"y"}}}'"""))
        self.assertIn("integer", self.run_check("""kubectl patch service b -n a -p '{"spec":{"ports":[{"port":"80"}]}}'"""))

    def test_target(self):
        self.assertIn("不存在", self.run_check("kubectl -n a rollout restart deploy/gone"))
        self.assertIn("namespace", self.run_check("kubectl scale deploy/x --replicas=1"))
        self.assertIn("不支援 pvc", self.run_check("kubectl -n a create pvc x --storage-class=y"))
        self.assertIn("沒有 defaultMode", self.run_check("""kubectl -n a patch configmap x --type=merge -p '{"defaultMode":493}'"""))
        for ok in ("kubectl -n a create configmap x --from-literal=a=b", "kubectl -n a scale deploy/x --replicas=1", "kubectl -n a get pod gone", "kubectl -n a set image deploy/x c=<正確版本>", "helm upgrade x"):
            self.assertIsNone(self.run_check(ok), ok)

    def test_set_command(self):
        deploy = {"spec": {"template": {"spec": {"containers": [{"name": "app"}]}}}}
        with mock.patch.object(self, "OBJ", deploy):
            self.assertIn("要用 -c", self.run_check("kubectl -n a set env deploy/x app KEY=v"))
            self.assertIn("沒有名為 web", self.run_check("kubectl -n a set env deploy/x -c web KEY=v"))
            self.assertIn("沒有名為 web", self.run_check("kubectl -n a set image deploy/x web=nginx:1"))
            for ok in ("set env deploy/x -c app KEY=v OLD-", "set env deploy/x KEY=<正確的值>", "set image deployment x app=nginx:1",
                       "set resources deploy/x -c app --limits=memory=1Gi", "set resources deploy x -c=app --limits cpu=1,memory=1Gi"):
                self.assertIsNone(self.run_check("kubectl -n a " + ok), ok)

    def test_pod_spec_is_immutable(self):
        j = "kubectl -n a patch pod x --type=json -p '[{\"op\":\"replace\",\"path\":\"%s\",\"value\":%s}]'"
        self.assertIn("刪除重建", self.run_check(j % ("/spec/containers/0/readinessProbe", "{}")))
        self.assertIn("刪除重建", self.run_check("""kubectl -n a patch pod x -p '{"spec":{"containers":[{"name":"c","livenessProbe":null}]}}'"""))
        self.assertIn("刪除重建", self.run_check("kubectl -n a set resources pod x --limits=cpu=1"))
        with mock.patch.object(self, "OBJ", {"metadata": {"ownerReferences": [{"kind": "ReplicaSet"}]}}):
            self.assertIn("Deployment", self.run_check(j % ("/spec/nodeSelector", "{}")))
        self.assertIsNone(check._pod_immutable({}, [{"op": "replace", "path": "/spec/containers/0/image", "value": "x"}]))
        self.assertIsNone(check._pod_immutable({}, {"metadata": {"labels": {"a": "b"}}}))

    def test_bad_command_is_returned_to_model_once(self):
        bad = json.dumps({"summary": "s", "solution": [{"step": "a", "command": "kubectl -n a delete pod gone"}]})
        with mock.patch.object(clients, "chat", side_effect=[reply(bad), reply(bad)]) as chat, \
             k8s_api(clients.QueryError("HTTP 404: x")):
            result, steps = analyze.analyze("t", [])
        self.assertEqual(chat.call_count, 2)
        self.assertIn("不存在", result["solution"][0]["check"])


class GoneTest(unittest.TestCase):
    def gone(self, labels, objects, firing=False):
        """objects：存在的物件路徑 -> 是否正在刪除。"""
        def get(path, params=None):
            for suffix, deleting in objects.items():
                if path.endswith(suffix):
                    return {"metadata": {"deletionTimestamp": "x"} if deleting else {}}
            raise clients.QueryError("HTTP 404: not found")
        with k8s_api(get), \
             mock.patch.object(clients, "query_metrics", return_value=[({}, 1.0)] if firing else []):
            return collect.gone(labels)

    def test_pod_alert_of_deleted_target_is_dropped(self):
        lb = {"alertname": "PodCrashLooping", "namespace": "a", "pod": "p", "container": "c"}
        self.assertFalse(self.gone(lb, {"/namespaces/a": False, "/pods/p": False}))
        self.assertTrue(self.gone(lb, {"/namespaces/a": True, "/pods/p": False}, firing=True))
        self.assertTrue(self.gone(lb, {"/namespaces/a": False}, firing=True))
        self.assertFalse(self.gone({**lb, "alertname": "PodStuckTerminating"}, {"/namespaces/a": True, "/pods/p": True}))

    def test_missing_service_alert_is_kept_while_firing(self):
        absent = {"alertname": "PromgoDown", "namespace": "a", "service": "web"}
        self.assertFalse(self.gone(absent, {}, firing=True))
        self.assertFalse(self.gone(absent, {"/namespaces/a": False}))
        deploy = {"alertname": "X", "namespace": "a", "deployment": "web"}
        self.assertFalse(self.gone(deploy, {"/namespaces/a": False}, firing=True))
        self.assertTrue(self.gone(deploy, {"/namespaces/a": False}))

    def test_api_error_never_drops_an_alert(self):
        with k8s_api(clients.QueryError("HTTP 500: x")):
            self.assertFalse(collect.gone({"alertname": "X", "namespace": "a", "pod": "p"}))


class MainTest(unittest.TestCase):
    def setUp(self):
        main.known = main.Incidents(3600)
        main.patrol_known = main.Incidents(86400)
        main.skip_logged.clear()
        self.now = [0]
        main.batches = main.Batcher(60, lambda: self.now[0])

    def run_batches(self, result):
        """處理所有到期的批次，回傳寄出的主旨。"""
        self.now[0] += 60
        with mock.patch.object(analyze, "analyze", return_value=(result, [])), \
             mock.patch.object(collect, "collect", return_value=("pod", [])), mock.patch.object(notify, "send") as send:
            while (b := main.batches.due()):
                main.handle(b)
        return [c.args[0] for c in send.call_args_list]

    def test_one_root_cause_one_mail(self):
        crash = alert(alertname="PodCrashLooping", severity="critical", namespace="shop", pod="order-api-7c75c64-jnvhm", container="order-api")
        main.accept({"alerts": [crash]})
        self.assertIsNone(main.batches.due())
        sent = self.run_batches({"title": "order-api 連不到 mysql", "summary": "s", "related": ["shop/mysql-0", "shop/mysql-data"]})
        self.assertEqual(sent, ["[嚴重][lab] container order-api 連不到 mysql"])
        later = [crash, alert(alertname="DeploymentReplicasUnavailable", severity="warning", namespace="shop", deployment="order-api"),
                 alert(alertname="StatefulSetReplicasNotReady", severity="warning", namespace="shop", statefulset="mysql"),
                 alert(alertname="LogErrorSpike", severity="warning", namespace="shop", container="order-api")]
        self.assertEqual(main.accept({"alerts": later}), 0)
        self.assertEqual(main.accept({"alerts": [alert(alertname="PodCrashLooping", namespace="shop", pod="order-api-gateway-7c75c64-abcde"),
                                                 alert(alertname="DeploymentReplicasUnavailable", namespace="other", deployment="order-api")]}), 2)

    def test_skipped_alert_is_logged_once_per_hour(self):
        crash = alert(alertname="PodCrashLooping", severity="critical", namespace="shop", pod="cart-0", container="cart")
        main.known.record([crash["labels"]])
        quiet = alert(alertname="PodNotReady", namespace="test-1", pod="x-0")
        with mock.patch.object(main.settings, "EXCLUDE_NAMESPACES", {"test-*"}), self.assertLogs("agent", "INFO") as logs:
            for _ in range(3):      # Alertmanager 重送
                self.assertEqual(main.accept({"alerts": [crash, quiet]}), 0)
        self.assertEqual(logs.output, ["INFO:agent:略過告警 alert=PodCrashLooping target=shop/cart-0 reason=同一件事已處理過",
                                       "INFO:agent:略過告警 alert=PodNotReady target=test-1/x-0 reason=namespace 被排除"])
        for key in main.skip_logged:
            main.skip_logged[key] -= main.SKIP_LOG_SECONDS
        with self.assertLogs("agent", "INFO") as logs:
            main.accept({"alerts": [crash]})
        self.assertEqual(len(logs.output), 1)
        with self.assertNoLogs("agent", "INFO"):    # 沒有略過的告警不寫
            self.assertEqual(main.accept({"alerts": [alert(alertname="A", namespace="other", pod="y-0")]}), 1)

    def test_same_namespace_is_batched(self):
        main.accept({"alerts": [alert(alertname="A", namespace="n", pod="x-0"), alert(alertname="B", namespace="n", deployment="y"),
                                alert(alertname="A", namespace="m", pod="x-0"), {**alert(alertname="C"), "status": "resolved"}]})
        self.assertEqual(len(main.batches), 2)
        self.assertEqual(len(self.run_batches({"title": "t", "summary": "s"})), 2)

    def test_no_action_warning_is_silent_but_critical_is_not(self):
        quiet = {"title": "t", "summary": "s", "needs_action": False}
        main.accept({"alerts": [alert(alertname="A", severity="warning", namespace="n", pod="x-0")]})
        self.assertEqual(self.run_batches(quiet), [])
        main.accept({"alerts": [alert(alertname="B", severity="critical", namespace="n", pod="x-0")]})
        self.assertEqual(len(self.run_batches(quiet)), 1)

    def test_failed_mail_is_not_recorded(self):
        a = alert(alertname="A", namespace="n", pod="x-0")
        with mock.patch.object(main, "report", return_value=(False, None)), mock.patch.object(collect, "collect", return_value=("pod", [])):
            main.handle([a])
        self.assertFalse(main.known.known(a["labels"]))

    def test_incident_expires(self):
        now = [0]
        i = main.Incidents(10, lambda: now[0])
        lb = {"namespace": "n", "deployment": "d"}
        i.record([lb])
        self.assertTrue(i.known(lb))
        now[0] = 11
        self.assertFalse(i.known(lb))

    def test_patrol_skips_what_is_already_alerting(self):
        alerts = [{"namespace": "a", "pod": "p-1"}, {"namespace": "a", "statefulset": "db"}, {"instance": "1:9100"}]
        self.assertTrue(main.covered({"namespace": "a", "pod": "p-1"}, alerts))
        self.assertTrue(main.covered({"namespace": "a", "pod": "db-0"}, alerts))
        self.assertTrue(main.covered({"instance": "1:9100"}, alerts))
        self.assertFalse(main.covered({"namespace": "b", "pod": "p-1"}, alerts))
        self.assertFalse(main.covered({"namespace": "a", "pod": "other-1"}, alerts))

    def test_no_mail_when_target_is_deleted_during_analysis(self):
        main.batches.add(alert(alertname="PodCrashLooping", severity="critical", namespace="a", pod="p"))
        with mock.patch.object(collect, "gone", side_effect=[False, True]):
            self.assertEqual(self.run_batches({"title": "t", "summary": "s"}), [])
        self.assertFalse(main.known.known({"alertname": "PodCrashLooping", "namespace": "a", "pod": "p"}))

    def test_failed_patrol_sends_no_mail_and_is_retried(self):
        rows = [({"namespace": "a", "pod": "p-1"}, 1.0)]
        queries = {"patrol": [{"title": "t", "query": "q"}]}
        with mock.patch.object(clients, "query_metrics", side_effect=lambda q: [] if q.startswith("ALERTS") else rows), \
             mock.patch.object(collect, "load_queries", return_value=queries), \
             mock.patch.object(collect, "collect", return_value=("pod", [])), \
             mock.patch.object(analyze, "analyze", side_effect=clients.QueryError("x")), \
             mock.patch.object(notify, "send") as send:
            self.assertEqual(main.patrol(), 1)
            self.assertEqual(main.patrol(), 1)
        send.assert_not_called()

    def test_llm_failure_still_sends_mail(self):
        with mock.patch.object(clients, "chat", side_effect=clients.QueryError("LLM down")), \
             mock.patch.object(analyze.time, "sleep"), \
             mock.patch.object(notify, "send") as send:
            self.assertTrue(main.report("X", "警告", "ctx", "task", [("Pod 狀態", "CrashLoop")])[0])
        subject, text, _ = send.call_args.args
        self.assertIn("分析失敗", subject)
        self.assertIn("CrashLoop", text)


class LlmCheckTest(unittest.TestCase):
    """定期的 LLM 檢查與 ai_agent_llm_up 指標。"""

    def setUp(self):
        main.llm.update(up=None, at=None, error="")
        main.analyzing.clear()
        self.addCleanup(main.analyzing.clear)

    @contextlib.contextmanager
    def llm_server(self, code, body):
        """真的 HTTP server，回傳固定內容；收到的請求放在 seen。"""
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with mock.patch.object(clients.settings, "LLM_URL", f"http://127.0.0.1:{server.server_address[1]}"), \
                 mock.patch.object(clients.settings, "LLM_MODEL", "local-main"):
                yield seen
        finally:
            server.shutdown()
            server.server_close()

    def test_model_not_found_is_reported_with_the_reason(self):
        with self.llm_server(400, {"detail": "Model not found"}), self.assertLogs("agent", "WARNING") as logs:
            main.check_llm()
            main.check_llm()
        self.assertEqual(main.llm_metrics(), ["ai_agent_llm_up 0", """ai_agent_llm_check_failed{reason="HTTP 400: {'detail': 'Model not found'}"} 1"""])
        self.assertEqual(len(logs.output), 1)   # 原因沒變就不重複寫 log
        self.assertIn("Model not found", logs.output[0])

    def test_working_llm_is_up_and_the_check_uses_tool_calling(self):
        ok = {"choices": [{"message": {"content": "", "tool_calls": [{"id": "1", "function": {"name": "ping", "arguments": "{}"}}]}}]}
        with self.llm_server(200, ok) as seen:
            main.check_llm()
        self.assertEqual(main.llm_metrics(), ["ai_agent_llm_up 1"])
        self.assertEqual(seen[0]["tools"][0]["function"]["name"], "ping")

    def test_model_that_does_not_call_the_tool_is_down(self):
        with self.llm_server(200, {"choices": [{"message": {"content": "pong"}}]}):
            main.check_llm()
        self.assertEqual(main.llm_metrics()[0], "ai_agent_llm_up 0")
        self.assertIn("沒有呼叫工具", main.llm_metrics()[1])

    def test_unreachable_llm_is_down_and_recovers(self):
        with mock.patch.object(clients.settings, "LLM_URL", "http://127.0.0.1:1"):
            main.check_llm()
        self.assertEqual(main.llm_metrics()[0], "ai_agent_llm_up 0")
        with mock.patch.object(clients, "llm_check"):
            main.check_llm()
        self.assertEqual(main.llm_metrics(), ["ai_agent_llm_up 1"])

    def test_check_uses_a_short_timeout(self):
        with mock.patch.object(clients, "_open", return_value='{"choices":[{"message":{"tool_calls":[{}]}}]}') as o, \
             mock.patch.object(clients.settings, "LLM_URL", "http://llm.test"):
            clients.llm_check()
        self.assertEqual(o.call_args.args[1], clients.settings.LLM_CHECK_TIMEOUT)
        self.assertLessEqual(clients.settings.LLM_CHECK_TIMEOUT, 30)

    def test_reason_is_a_valid_masked_label_value(self):
        main.llm.update(up=0, at=time.monotonic(), error='HTTP 401: {"error":"bad\\key"}\npassword=hunter2 ' + "x" * 500)
        line = main.llm_metrics()[1]
        reason = re.fullmatch(r'ai_agent_llm_check_failed\{reason="([^"\\\n]*)"\} 1', line).group(1)
        self.assertLessEqual(len(reason), 150)
        self.assertNotIn("hunter2", reason)

    def test_no_metric_when_disabled_or_before_the_first_result(self):
        self.assertEqual(main.llm_metrics(), [])                 # LLM_CHECK_INTERVAL=0，檢查沒有啟動
        main.llm["at"] = time.monotonic()
        self.assertEqual(main.llm_metrics(), [])                 # 剛啟動，正常重啟不會出現 0

    def test_stuck_check_counts_as_down(self):
        old = time.monotonic() - 3 * main.settings.LLM_CHECK_INTERVAL - main.settings.LLM_CHECK_TIMEOUT - 1
        for up in (1, None):
            main.llm.update(up=up, at=old)
            self.assertEqual(main.llm_metrics(), ["ai_agent_llm_up 0", 'ai_agent_llm_check_failed{reason="檢查沒有回應"} 1'])

    def test_check_waits_for_a_running_analysis(self):
        main.analyzing.set()
        order = []
        sleeps = iter([None, None, main.analyzing.clear])

        def sleep(_):
            order.append("sleep")
            (next(sleeps) or (lambda: None))()
        with mock.patch.object(main.time, "sleep", side_effect=sleep), \
             mock.patch.object(clients, "llm_check", side_effect=lambda: order.append("check")):
            main.check_llm()
        self.assertEqual(order, ["sleep", "sleep", "sleep", "check"])

    def test_check_does_not_wait_forever(self):
        main.analyzing.set()
        with mock.patch.object(main.time, "sleep") as sleep, mock.patch.object(clients, "llm_check") as check:
            main.check_llm()
        self.assertEqual(sleep.call_count, main.settings.LLM_CHECK_INTERVAL)
        check.assert_called_once()

    def test_analysis_marks_itself_as_running_and_always_clears(self):
        seen = []

        def fake(*args):
            seen.append(main.analyzing.is_set())
            raise clients.QueryError("HTTP 400: Model not found")
        with mock.patch.object(analyze, "analyze", side_effect=fake), mock.patch.object(notify, "send"):
            main.report("X", "警告", "ctx", "task", [])
        self.assertEqual(seen, [True])
        self.assertFalse(main.analyzing.is_set())

    def test_slow_llm_check_does_not_block_analysis(self):
        """檢查卡在 LLM 時，分析照常完成。"""
        release, started = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def stuck():
            started.set()
            release.wait(10)
        with mock.patch.object(clients, "llm_check", side_effect=stuck), \
             mock.patch.object(analyze, "analyze", return_value=({"title": "t", "summary": "s"}, [])), \
             mock.patch.object(notify, "send") as send:
            t = threading.Thread(target=main.check_llm, daemon=True)
            t.start()
            self.assertTrue(started.wait(5))
            self.assertTrue(main.report("X", "警告", "ctx", "task", [])[0])
            send.assert_called_once()
            self.assertTrue(t.is_alive())
            release.set()
            t.join(5)

    def test_metrics_endpoint_exposes_llm_up(self):
        main.llm.update(up=1, at=time.monotonic(), error="")
        server = ThreadingHTTPServer(("127.0.0.1", 0), main.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with mock.patch.object(clients, "k8s_sync", return_value={}):
            body = urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/metrics", timeout=5).read().decode()
        self.assertIn("ai_agent_llm_up 1\n", body)
        for name in ("ai_agent_analysis_failed_total", "ai_agent_mail_failed_total", "ai_agent_queue_length"):   # 告警規則用到的指標
            self.assertRegex(body, rf"(?m)^{name} \d+$")


class NotifyTest(unittest.TestCase):
    def test_flags_changing_commands(self):
        for cmd, ok in [("kubectl get pod -n a", True), ("kubectl -n a logs x --tail=5", True),
                        ("kubectl rollout status deploy/x", True), ("kubectl rollout restart deploy/x", False),
                        ("kubectl delete pod x", False), ("kubectl get pod; rm -rf /", False),
                        ("kubectl get pod -n a && kubectl get pvc -n a", True), ("kubectl get pod && kubectl delete pod x", False),
                        ("kubectl get po -o name | xargs kubectl delete", False)]:
            self.assertEqual(notify.is_read_only(cmd), ok, cmd)

    def test_multiline_command_can_be_pasted(self):
        cmd = "kubectl apply -f - <<'EOF'\nkind: X\nEOF"
        text, _ = notify.render("t", "c", {"summary": "s", "solution": [{"step": "a", "command": cmd}, {"step": "b"}]}, [])
        self.assertIn("\n" + cmd + "\n", text)

    def test_terms_are_always_english(self):
        for raw, want in [("容器一直重開", "container 一直重開"), ("這個容器的記憶體", "這個 container 的記憶體"), ("shop 命名空間", "shop namespace"),
                          ("命名空間（namespace）裡", "namespace 裡"), ("2 個容器", "2 個 container"), ("kubectl -n a get pod", "kubectl -n a get pod")]:
            self.assertEqual(notify.unify_terms(raw), want)

    def test_mail_omits_evidence_and_raw_alerts(self):
        text, page = notify.render("t", "ALERT-CONTEXT", {"summary": "s", "evidence": ["EVIDENCE"]}, [])
        for x in ("ALERT-CONTEXT", "EVIDENCE"):
            self.assertNotIn(x, text + page)
        self.assertIn("【對象】\nnamespace a", notify.render("t", "c", {"summary": "s"}, [("對象", "namespace a"), ("其他", "RAW")])[0])
        self.assertIn("ALERT-CONTEXT", notify.render("t", "ALERT-CONTEXT", None, [])[0])

    def test_html_escaped(self):
        _, page = notify.render("t", "<script>", {"summary": "<b>", "solution": [{"step": "s", "command": "kubectl delete pod x"}, "x"]}, [])
        self.assertNotIn("<script>", page)


class FakeLogs:
    """只實作用得到的 VictoriaLogs 行為：存紀錄、取每個物件最新一筆。"""
    def __init__(self):
        self.rows = []

    def push(self, rows):
        self.rows += [dict(r) for r in rows]

    def query(self, logsql, start):
        want = dict(re.findall(r'(\w+):="([^"]*)"', logsql))
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start))
        latest = {}
        for r in self.rows:
            if r["_time"] >= since and all(r.get(k) == v for k, v in want.items()):
                key = (r["cluster"],) if "partition by (cluster)" in logsql else (r["namespace"], r["name"])
                if key not in latest or r["_time"] >= latest[key]["_time"]:
                    latest[key] = r
        return list(latest.values())


class MultiClusterTest(unittest.TestCase):
    def setUp(self):
        self.logs, self.api = FakeLogs(), {}
        for p in (mock.patch.object(clients, "push_state", side_effect=self.logs.push),
                  mock.patch.object(clients, "_state_query", side_effect=self.logs.query),
                  mock.patch.object(clients, "k8s_get", side_effect=self.get), clusters("a", "b")):
            p.start()
            self.addCleanup(p.stop)
        clients._sync_cache["at"] = None

    def get(self, path, params=None):
        kind = path.rsplit("/", 1)[1]
        if isinstance(self.api.get(kind), Exception):
            raise self.api[kind]
        return {"items": self.api.get(kind, []), "metadata": {}}

    @staticmethod
    def pod(name, image="x", **spec):
        return {"metadata": {"namespace": "shop", "name": name, "labels": {"app": name}}, "spec": {"containers": [{"name": "c", "image": image, **spec}]}}

    def read(self, name, kind="pod", ns="shop"):
        clients._sync_cache["at"] = None
        with cluster.use(name):
            return k8s.fetch(kind, ns)

    def test_same_name_in_two_clusters_stays_separate(self):
        now = time.time()
        for name, image in (("a", "good"), ("b", "broken")):
            self.api["pods"] = [self.pod("api", image)]
            collector.Collector(name).cycle(now)
        self.assertEqual([p["spec"]["containers"][0]["image"] for p in self.read("a") + self.read("b")], ["good", "broken"])
        with cluster.use("c"), self.assertRaisesRegex(clients.QueryError, "沒有最新的 K8s 狀態"):
            k8s.fetch("pod", "shop")

    def test_collector_sends_changes_and_deletions_only(self):
        c, now = collector.Collector("a"), time.time() - 120
        self.api["pods"] = [self.pod("x"), self.pod("y")]
        self.assertEqual(c.cycle(now)[0], 2)
        self.assertEqual(c.cycle(now + 60)[0], 0)
        self.api["pods"] = [self.pod("x", "new")]
        self.assertEqual(c.cycle(now + 120)[0], 2)
        self.assertEqual([p["spec"]["containers"][0]["image"] for p in self.read("a")], ["new"])
        with cluster.use("a"):
            self.assertTrue(collect.gone({"cluster": "a", "namespace": "shop", "pod": "y"}))

    def test_failed_collection_is_not_treated_as_deleted(self):
        c, now = collector.Collector("a"), time.time() - 60
        self.api["namespaces"] = [{"metadata": {"name": "shop"}}]
        self.api["pods"] = [self.pod("x")]
        c.cycle(now)
        self.api["pods"] = clients.QueryError("HTTP 500: x")
        self.assertEqual(c.cycle(now + 60)[1], ["pod"])
        clients._sync_cache["at"] = None
        with cluster.use("a"):
            self.assertFalse(collect.gone({"cluster": "a", "namespace": "shop", "pod": "x"}))

    def test_stale_state_never_drops_an_alert(self):
        collector.Collector("a").cycle(time.time() - 3600)
        clients._sync_cache["at"] = None
        with cluster.use("a"):
            self.assertFalse(collect.gone({"cluster": "a", "namespace": "shop", "pod": "x"}))

    def test_restarted_collector_forgets_deleted_objects(self):
        now = time.time()
        self.api["pods"] = [self.pod("old")]
        collector.Collector("a").cycle(now - 60)
        self.api["pods"] = [self.pod("new")]
        collector.Collector("a").cycle(now)
        self.assertEqual([p["metadata"]["name"] for p in self.read("a")], ["new"])

    def test_secrets_never_leave_the_cluster(self):
        p = self.pod("x", env=[{"name": "DB_PASS", "value": "hunter2"}, {"name": "K", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}}],
                     args=["--password=hunter2"])
        p["metadata"]["annotations"] = {collector.LAST_APPLIED: "hunter2", "note": "token=hunter2"}
        self.api["pods"] = [p]
        collector.Collector("a").cycle()
        sent = json.dumps(self.logs.rows)
        self.assertNotIn("hunter2", sent)
        self.assertIn("secretKeyRef", sent)
        self.assertEqual([k for k in k8s.KINDS if k in ("secret", "configmap")], [])

    def test_queries_are_limited_to_the_cluster(self):
        sent = []

        def get(url, params, timeout=30, headers=None):
            sent.append(params)
            return '{"data":{"resultType":"vector","result":[]}}' if "/api/v1/query" in url else ""
        with mock.patch.object(clients, "_get", side_effect=get):
            for name in ("b", "lab", None):
                with cluster.use(name):
                    clients.query_metrics("up")
                    clients.query_logs("*")
        self.assertEqual([p.get("extra_filters[]") or p.get("extra_filters") for p in sent],
                         ['{cluster="b"}', 'cluster:="b"', '{cluster=~"lab|"}', 'cluster:="lab" or cluster:=""', None, None])

    def test_alerts_of_two_clusters_are_two_incidents(self):
        lb = {"alertname": "PodCrashLooping", "namespace": "shop", "pod": "api-0", "severity": "critical"}
        i = main.Incidents(3600)
        i.record([{**lb, "cluster": "a"}])
        self.assertTrue(i.known({**lb, "cluster": "a"}))
        self.assertFalse(i.known({**lb, "cluster": "b"}))
        b = main.Batcher(0)
        b.add(alert(**lb, cluster="a"))
        b.add(alert(**lb, cluster="b"))
        self.assertEqual([len(b.due()), len(b.due()), b.due()], [1, 1, None])

    def test_alert_without_cluster_label(self):
        self.assertEqual(cluster.of({"alertname": "X"}), "")
        with clusters("lab"):
            self.assertEqual(cluster.of({"alertname": "X"}), "lab")
        with cluster.use(""):
            self.assertIn("cluster", analyze.tools()[0]["function"]["parameters"]["properties"])
            self.assertIn("a、b", main.cluster_hint())
            with self.assertRaisesRegex(clients.QueryError, "沒有這個叢集"):
                analyze.run_tool("query_metrics", {"query": "up", "cluster": "nope"})
        self.assertNotIn("cluster", analyze.TOOLS[0]["function"]["parameters"]["properties"])

    def test_mail_shows_the_cluster(self):
        r = {"summary": "s", "solution": [{"step": "a", "command": "kubectl -n x delete pod y && kubectl -n x get pod"}]}
        self.assertIn("請在叢集 a 執行", notify.render("t", "c", r, [], "a")[0])
        with mock.patch.object(notify.settings, "KUBECTL_CONTEXT", True):
            text = notify.render("t", "c", r, [], "a")[0]
        self.assertIn("kubectl --context a -n x delete pod y && kubectl --context a -n x get pod", text)
        with cluster.use("a"), mock.patch.object(collect, "locate", return_value="namespace shop / Pod x"):
            self.assertEqual(main.locations([{}]), "叢集 a / namespace shop / Pod x")

    def test_every_rule_keeps_the_cluster(self):
        with open(os.path.join(ROOT, "alerting", "vmrule-generic.yaml")) as f:
            lines = f.read().splitlines()
        self.assertEqual([x for x in lines if re.search(r"\b(by|on) ?\((?!cluster|uid\))", x)], [])   # 只有跨名稱比對 Pod UID 來認出改名時例外


class RenameTest(unittest.TestCase):
    """叢集改名：用 kube-system namespace 的 UID 認出是同一個叢集，舊名稱不再當成失聯；真的失聯照常告警。"""
    def setUp(self):
        self.logs, self.uid, self.metrics, self.own, self.now = FakeLogs(), "uid-1", {}, {"lab"}, time.time()
        for p in (mock.patch.object(clients, "push_state", side_effect=self.logs.push),
                  mock.patch.object(clients, "_state_query", side_effect=self.logs.query),
                  mock.patch.object(clients, "k8s_get", side_effect=self.get),
                  mock.patch.object(clients, "query_metrics", side_effect=self.query),
                  mock.patch.dict(clients._sync_cache, {"at": None, "data": {}, "all": {}, "ids": {}, "renamed": {}}),
                  mock.patch.dict(cluster._cache, {"at": None, "names": set(), "metrics": {}, "own": set()})):
            p.start()
            self.addCleanup(p.stop)

    def get(self, path, params=None):
        made = {"uid-1": "2026-01-01T00:00:00Z", "uid-2": "2026-02-02T00:00:00Z"}[self.uid]
        items = [{"metadata": {"name": "kube-system", "uid": self.uid, "creationTimestamp": made}}] if path.endswith("/namespaces") else []
        return {"items": items, "metadata": {}}

    def query(self, promql):
        """self.metrics：{有 metrics 的叢集名稱: kube-system 的建立時間}。"""
        if "kube_namespace_created" in promql:
            return [({"cluster": c}, t) for c, t in self.metrics.items() if t]
        return [({"cluster": c}, 1) for c in (self.own if "ai-agent" in promql else self.metrics)]

    def report(self, name, minutes_ago, uid="uid-1"):
        """叢集用 name 這個名稱回報一次。用的是真正的 collector，所以舊版 collector 送的資料也一樣認得出來。"""
        self.uid = uid
        collector.Collector(name).cycle(self.now - minutes_ago * 60)

    def state(self):
        clients._sync_cache["at"] = cluster._cache["at"] = None
        return sorted(clients.k8s_sync())

    def test_old_name_is_not_a_lost_cluster_after_a_rename(self):
        self.report("old", 20)
        self.report("new", 1)
        self.metrics = {"new": 1767225600}
        with self.assertLogs("agent", "INFO") as logs:
            self.assertEqual(self.state(), ["new"])
        self.assertIn("叢集 old 已改名為 new", logs.output[0])
        self.assertEqual([x.split("{")[1].split("}")[0] for x in main.state_age()], ['target_cluster="new"'])   # K8sStateStale 看不到舊名稱
        self.assertEqual(cluster.known(), {"new", "lab"})            # 不巡檢舊名稱，沒有 cluster 標籤的告警也不會因此分不出叢集
        self.assertEqual(cluster.mismatches(), [])

    def test_old_name_is_dropped_at_once_when_the_new_name_has_state_and_metrics(self):
        self.report("old", 1)
        self.report("new", 0)                                        # 新名稱剛回報第一次
        self.metrics = {"old": 1767225600, "new": 1767225600}        # 舊名稱的 metrics 還在查詢的回溯範圍內
        self.state()
        self.assertEqual(cluster.known(), {"new", "lab"})            # 不會用舊名稱巡檢
        with mock.patch.object(main.settings, "CLUSTER_NAME", "new"):
            self.assertEqual(cluster.of({"alertname": "LogErrorSpike"}), "new")   # 沒有 cluster 標籤的告警仍然知道是哪個叢集
        self.metrics = {"old": 1767225600}                           # 只改了 collector：metrics 還用舊名稱，要繼續巡檢它
        self.state()
        self.assertEqual(cluster.known(), {"old", "new", "lab"})

    def test_really_lost_cluster_still_alerts(self):
        self.report("lost", 20)
        self.report("other", 1, "uid-2")                             # 別的叢集還在，UID 不同
        self.assertEqual(self.state(), ["lost", "other"])
        ages = dict(re.findall(r'target_cluster="(\w+)"} (\d+)', "\n".join(main.state_age())))
        self.assertGreater(int(ages["lost"]), 600)

    def test_renamed_cluster_that_is_lost_later_alerts_under_the_new_name_only(self):
        self.report("old", 300)
        self.report("new", 30)
        self.assertEqual(self.state(), ["new"])
        self.assertGreater(int(main.state_age()[0].split()[-1]), 600)

    def test_old_name_stays_until_the_new_name_has_reported(self):
        self.report("old", 5)
        self.assertEqual(self.state(), ["old"])                      # 新名稱還沒出現
        self.report("new", 4)
        self.assertEqual(self.state(), ["new", "old"])               # 相差不到 3 分鐘：可能是兩個 collector 同時在跑，先不判斷
        self.report("new", 1)
        self.assertEqual(self.state(), ["new"])

    def test_two_renames_and_renaming_back(self):
        self.report("a", 60)
        self.report("b", 40)
        self.report("c", 20)
        self.assertEqual(self.state(), ["c"])
        self.assertEqual(clients._sync_cache["renamed"], {"a": "c", "b": "c"})
        self.report("a", 1)                                          # 改回最早的名稱
        self.assertEqual(self.state(), ["a"])

    def test_rebuilt_cluster_with_the_same_name_is_unchanged(self):
        self.report("a", 60)
        self.report("a", 1, "uid-2")
        self.assertEqual(self.state(), ["a"])
        self.assertEqual(clients.k8s_ids()["a"][0], "uid-2")

    def test_failed_identity_lookup_never_hides_a_cluster(self):
        self.report("old", 20)
        self.report("new", 1)
        real = self.logs.query

        def query(logsql, start):
            if 'kind:="namespace"' in logsql:
                raise clients.QueryError("HTTP 500: x")
            return real(logsql, start)
        with mock.patch.object(clients, "_state_query", side_effect=query), self.assertLogs("agent", "WARNING"):
            self.assertEqual(self.state(), ["new", "old"])           # 認不出來就照舊：舊名稱會告警，不會漏掉真的失聯

    def test_state_without_identity_is_never_treated_as_renamed(self):
        for name, ago in (("old", 20), ("new", 1)):                  # 沒有 kube-system 物件（例如 namespace 收集失敗）
            clients.push_state([collector.Collector(name)._record(self.now - ago * 60, "sync", "", "", "{}")])
        self.assertEqual(self.state(), ["new", "old"])

    def test_incident_mailed_under_the_old_name_is_not_mailed_again(self):
        lb = {"alertname": "PodCrashLooping", "namespace": "shop", "pod": "api-0", "severity": "critical"}
        i = main.Incidents(3600)
        i.record([{**lb, "cluster": "old"}])
        self.report("old", 20)
        self.report("other", 1, "uid-2")
        self.state()
        self.assertFalse(i.known({**lb, "cluster": "new"}))
        self.assertFalse(i.known({**lb, "cluster": "other"}))
        self.report("new", 1)
        self.state()
        self.assertTrue(i.known({**lb, "cluster": "new"}))           # 同一個叢集的新名稱
        self.assertFalse(i.known({**lb, "cluster": "other"}))        # 別的叢集仍然是另一件事

    def test_incident_is_matched_before_the_collector_is_renamed(self):
        lb = {"alertname": "PodCrashLooping", "namespace": "shop", "pod": "api-0", "severity": "critical"}
        i = main.Incidents(3600)
        i.record([{**lb, "cluster": "old"}])
        self.report("old", 1)                                        # 只改了 vmagent：metrics 已經是新名稱
        self.metrics = {"new": 1767225600, "other": 1769990400}
        self.state()
        self.assertTrue(i.known({**lb, "cluster": "new"}))
        self.assertFalse(i.known({**lb, "cluster": "other"}))

    def test_partial_rename_is_reported_as_a_name_mismatch(self):
        self.report("old", 1)
        self.metrics, self.own = {"new": 1767225600}, {"new"}        # 只改了 vmagent
        self.state()
        self.assertEqual(cluster.mismatches(), [("k8s-state-collector", "old", "new"), ("ai-agent", "lab", "new")])
        with cluster.use("new"), self.assertRaisesRegex(clients.QueryError, "用另一個名稱 old 送來的"):
            clients.k8s_state("pod")
        self.report("new", 0)                                        # 只改了 collector：metrics 還是舊名稱
        self.metrics, self.own = {"old": 1767225600}, {"old"}
        self.report("new", -4)
        with mock.patch.object(time, "time", return_value=self.now + 240):
            self.assertEqual(self.state(), ["new"])
            self.assertEqual(cluster.mismatches(), [("k8s-state-collector", "new", "old"), ("ai-agent", "lab", "old")])

    def test_no_mismatch_when_names_agree_or_clusters_differ(self):
        self.report("lab", 1)
        self.report("b", 1, "uid-2")
        self.metrics = {"lab": 1767225600, "b": 1769990400}
        self.state()
        self.assertEqual(cluster.mismatches(), [])
        self.metrics = {"lab": 1767225600, "c": 1769990400}          # b 沒有 metrics、c 沒有 collector，但 kube-system 的建立時間相同才算同一個
        self.report("b", 1, "uid-1")
        self.metrics = {"lab": 1767225600, "c": 1769990400}
        self.state()
        self.assertEqual(cluster.mismatches(), [])
        self.metrics = {"lab": 1767225600, "nostate": None}          # 只有 metrics、沒有裝 collector 的叢集
        self.state()
        self.assertEqual(cluster.mismatches(), [])

    def test_mismatch_metric_and_connection_check(self):
        with mock.patch.object(main, "mismatch", [("ai-agent", "lab", "new")]):
            self.assertEqual(main.mismatch_metrics(), ['ai_agent_cluster_name_mismatch{component="ai-agent", name="lab", metrics_name="new"} 1'])
        self.assertEqual(main.mismatch_metrics(), [])


class KernelLog(unittest.TestCase):
    def test_kmsg_record(self):
        level, when, msg = kmsg.parse(b"3,812,5000000,-;EXT4-fs error (device sdb1): bad \\x41 block\n SUBSYSTEM=block\n DEVICE=b8:17\n", 1000)
        self.assertEqual((level, when, msg), (3, 1005.0, "EXT4-fs error (device sdb1): bad A block"))
        self.assertEqual(kmsg.line(level, when, msg), "1970-01-01T00:16:45Z kernel err: EXT4-fs error (device sdb1): bad A block")
        self.assertEqual(kmsg.parse(b"12,1,0,-;user message", 0)[0], 4)      # facility 不影響等級
        self.assertEqual([kmsg.parse(x, 0) for x in (b"no separator", b"x,1,2;bad number")], [None, None])

    def test_node_queries_read_the_kernel_log(self):
        q = [x["query"] for x in collect.load_queries()["logs"]["node"]]
        self.assertTrue(q and all('container_name:="kernel-log"' in x and 'pod_name:~"^node-problem-detector-"' in x and '"$node"' in x for x in q))
        self.assertRegex(kmsg.line(4, 0, "x"), q[0].split("~")[-1].split('"')[1])


class SmtpTls(unittest.TestCase):
    """用真的 STARTTLS server 測試自簽憑證。"""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.crt, key = os.path.join(tmp.name, "ca.crt"), os.path.join(tmp.name, "key")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=smtp.test",
                        "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", key, "-out", cls.crt], check=True, capture_output=True)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cls.crt, key)
        cls.mails = mails = []

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                sock = self.request
                f = sock.makefile("rb")
                try:
                    sock.sendall(b"220 test\r\n")
                    while line := f.readline():
                        cmd = line.split()[0].upper()
                        if cmd == b"EHLO":
                            sock.sendall(b"250-test\r\n250-STARTTLS\r\n250 AUTH PLAIN\r\n")
                        elif cmd == b"STARTTLS":
                            sock.sendall(b"220 go\r\n")
                            sock = tls.wrap_socket(sock, server_side=True)
                            f = sock.makefile("rb")
                        elif cmd == b"AUTH":
                            sock.sendall(b"235 ok\r\n")
                        elif cmd == b"DATA":
                            sock.sendall(b"354 go\r\n")
                            mails.append(b"".join(iter(f.readline, b".\r\n")))
                            sock.sendall(b"250 ok\r\n")
                        elif cmd == b"QUIT":
                            sock.sendall(b"221 bye\r\n")
                            break
                        else:
                            sock.sendall(b"250 ok\r\n")
                except OSError:
                    pass    # client 不信任憑證時會直接斷線
                finally:
                    f.close()
                    sock.close()

        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cls.port = server.server_address[1]

    def send(self, host="127.0.0.1", ca="/nonexistent", skip=False):
        self.mails.clear()
        with mock.patch.multiple(notify.settings, SMTP_HOST=host, SMTP_PORT=self.port, SMTP_USER="a@example.com", SMTP_PASSWORD="x",
                                 MAIL_TO=["b@example.com"], SMTP_CA_FILE=ca, SMTP_TLS_SKIP_VERIFY=skip):
            notify.send("s", "t", "<p>t</p>")
        return len(self.mails)

    def test_private_certificate_is_rejected_by_default(self):
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.send()
        self.assertEqual(self.mails, [])

    def test_ca_file_is_trusted_but_host_must_match(self):
        self.assertEqual(self.send(ca=self.crt), 1)
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.send(host="localhost", ca=self.crt)

    def test_skip_verify(self):
        self.assertEqual(self.send(host="localhost", skip=True), 1)

    def test_invalid_ca_file_is_explained(self):
        with self.assertRaisesRegex(ValueError, "不是有效的 PEM 憑證"):
            self.send(ca=__file__)


if __name__ == "__main__":
    unittest.main()
