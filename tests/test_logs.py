"""log 的內容不在 _msg 時，AI 也要看得到；資料沒看完時信裡要說明。log 的樣子取自真的 VLAgent 收到的 CloudNativePG log。"""
import json
import os
import sys
import time
import tomllib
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
import main  # noqa: E402
import notify  # noqa: E402
from mask import mask  # noqa: E402

K8S = {"kubernetes.container_name": "postgres", "kubernetes.pod_name": "pg-2", "kubernetes.pod_namespace": "db",
       "kubernetes.pod_labels.cnpg.io/cluster": "pg", "kubernetes.pod_node_name": "w1", "kubernetes.container_id": "containerd://abc"}
TIMELINE = "requested timeline 3 is not a child of this server's history"
DETAIL = ("Latest checkpoint is at 23/ED005670 on timeline 2, but in the history of the requested timeline, "
          "the server forked off from that timeline at 23/EC00E738.")


def record(i, severity, message, **kw):
    """VLAgent 把巢狀 JSON 攤平後的樣子：_msg 只有 record，外層 level 是 info。"""
    return {"_time": f"2026-01-01T00:{i // 60 % 60:02d}:{i % 60:02d}.{i:06d}Z", "_msg": "record", "_stream": "{}", "_stream_id": "x", **K8S,
            "level": "info", "logger": "postgres", "logging_pod": "pg-2", "output_stream": "stderr", "record.backend_type": "startup",
            "record.error_severity": severity, "record.log_time": "2026-01-01 00:00:00.000 UTC", "record.message": message,
            "record.process_id": str(30 + i % 9), "record.query_id": "0", "record.session_id": f"6b33{i:04x}.25", "record.session_line_num": "3",
            "record.session_start_time": "2026-01-01 00:00:00 UTC", "record.sql_state_code": "XX000", "record.transaction_id": "0",
            **{"record." + k: v for k, v in kw.items()}}


def manager(i, msg, level="info", **kw):
    return {"_time": f"2026-01-01T00:{i // 60 % 60:02d}:{i % 60:02d}.{i:06d}Z", "_msg": msg, **K8S, "level": level, "logger": "instance-manager",
            "logging_pod": "pg-2", "output_stream": "stderr", "reconcileID": f"{i:08x}-c121-49a5-a433-bd697f54c175", **kw}


def one_day():
    """實際環境一天的比例：關鍵的 timeline 52 筆、無關緊要的 starting up 173 筆、instance-manager 的 info 約 4300 筆。"""
    rows = [record(i, "FATAL", TIMELINE, detail=DETAIL) for i in range(52)]
    rows += [record(i, "FATAL", "the database system is starting up", connection_from="[local]", database_name="postgres") for i in range(173)]
    rows += [manager(i, "PostgreSQL process exited with errors", "error", error="exit status 1", stacktrace="a.go:1\nb.go:2") for i in range(52)]
    noise = ["Instance is still down, will retry in 1 second", "Starting workers", "All workers finished", "Webserver exited",
             "pg_control version number:            1700\n" + "Latest checkpoint location:           23/ED005670\n" * 60]
    return rows + [manager(i, noise[i % len(noise)]) for i in range(4300)]


def errors_only(rows):
    return [r for r in rows if r["level"] == "error" or r.get("record.error_severity") in ("FATAL", "PANIC", "ERROR")]


class LogFormat(unittest.TestCase):
    def test_message_outside_msg_is_shown_in_full(self):
        """舊的寫法把其他欄位照字母排好後只留 300 字元，detail 一長，message 就被切掉。"""
        text = collect.fmt_logs([record(1, "FATAL", TIMELINE, detail=DETAIL)])
        self.assertIn(TIMELINE, text)
        self.assertIn(DETAIL, text)
        self.assertIn("record.error_severity=FATAL", text)
        self.assertIn("pg-2/postgres", text)

    def test_key_error_survives_a_day_of_noise(self):
        rows = sorted(errors_only(one_day()), key=lambda r: r["_time"], reverse=True)[:1000]
        text = collect.fmt_logs(rows, order="count", fetch_limit=1000)
        self.assertLessEqual(len(text), 9500)
        line = next(x for x in text.splitlines() if TIMELINE in x)
        self.assertTrue(line.startswith("×52 "), line[:60])
        self.assertIn(DETAIL, line)
        self.assertIn("×173 ", text)
        self.assertNotIn(collect.NOTE_MARK, text)

    def test_same_content_is_merged_even_when_ids_differ(self):
        rows = [manager(i, "Instance is still down, will retry in 1 second") for i in range(300)] + [record(301, "FATAL", TIMELINE, detail=DETAIL)]
        text = collect.fmt_logs(sorted(rows, key=lambda r: r["_time"], reverse=True))
        self.assertEqual(len(text.splitlines()), 2, text)
        self.assertIn("×300 ", text)
        self.assertIn(TIMELINE, text)

    def test_says_so_when_logs_are_left_out(self):
        rows = [manager(i, f"step {chr(97 + i % 26)}{chr(97 + i // 26)} finished with a fairly long explanation of what happened " * 3) for i in range(400)]
        text = collect.fmt_logs(rows, limit=3000, fetch_limit=400)
        self.assertLessEqual(len(text), 3200)
        self.assertRegex(text, r"※ 內容太長，還有 \d+ 種 log 沒有列出")
        self.assertIn("※ 這段時間的 log 超過 400 筆，只看了最新的 400 筆", text)
        self.assertNotIn("※", collect.fmt_logs(rows[:3], fetch_limit=400))

    def test_other_formats(self):
        ecs = {"_time": "t", "_msg": "Application run failed", **K8S, "log.level": "ERROR",
               "error.message": "Could not resolve placeholder 'PAYMENT_API_URL' in value \"${PAYMENT_API_URL}\"", "error.stack_trace": "x\n" * 500}
        pino = {"_time": "t", "_msg": "write failed", **K8S, "level": "50", "err.message": "ENOSPC: no space left on device, write", "err.code": "ENOSPC"}
        text = collect.fmt_logs([ecs, pino, {"_msg": "plain text line", "n": "4"}])
        for want in ("Could not resolve placeholder 'PAYMENT_API_URL'", "log.level=ERROR", "ENOSPC: no space left on device", "err.code=ENOSPC", "plain text line n=4"):
            self.assertIn(want, text)
        self.assertLess(len(text), 1500)
        self.assertEqual(collect.fmt_logs([]), "（無資料）")

    def test_secret_fields_are_not_sent(self):
        row = {"_time": "t", "_msg": "connect failed", "db.password": "correct horse battery", "auth_token": "abc def",
               "dsn": "postgres://app:hunter2@db:5432/x", "user": "app"}
        text = mask(collect.fmt_logs([row]))
        for secret in ("correct", "horse", "battery", "abc", "def", "hunter2"):
            self.assertNotIn(secret, text)
        self.assertIn("user=app", text)


class Queries(unittest.TestCase):
    def setUp(self):
        with open(os.environ["QUERIES_FILE"], "rb") as f:
            self.q = tomllib.load(f)

    def test_errors_look_at_every_field(self):
        self.assertIn('*:~"(?i)^(error|err|fatal|critical|panic|severe)$"', self.q["errors"])

    def test_log_types_are_not_counted_by_msg_alone(self):
        """stats by (_msg) 會把訊息在其他欄位的 log 全部算成同一種。"""
        for kind, items in self.q["logs"].items():
            for x in items:
                self.assertNotIn("stats by (_msg)", x["query"], x["title"])
                self.assertNotRegex(x["query"], r"stats by \([^)]*_msg", x["title"])
                if "order" in x:
                    self.assertIn(x["order"], ("count", "time"))
                    self.assertIn(f"limit {x['limit']}", x["query"], x["title"])

    def test_collect_passes_options_and_budget(self):
        seen = []

        def logs(q, minutes, limit):
            seen.append((minutes, limit))
            return [record(i, "FATAL", TIMELINE, detail=DETAIL) for i in range(limit)]
        with mock.patch.object(clients, "query_logs", side_effect=logs), mock.patch.object(clients, "query_metrics", return_value=[]), \
                mock.patch.object(clients, "k8s_state", side_effect=clients.QueryError("x")):
            _, out = collect.collect({"labels": {"namespace": "db", "pod": "pg-2"}}, self.q, 4500)
        logs_out = [x for t, x in out if t.startswith("Log｜")]
        self.assertEqual(seen, [(60, 1000), (60, 400)])
        self.assertTrue(all(TIMELINE in x for x in logs_out), logs_out)
        self.assertEqual(["只看了最新的 1000 筆" in x for x in logs_out], [True, False])


def alert(ns, pod):
    return {"status": "firing", "labels": {"alertname": "PodCrashLooping", "namespace": ns, "pod": pod, "cluster": "lab"}}


class Mail(unittest.TestCase):
    def test_mail_says_what_was_not_read(self):
        part = [("Log｜最後 400 筆 log", "a\n※ 這段時間的 log 超過 400 筆，只看了最新的 400 筆")]
        with mock.patch.object(collect, "collect", return_value=("pod", part)), mock.patch.object(main, "place_sections", return_value=[]), \
                mock.patch.object(collect, "rule_section", return_value=""), cluster.use("lab"):
            _, _, sections = main.prepare([alert("db", f"p{i}-0") for i in range(6)])
        note = dict(sections)[notify.NOTE]
        self.assertIn("只看了最新的 400 筆", note)
        self.assertIn("這 2 個只看了告警內容", note)
        text, _ = notify.render("t", "c", {"summary": "s", "solution": []}, sections)
        self.assertIn("AI 沒有看完所有資料", text)
        with mock.patch.object(collect, "collect", return_value=("pod", [("Log｜x", "a")])), mock.patch.object(main, "place_sections", return_value=[]), \
                mock.patch.object(collect, "rule_section", return_value=""), cluster.use("lab"):
            self.assertNotIn(notify.NOTE, dict(main.prepare([alert("db", "p-0")])[2]))

    def test_destroying_data_is_marked(self):
        sol = [{"step": "重建 replica", "command": "kubectl -n db delete pvc pg-2"}, {"step": "砍 Pod", "command": "kubectl -n db delete pod pg-2"},
               {"step": "看", "command": "kubectl -n db get pod"}]
        text, _ = notify.render("t", "c", {"summary": "s", "solution": sol}, [])
        self.assertEqual(text.count("# 會永久刪除資料"), 1)
        self.assertEqual(text.count("# 會變更環境"), 1)

    def test_long_data_is_cut_visibly(self):
        seen = []

        def chat(messages, *a, **kw):
            seen.append(messages[1]["content"])
            return {"content": json.dumps({"summary": "s", "solution": []})}
        with mock.patch.object(clients, "chat", side_effect=chat):
            analyze.analyze("task", [("a", "log line\n" * (analyze.BODY_LIMIT // 9 + 10))])
        self.assertIn("※ 資料太長", seen[0][-60:])


class Guess(unittest.TestCase):
    def run_llm(self, answers):
        sent = []

        def chat(messages, *a, **kw):
            sent.append(messages[-1]["content"])
            return {"content": json.dumps(answers[min(len(sent), len(answers)) - 1], ensure_ascii=False)}
        with mock.patch.object(clients, "chat", side_effect=chat), mock.patch.object(analyze.check, "check_solution", return_value=[]):
            result, steps = analyze.analyze("task", [])
        return result, sent

    def test_unknown_cause_must_not_change_things(self):
        guess = {"summary": "s", "confidence": "低", "solution": [{"step": "砍掉重建", "command": "kubectl -n db delete pod pg-2"}]}
        look = {"summary": "s", "confidence": "低", "solution": [{"step": "看前一次的 log", "command": "kubectl -n db logs pg-2 --previous"}]}
        result, sent = self.run_llm([guess, look])
        self.assertEqual(result, look)
        self.assertIn("原因還不確定", sent[1])
        result, _ = self.run_llm([guess])          # 退回後還是不改：信裡標示出來
        text, _ = notify.render("t", "c", result, [])
        self.assertIn("這個動作只是猜測", text)

    def test_confident_fix_is_left_alone(self):
        fix = {"summary": "s", "confidence": "高", "solution": [{"step": "重建", "command": "kubectl -n db delete pvc pg-2"}]}
        result, sent = self.run_llm([fix])
        self.assertEqual(len(sent), 1)
        self.assertNotIn("check", result["solution"][0])


class Patrol(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(cluster._cache, {"at": float("inf"), "names": {"lab"}})
        p.start()
        self.addCleanup(p.stop)

    def test_each_namespace_is_analysed_on_its_own(self):
        """控制面短暫中斷讓一堆 Pod 重啟時，另一個 namespace 真正壞掉的 Pod 要有自己的分析。"""
        rows = [({"namespace": "kube-system", "pod": f"kube-{i}", "container": "c"}, 1.0) for i in range(14)]
        rows += [({"namespace": "cnpg-system", "pod": "op-0", "container": "c"}, 1.0), ({"namespace": "db", "pod": "pg-2", "container": "postgres"}, 12.0)]
        tasks = []

        def report(title, level, context, task, sections, still_needed=None):
            tasks.append((context, task))
            return True, {"needs_action": True}
        with mock.patch.object(clients, "query_metrics", side_effect=lambda q: rows if "restarts_total" in q else []), \
                mock.patch.object(main, "alerting_now", return_value=[]), mock.patch.object(collect, "gone", return_value=False), \
                mock.patch.object(collect, "collect", return_value=("pod", [])), mock.patch.object(main, "place_sections", return_value=[]), \
                mock.patch.object(main, "report", side_effect=report), mock.patch.object(main, "_broken_now", side_effect=lambda lb: lb["pod"] == "pg-2"), \
                mock.patch.object(main, "known", main.Incidents(60)), mock.patch.object(main, "patrol_known", main.Incidents(60)):
            self.assertEqual(main._patrol("lab"), 16)
        self.assertEqual(len(tasks), 2)          # 還壞著的 pg-2 一組；已經恢復的 15 個不分 namespace 合成一組
        db, rest = tasks
        self.assertIn("pg-2", db[0])
        self.assertNotIn("kube-", db[0])
        self.assertIn("只當背景", db[1])
        self.assertIn("kube-0", db[1])
        self.assertIn("op-0", rest[0])
        self.assertIn("現在都已經恢復正常", rest[1])
        self.assertNotIn("現在都已經恢復正常", db[1])

    def test_pod_state_decides_whether_it_is_still_broken(self):
        def ended(seconds_ago):
            at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds_ago))
            return {"status": {"phase": "Running", "containerStatuses": [{"ready": True, "lastState": {"terminated": {"exitCode": 1, "finishedAt": at}}}]}}
        pods = {"ok-0": {"status": {"phase": "Running", "containerStatuses": [{"ready": True, "lastState": {}}]}},
                "bad-0": {"status": {"phase": "Running", "containerStatuses": [{"ready": False}]}},
                "looping-0": ended(60), "blip-0": ended(1800)}

        def fetch(kind, ns, name):
            if name not in pods:
                raise clients.QueryError("down")
            return pods[name]
        with mock.patch.object(main.k8s, "fetch", side_effect=fetch):
            self.assertFalse(main._broken_now({"namespace": "a", "pod": "ok-0"}))
            self.assertTrue(main._broken_now({"namespace": "a", "pod": "bad-0"}))
            self.assertTrue(main._broken_now({"namespace": "a", "pod": "looping-0"}))      # 兩次退出之間是 Ready，仍然算壞著
            self.assertFalse(main._broken_now({"namespace": "a", "pod": "blip-0"}))        # 半小時前重啟過一次，之後都正常
            self.assertTrue(main._broken_now({"namespace": "a", "pod": "unknown-0"}))      # 查不到就當作還有問題
            self.assertTrue(main._broken_now({"instance": "10.0.0.1:9100"}))

    def test_many_namespaces_do_not_mean_many_analyses(self):
        rows = [({"namespace": f"ns{i:02d}", "pod": "p-0", "container": "c"}, 1.0) for i in range(18)]
        calls = []
        with mock.patch.object(clients, "query_metrics", side_effect=lambda q: rows if "restarts_total" in q else []), \
                mock.patch.object(main, "alerting_now", return_value=[]), mock.patch.object(collect, "gone", return_value=False), \
                mock.patch.object(collect, "collect", return_value=("pod", [])), mock.patch.object(main, "place_sections", return_value=[]), \
                mock.patch.object(main, "report", side_effect=lambda *a, **k: calls.append(a) or (True, None)), mock.patch.object(main, "_broken_now", return_value=True), \
                mock.patch.object(main, "known", main.Incidents(60)), mock.patch.object(main, "patrol_known", main.Incidents(60)):
            main._patrol("lab")
        self.assertEqual(len(calls), main.PATROL_GROUPS - 1)
        self.assertEqual(sum(c[2].count("ns") for c in calls), 18)


if __name__ == "__main__":
    unittest.main()
