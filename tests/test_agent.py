import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "agent"))
os.environ["QUERIES_FILE"] = os.path.join(ROOT, "config", "queries.toml")

import analyze  # noqa: E402
import check  # noqa: E402
import clients  # noqa: E402
import collect  # noqa: E402
import k8s  # noqa: E402
import main  # noqa: E402
import notify  # noqa: E402
from mask import mask  # noqa: E402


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

    def test_unsafe_label_is_dropped(self):
        kind, v = collect.target_of({"namespace": 'a"} or up{x="', "pod": "p"})
        self.assertNotIn("namespace", v)
        self.assertIsNone(collect.render('up{namespace="$namespace"}', v))

    def test_one_failed_query_does_not_stop_collection(self):
        with mock.patch.object(clients, "k8s_get", side_effect=clients.QueryError("down")), \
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
        with mock.patch.object(clients, "k8s_get", side_effect=lambda p, q=None: ev if p.endswith("events") else pvc):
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

    def test_unsupported_effort_is_dropped(self):
        with mock.patch.object(clients, "chat", side_effect=[reply(""), clients.QueryError("HTTP 400: reasoning_effort"), reply(GOOD)]) as chat, \
             mock.patch.object(analyze.time, "sleep"):
            self.assertEqual(analyze.analyze("t", [])[0]["summary"], "壞了")
        self.assertIsNone(chat.call_args_list[-1].args[-1])

    def test_rounds_are_limited(self):
        loop = reply(calls=[("get_events", '{"namespace":"a","name":"b"}')])
        with mock.patch.object(clients, "chat", return_value=loop) as chat, \
             mock.patch.object(clients, "k8s_get", return_value={"items": []}):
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
        with mock.patch.object(clients, "k8s_get", side_effect=get):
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
             mock.patch.object(clients, "k8s_get", side_effect=clients.QueryError("HTTP 404: x")):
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
        with mock.patch.object(clients, "k8s_get", side_effect=get), \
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
        with mock.patch.object(clients, "k8s_get", side_effect=clients.QueryError("HTTP 500: x")):
            self.assertFalse(collect.gone({"alertname": "X", "namespace": "a", "pod": "p"}))


class MainTest(unittest.TestCase):
    def setUp(self):
        main.known = main.Incidents(3600)
        main.patrol_known = main.Incidents(86400)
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
        self.assertEqual(sent, ["[嚴重] order-api 連不到 mysql"])
        later = [crash, alert(alertname="DeploymentReplicasUnavailable", severity="warning", namespace="shop", deployment="order-api"),
                 alert(alertname="StatefulSetReplicasNotReady", severity="warning", namespace="shop", statefulset="mysql"),
                 alert(alertname="LogErrorSpike", severity="warning", namespace="shop", container="order-api")]
        self.assertEqual(main.accept({"alerts": later}), 0)
        self.assertEqual(main.accept({"alerts": [alert(alertname="PodCrashLooping", namespace="shop", pod="order-api-gateway-7c75c64-abcde"),
                                                 alert(alertname="DeploymentReplicasUnavailable", namespace="other", deployment="order-api")]}), 2)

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
        self.assertIn("ALERT-CONTEXT", notify.render("t", "ALERT-CONTEXT", None, [])[0])

    def test_html_escaped(self):
        _, page = notify.render("t", "<script>", {"summary": "<b>", "solution": [{"step": "s", "command": "kubectl delete pod x"}, "x"]}, [])
        self.assertNotIn("<script>", page)


if __name__ == "__main__":
    unittest.main()
