import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "agent"))
os.environ["QUERIES_FILE"] = os.path.join(ROOT, "config", "queries.toml")

import analyze  # noqa: E402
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

    def test_rounds_are_limited(self):
        loop = reply(calls=[("get_events", '{"namespace":"a","name":"b"}')])
        with mock.patch.object(clients, "chat", return_value=loop) as chat, \
             mock.patch.object(clients, "k8s_get", return_value={"items": []}):
            with self.assertRaises(clients.QueryError):
                analyze.analyze("t", [])
        self.assertEqual(chat.call_count, analyze.settings.MAX_TOOL_ROUNDS + 2)


class MainTest(unittest.TestCase):
    def setUp(self):
        main.alert_dedupe = main.Dedupe(3600)
        while not main.jobs.empty():
            main.jobs.get_nowait()

    def test_groups_and_dedupes(self):
        p = {"alerts": [alert(alertname="A", namespace="n", pod="1"), alert(alertname="A", namespace="n", pod="2"),
                        alert(alertname="A", namespace="m", pod="3"), {**alert(alertname="B"), "status": "resolved"}]}
        self.assertEqual(main.accept(p), 2)
        self.assertEqual(main.accept(p), 0)

    def test_dedupe_expires(self):
        now = [0]
        d = main.Dedupe(10, lambda: now[0])
        self.assertTrue(d.first("k"))
        self.assertFalse(d.first("k"))
        now[0] = 11
        self.assertTrue(d.first("k"))

    def test_patrol_skips_what_is_already_alerting(self):
        alerts = [{"namespace": "a", "pod": "p-1"}, {"namespace": "a", "statefulset": "db"}, {"instance": "1:9100"}]
        self.assertTrue(main.covered({"namespace": "a", "pod": "p-1"}, alerts))
        self.assertTrue(main.covered({"namespace": "a", "pod": "db-0"}, alerts))
        self.assertTrue(main.covered({"instance": "1:9100"}, alerts))
        self.assertFalse(main.covered({"namespace": "b", "pod": "p-1"}, alerts))
        self.assertFalse(main.covered({"namespace": "a", "pod": "other-1"}, alerts))

    def test_llm_failure_still_sends_mail(self):
        with mock.patch.object(clients, "chat", side_effect=clients.QueryError("LLM down")), \
             mock.patch.object(analyze.time, "sleep"), \
             mock.patch.object(notify, "send") as send:
            self.assertTrue(main.report("[AI 分析] X", "X", "ctx", "task", [("Pod 狀態", "CrashLoop")]))
        subject, text, _ = send.call_args.args
        self.assertIn("分析失敗", subject)
        self.assertIn("CrashLoop", text)


class NotifyTest(unittest.TestCase):
    def test_flags_changing_commands(self):
        for cmd, ok in [("kubectl get pod -n a", True), ("kubectl -n a logs x --tail=5", True),
                        ("kubectl rollout status deploy/x", True), ("kubectl rollout restart deploy/x", False),
                        ("kubectl delete pod x", False), ("kubectl get pod; rm -rf /", False),
                        ("kubectl get po -o name | xargs kubectl delete", False)]:
            self.assertEqual(notify.is_read_only(cmd), ok, cmd)

    def test_html_escaped(self):
        _, page = notify.render("t", "<script>", {"summary": "<b>"}, [], [])
        self.assertNotIn("<script>", page)


if __name__ == "__main__":
    unittest.main()
