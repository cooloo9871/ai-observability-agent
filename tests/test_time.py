"""Every time in an email is in the configured zone (Asia/Taipei by default), converted by code and not by the LLM.

The last part builds a complete alert email and a complete patrol email from fake data and a fake LLM.
`python3 tests/test_time.py sample` prints them.
"""
import calendar
import contextlib
import html
import json
import os
import re
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "agent"))
os.environ["CLUSTER_NAME"] = "lab"
os.environ["QUERIES_FILE"] = os.path.join(ROOT, "config", "queries.toml")

import analyze  # noqa: E402
import clients  # noqa: E402
import cluster  # noqa: E402
import collect  # noqa: E402
import k8s  # noqa: E402
import main  # noqa: E402
import notify  # noqa: E402
import tz  # noqa: E402
from incidents import Incidents  # noqa: E402

NOW = calendar.timegm((2026, 12, 29, 4, 5, 0))      # 2026-12-29 12:05:00 in Taiwan
# A time that still says it is UTC, or the ISO "T" form. "UTC+8" in the footer is the zone's name, not a UTC time.
UTC_LEFT = re.compile(r"\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?\s?(?:Z\b|UTC(?!\+)|GMT|\+00:?00)|\d{4}-\d{2}-\d{2}T\d{2}|(?:UTC|GMT)\s?\d{2}:\d{2}")


def fixed_now():
    return mock.patch("time.time", return_value=NOW)


def zone(name):
    return mock.patch.multiple(tz, ZONE=ZoneInfo(name)), mock.patch.object(tz.settings, "TIMEZONE", name)


class DataTest(unittest.TestCase):
    """What the code looked up: every time that says which zone it is in becomes local time."""

    def test_kubernetes_logs_and_audit_times(self):
        for raw, want in [
            ("created=2026-12-29T03:58:36Z", "created=2026-12-29 11:58:36"),
            ('{"creationTimestamp":"2026-12-29T03:58:36Z"}', '{"creationTimestamp":"2026-12-29 11:58:36"}'),
            ("2026-12-29T03:58:36.123456789Z api/app error", "2026-12-29 11:58:36.123 api/app error"),          # VictoriaLogs _time
            ("requestReceivedTimestamp=2026-12-29T03:58:36.100000Z", "requestReceivedTimestamp=2026-12-29 11:58:36.100"),   # audit log
            ("×3 最近 2026-12-29T03:58:36Z 最早 2026-12-29T03:50:00Z", "×3 最近 2026-12-29 11:58:36 最早 2026-12-29 11:50:00"),
            ("2026-12-28T17:30:00Z Warning BackOff", "2026-12-29 01:30:00 Warning BackOff"),                  # the date changes too
            ("2026-12-29 03:58:36.000 UTC", "2026-12-29 11:58:36.000"),                                       # PostgreSQL
            ("2026-12-29 03:58:36.5 +0000 UTC m=+1.5", "2026-12-29 11:58:36.5 m=+1.5"),                       # Go
            ("at 2026-12-29T03:58:36+00:00", "at 2026-12-29 11:58:36"),
            ("time:2026-12-29T03:58:36Z 時間：03:58:36Z", "time:2026-12-29 11:58:36 時間：11:58:36"),
        ]:
            self.assertEqual(tz.local(raw), want)

    def test_another_offset_is_converted_once_and_not_shifted_again(self):
        self.assertEqual(tz.local("2026-12-29T12:58:36+09:00"), "2026-12-29 11:58:36")
        self.assertEqual(tz.local("2026-12-29T11:58:36+08:00"), "2026-12-29 11:58:36")
        self.assertEqual(tz.local("2026-12-28T22:58:36-05:00"), "2026-12-29 11:58:36")
        self.assertEqual(tz.local("2026-12-29 11:58:36 +0800"), "2026-12-29 11:58:36")
        self.assertEqual(tz.local(tz.local("2026-12-29T03:58:36Z")), "2026-12-29 11:58:36")     # converting twice changes nothing

    def test_a_time_without_a_zone_is_left_alone(self):
        for raw in ["2026-12-29 03:58:36,001 ERROR boom", "2026-12-29T03:58:36 started", "I1229 03:58:36.123456 klog", "Dec 29 03:58:36 host",
                    "uptime 03:58:36", "1798516716", "11:58:36-12:00 之間", "2026-12-29 11:58:36-12:00 之間", "UTC+8 11:58"]:
            self.assertEqual(tz.local(raw), raw)

    def test_names_that_look_like_times_are_left_alone(self):
        for raw in ["Pod backup-2026-12-29t03-58-36z", "snapshot-20261229T035836Z", "job/report-2026-12-29T03:58:36Z", "image app:2026-12-29T03",
                    "file /var/log/2026-12-29T03:58:36Z.log", "run=2026-12-29T03.58.36Z", "00:11:22:33:44:55", "DEVICE=b8:17", "version 12:30:00Zeta"]:
            self.assertEqual(tz.local(raw), raw)

    def test_metric_values_that_are_unix_times(self):
        at = float(calendar.timegm((2026, 12, 29, 3, 40, 0)))
        text = collect.fmt_metrics([({"__name__": "kube_pod_created", "pod": "api"}, at), ({"__name__": "node_boot_time_seconds"}, at),
                                    ({"__name__": "container_memory_working_set_bytes", "pod": "api"}, at), ({"pod": "api"}, at)])
        self.assertEqual(text.count("（2026-12-29 11:40:00）"), 2)       # only the metrics whose value is a time
        self.assertIn("{pod=api} 1.79852e+09（2026-12-29 11:40:00）", text)

    def test_sorting_and_merging_still_use_the_original_times(self):
        rows = [{"_time": "2026-12-28T15:59:59Z", "_msg": "older"}, {"_time": "2026-12-28T16:00:01Z", "_msg": "newer"},
                {"_time": "2026-12-28T16:00:02Z", "_msg": "same 1"}, {"_time": "2026-12-28T16:00:03Z", "_msg": "same 2"}]
        self.assertEqual(tz.local(collect.fmt_logs(rows)).splitlines(),
                         ["×2 最近 2026-12-29 00:00:03 最早 2026-12-29 00:00:02 same 2", "2026-12-29 00:00:01 newer", "2026-12-28 23:59:59 older"])
        events = [{"metadata": {}, "lastTimestamp": t, "type": "Warning", "reason": r, "involvedObject": {"kind": "Pod", "name": "api"}}
                  for t, r in (("2026-12-28T15:59:59Z", "Old"), ("2026-12-28T16:00:01Z", "New"))]
        with mock.patch.object(k8s, "fetch", return_value=events):
            self.assertEqual([x.split()[3] for x in tz.local("\n".join(k8s.events("shop", ["api"]))).splitlines()], ["New", "Old"])

    def test_recently_exited_container_is_still_judged_in_utc(self):
        pod = {"status": {"phase": "Running", "containerStatuses": [{"ready": True, "lastState": {"terminated": {"finishedAt": "2026-12-29T04:00:00Z"}}}]}}
        with fixed_now(), mock.patch.object(k8s, "fetch", return_value=pod):
            self.assertTrue(main._broken_now({"namespace": "shop", "pod": "api"}))      # 5 minutes ago, not 8 hours and 5 minutes


class ProseTest(unittest.TestCase):
    """What the LLM wrote: any UTC left over is converted by code."""

    def test_the_sentence_from_the_v0_1_17_email(self):
        self.assertEqual(tz.prose("2026-12-29T03:58:36Z 到 03:58:37Z，kubernetes-admin 刪掉 Secret api-db"),
                         "2026-12-29 11:58:36 到 11:58:37，kubernetes-admin 刪掉 Secret api-db")

    def test_time_of_day_only(self):
        with fixed_now():
            for raw, want in [
                ("03:58:36Z 到 03:58:37Z 之間", "11:58:36 到 11:58:37 之間"),
                ("03:58:36Z-03:58:37Z", "11:58:36-11:58:37"),
                ("03:58Z 開始", "11:58 開始"),
                ("03:58:36 UTC", "11:58:36"), ("03:58:36（UTC）", "11:58:36"), ("03:58 (UTC) 開始", "11:58 開始"),
                ("UTC 03:58:36 開始", "11:58:36 開始"), ("UTC 時間 03:58", "11:58"),
                ("03:58:36.250Z", "11:58:36.250"),
                ("03:58:36Z 到 03:58:37", "11:58:36 到 11:58:37"), ("03:58:36 ~ 03:58:37Z", "11:58:36 ~ 11:58:37"),      # one end of a range unmarked
                ("11:58:36 重開，11:59:00 又掛", "11:58:36 重開，11:59:00 又掛"),                                        # already local
            ]:
                self.assertEqual(tz.prose(raw), want)

    def test_time_of_day_that_crosses_midnight_gets_its_date(self):
        with fixed_now():
            # with a date before it: the day is the one nearest to that date
            self.assertEqual(tz.prose("2026-12-28T17:58:36Z 到 17:58:37Z"), "2026-12-29 01:58:36 到 01:58:37")
            self.assertEqual(tz.prose("2026-12-28T15:59:58Z 到 16:00:03Z"), "2026-12-28 23:59:58 到 2026-12-29 00:00:03")
            self.assertEqual(tz.prose("2026-12-28T23:59:58Z 到 00:00:03Z"), "2026-12-29 07:59:58 到 08:00:03")
            self.assertEqual(tz.prose("2026-12-29T03:58:36Z 重開，前一晚 17:30:00Z 也發生過"), "2026-12-29 11:58:36 重開，前一晚 01:30:00 也發生過")
            # without one: the most recent moment with that time of day; the date is written because it differs from the UTC date
            self.assertEqual(tz.prose("17:58:36Z 到 17:58:37Z 被刪掉"), "2026-12-29 01:58:36 到 01:58:37 被刪掉")
            self.assertEqual(tz.prose("16:00:00Z"), "2026-12-29 00:00:00")
            self.assertEqual(tz.prose("15:59:59Z"), "23:59:59")

    def test_full_times(self):
        self.assertEqual(tz.prose("從 2026-12-29 03:58:36 UTC 開始"), "從 2026-12-29 11:58:36 開始")
        self.assertEqual(tz.prose("開始於2026-12-29T03:58Z"), "開始於2026-12-29 11:58")
        self.assertEqual(tz.prose("2026-12-29T12:58:36+09:00"), "2026-12-29 11:58:36")
        self.assertEqual(tz.prose("2026-12-29T11:58:36 重開"), "2026-12-29 11:58:36 重開")       # local time copied in ISO form
        self.assertEqual(tz.prose("Pod backup-2026-12-29t03-58-36z 和 job/report-2026-12-29T03:58:36Z"),
                         "Pod backup-2026-12-29t03-58-36z 和 job/report-2026-12-29T03:58:36Z")

    def test_local_time_wrongly_marked_as_utc_is_not_shifted(self):
        seen = "Pod api created=2026-12-29 11:40:00\n2026-12-29 11:58:36 Warning BackOff"     # what the LLM was shown, already local
        self.assertEqual(tz.prose("2026-12-29T11:58:36Z 重開", seen), "2026-12-29 11:58:36 重開")
        self.assertEqual(tz.prose("11:58:36Z 重開", seen), "11:58:36 重開")
        self.assertEqual(tz.prose("11:40:00Z 到 11:58:36Z", seen), "11:40:00 到 11:58:36")
        # the LLM converted to UTC by itself: the local form is in the data, so convert back
        self.assertEqual(tz.prose("2026-12-29T03:58:36Z 重開", seen), "2026-12-29 11:58:36 重開")
        self.assertEqual(tz.prose("03:40:00Z 建立", seen), "11:40:00 建立")
        # not in the data either way: trust the marker
        self.assertEqual(tz.prose("2026-12-29T02:00:00Z", seen), "2026-12-29 10:00:00")

    def test_commands_inside_a_sentence_keep_their_times(self):
        """They stay commands: the same moment, written with +08:00 where that is safe. They are not turned into "2026-12-29 11:58:36"."""
        for raw, want in [
            ("先看 `kubectl -n shop logs deploy/api --since-time=2026-12-29T03:58:36Z` 的輸出", "先看 `kubectl -n shop logs deploy/api --since-time=2026-12-29T11:58:36+08:00` 的輸出"),
            ("加上 --since-time=2026-12-29T03:58:36Z 再查", "加上 --since-time=2026-12-29T11:58:36+08:00 再查"),
            ("加上 --since-time 2026-12-29T03:58:36Z 再查", "加上 --since-time 2026-12-29T11:58:36+08:00 再查"),
            ("用 _time:[2026-12-29T03:50:00Z, 2026-12-29T04:00:00Z] 篩選", "用 _time:[2026-12-29T11:50:00+08:00, 2026-12-29T12:00:00+08:00] 篩選"),
            ("查 _time:>=2026-12-29T03:50:00Z 的 log", "查 _time:>=2026-12-29T11:50:00+08:00 的 log"), ("_time:5m 內", "_time:5m 內"),
            ("執行 curl -s http://vlsingle:9428/q --data-urlencode 'query=_time:[2026-12-29T03:50:00Z, 2026-12-29T04:00:00Z]' 看 03:58:36Z 前後",
             "執行 curl -s http://vlsingle:9428/q --data-urlencode 'query=_time:[2026-12-29T11:50:00+08:00, 2026-12-29T12:00:00+08:00]' 看 11:58:36 前後"),
            ("curl 'http://vmsingle:8428/api/v1/query?query=up&time=2026-12-29T03:58:36Z'", "curl 'http://vmsingle:8428/api/v1/query?query=up&time=2026-12-29T03:58:36Z'"),
            ("`--since-time=2026-12-29T03:58:36Z`，也就是 03:58:36Z 之後", "`--since-time=2026-12-29T11:58:36+08:00`，也就是 11:58:36 之後"),
        ]:
            self.assertEqual(tz.prose(raw), want)


def instants(text):
    """Every full time with a zone in the text, as UTC, to prove a rewrite still means the same moments."""
    found = re.findall(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|(?:\+|%2B|-)\d{2}:\d{2})", text)
    return [datetime.fromisoformat(x.replace("%2B", "+").replace("Z", "+00:00")).astimezone(timezone.utc) for x in found]


class QueryTest(unittest.TestCase):
    """Commands and queries: the moment they point at must not change."""

    def mail(self, raw, want, seen=None):
        got = tz.for_query(raw, seen, True)
        self.assertEqual(got, want)
        self.assertEqual(tz.for_query(got, seen, True), got)       # rewriting twice changes nothing
        if not seen and len(instants(raw)) == len(instants(got)):      # unless a zone was added or a wrong Z corrected
            self.assertEqual(instants(got), instants(raw))

    def test_utc_in_a_safe_place_becomes_local_time_with_its_offset(self):
        for raw, want in [
            ("kubectl -n shop logs deploy/api --since-time=2026-12-29T03:58:36Z", "kubectl -n shop logs deploy/api --since-time=2026-12-29T11:58:36+08:00"),
            ("kubectl logs api --since-time 2026-12-28T17:58:36.5Z --tail=50", "kubectl logs api --since-time 2026-12-29T01:58:36.5+08:00 --tail=50"),
            ("_time:[2026-12-29T03:50:00Z, 2026-12-29T04:00:00Z] error", "_time:[2026-12-29T11:50:00+08:00, 2026-12-29T12:00:00+08:00] error"),
            ("_time:>=2026-12-29T03:50Z error", "_time:>=2026-12-29T11:50+08:00 error"), ("_time:2026-12-29T03Z", "_time:2026-12-29T11+08:00"),
            ("curl -s http://vlsingle:9428/select/logsql/query --data-urlencode 'query=_time:[2026-12-29T03:50:00Z, 2026-12-29T04:00:00Z)' "
             "--data-urlencode 'start=2026-12-29T03:50:00Z'",
             "curl -s http://vlsingle:9428/select/logsql/query --data-urlencode 'query=_time:[2026-12-29T11:50:00+08:00, 2026-12-29T12:00:00+08:00)' "
             "--data-urlencode 'start=2026-12-29T11:50:00+08:00'"),
            ("curl -s http://vlsingle:9428/select/logsql/query \\\n  --data-urlencode 'query=_time:>=2026-12-29T03:50:00Z'",       # continued line
             "curl -s http://vlsingle:9428/select/logsql/query \\\n  --data-urlencode 'query=_time:>=2026-12-29T11:50:00+08:00'"),
        ]:
            self.mail(raw, want)

    def test_a_plus_would_become_a_space_in_a_url_or_in_d_so_z_stays(self):
        for raw in ["curl -s 'http://vmsingle:8428/api/v1/query?query=up&time=2026-12-29T03:58:36Z'",
                    "curl -s http://vlsingle:9428/select/logsql/query -d 'query=_time:[2026-12-29T03:50:00Z, 2026-12-29T04:00:00Z]'",
                    "curl -s 'http://vlsingle:9428/select/logsql/query?query=_time:[2026-12-29T03:50:00Z, 2026-12-29T04:00:00Z]'",
                    "curl -s http://vlsingle:9428/select/logsql/query --data 'start=2026-12-29T03:50:00Z'"]:
            self.mail(raw, raw)
        # no zone at all: it has to be added, written as %2B
        self.mail("curl -s 'http://vmsingle:8428/api/v1/query?query=up&time=2026-12-29T11:58:36'",
                  "curl -s 'http://vmsingle:8428/api/v1/query?query=up&time=2026-12-29T11:58:36%2B08:00'")
        self.mail("curl -s http://vlsingle:9428/select/logsql/query -d 'query=_time:[2026-12-29T11:50:00, 2026-12-29T04:00:00Z]'",
                  "curl -s http://vlsingle:9428/select/logsql/query -d 'query=_time:[2026-12-29T11:50:00%2B08:00, 2026-12-29T04:00:00Z]'")
        self.mail("""curl -s http://example.com/q -d '{"query":"_time:[2026-12-29T11:50:00, 2026-12-29T04:00:00Z]"}'""",       # JSON is not decoded
                  """curl -s http://example.com/q -d '{"query":"_time:[2026-12-29T11:50:00+08:00, 2026-12-29T04:00:00Z]"}'""")

    def test_other_places_are_left_alone(self):
        for raw in ["psql -c \"SELECT 1 -- recovery_target_time = '2026-12-29T03:58:36Z'\"",
                    """kubectl -n db patch cluster pg --type=merge -p '{"spec":{"bootstrap":{"recovery":{"recoveryTarget":{"targetTime":"2026-12-29T03:58:36Z"}}}}}'""",
                    "kubectl -n shop annotate deploy/api restarted-at=2026-12-29T03:58:36Z", "kubectl -n shop annotate deploy/api restarted-at=2026-12-29T11:58:36",
                    "kubectl -n shop get pod backup-2026-12-29t03-58-36z", "kubectl -n shop delete job report-20261229T035836Z",
                    "kubectl logs api --since-time=2026-12-29T12:58:36+09:00", "kubectl -n shop logs deploy/api --since=10m",
                    "kubectl logs api --since-time=$(date -u -d '10 minutes ago' +%Y-%m-%dT%H:%M:%SZ)", "kubectl logs api --since-time=\"$SINCE\" | grep \"it's\"",
                    "_time:5m offset 1h", "_time:2026-12-29Z", "_time:2026-12-29+05:30", 'max_over_time(up{job="api"}[1h] @ 1798516716)',
                    "journalctl --since '2026-12-29 03:58:36' -u kubelet", "start=2026-12-29T03:58:36Z"]:
            self.mail(raw, raw)

    def test_quotes_and_dollar_signs_survive(self):
        self.mail("""kubectl -n shop logs deploy/api --since-time="2026-12-29T03:58:36Z" | grep "$USER's" | awk '{print $1}'""",
                  """kubectl -n shop logs deploy/api --since-time="2026-12-29T11:58:36+08:00" | grep "$USER's" | awk '{print $1}'""")
        self.mail("""NS=shop; kubectl -n "$NS" logs deploy/api --since-time='2026-12-29T03:58:36Z' && echo "done $(date)" """,
                  """NS=shop; kubectl -n "$NS" logs deploy/api --since-time='2026-12-29T11:58:36+08:00' && echo "done $(date)" """)

    def test_a_time_without_a_zone_gets_the_local_offset(self):
        for raw, want in [
            ("kubectl logs api --since-time=2026-12-29T11:58:36", "kubectl logs api --since-time=2026-12-29T11:58:36+08:00"),
            ("kubectl logs api --since-time='2026-12-29 11:58:36'", "kubectl logs api --since-time='2026-12-29T11:58:36+08:00'"),
            ("_time:[2026-12-29T11:50:00, 2026-12-29T12:00:00] error", "_time:[2026-12-29T11:50:00+08:00, 2026-12-29T12:00:00+08:00] error"),
            ("_time:[2026-12-29 11:50:00, 2026-12-29 12:00:00)", "_time:[2026-12-29T11:50:00+08:00, 2026-12-29T12:00:00+08:00)"),
            ("_time:>=2026-12-29 11:50:00 error", "_time:>=2026-12-29T11:50:00+08:00 error"),
            ("_time:2026-12-29 error", "_time:2026-12-29+08:00 error"), ("_time:2026-12-29T11 error", "_time:2026-12-29T11+08:00 error"),
        ]:
            self.mail(raw, want)

    def test_local_time_wrongly_marked_as_utc_gets_the_local_offset(self):
        seen = "Pod api created=2026-12-29 11:40:00"
        self.mail("kubectl logs api --since-time=2026-12-29T11:40:00Z", "kubectl logs api --since-time=2026-12-29T11:40:00+08:00", seen)
        self.mail("kubectl logs api --since-time=2026-12-29T03:40:00Z", "kubectl logs api --since-time=2026-12-29T11:40:00+08:00", seen)
        self.mail("kubectl logs api --since-time=2026-12-29T02:00:00Z", "kubectl logs api --since-time=2026-12-29T10:00:00+08:00", seen)
        self.mail("curl -s 'http://vmsingle:8428/api/v1/query?query=up&time=2026-12-29T11:40:00Z'",
                  "curl -s 'http://vmsingle:8428/api/v1/query?query=up&time=2026-12-29T11:40:00%2B08:00'", seen)

    def test_tool_queries_only_get_a_missing_zone(self):
        """The query of a tool call is sent url-encoded by the agent. Only a time without a zone needs fixing."""
        for raw, want in [
            ("_time:[2026-12-29T11:50:00, 2026-12-29T12:00:00] error", "_time:[2026-12-29T11:50:00+08:00, 2026-12-29T12:00:00+08:00] error"),
            ("_time:[2026-12-29T11:50:00.5, 2026-12-29T04:00:00Z]", "_time:[2026-12-29T11:50:00.5+08:00, 2026-12-29T04:00:00Z]"),
            ("_time:>=2026-12-29T03:50:00Z error", "_time:>=2026-12-29T03:50:00Z error"), ("_time:5m error", "_time:5m error"),
            ('"2026-12-29T11:58:36" _time:1h', '"2026-12-29T11:58:36" _time:1h'),
        ]:
            self.assertEqual(tz.for_query(raw), want)
        self.assertEqual(tz.for_query("_time:>=2026-12-29T11:40:00Z", "created=2026-12-29 11:40:00"), "_time:>=2026-12-29T11:40:00+08:00")

    def test_the_range_the_llm_asked_for_is_the_range_that_is_queried(self):
        """The LLM saw 11:50 to 12:00 Taiwan time. VictoriaLogs must be asked for 03:50 to 04:00 UTC."""
        self.assertEqual([x.strftime("%H:%M") for x in instants(tz.for_query("_time:[2026-12-29T11:50:00, 2026-12-29T12:00:00]"))], ["03:50", "04:00"])


class ZoneTest(unittest.TestCase):
    def test_default_is_taiwan_and_needs_no_setting(self):
        env = {k: v for k, v in os.environ.items() if k not in ("TIMEZONE", "TZ")}
        code = "import tz; print(tz.settings.TIMEZONE, tz.label(), tz.local('2026-12-29T03:58:36Z'))"
        for extra in ({}, {"TIMEZONE": ""}, {"TZ": "America/New_York"}):      # the container's own TZ does not matter
            r = subprocess.run([sys.executable, "-c", code], env={**env, **extra}, cwd=os.path.join(ROOT, "agent"), capture_output=True, text=True)
            self.assertEqual(r.stdout.strip(), "Asia/Taipei 台灣時間（UTC+8） 2026-12-29 11:58:36", r.stderr)

    def test_another_zone_can_be_set(self):
        r = subprocess.run([sys.executable, "-c", "import tz; print(tz.label(), tz.local('2026-12-29T03:58:36Z'), tz.for_query('_time:2026-12-29T12'))"],
                           env={**os.environ, "TIMEZONE": "Asia/Kolkata"}, cwd=os.path.join(ROOT, "agent"), capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "Asia/Kolkata（UTC+5:30） 2026-12-29 09:28:36 _time:2026-12-29T12+05:30", r.stderr)

    def test_daylight_saving_uses_the_offset_of_that_day(self):
        a, b = zone("America/New_York")
        with a, b:
            self.assertEqual(tz.local("2026-07-01T12:00:00Z 2026-12-29T12:00:00Z"), "2026-07-01 08:00:00 2026-12-29 07:00:00")
            self.assertEqual(tz.for_query("--since-time=2026-07-01T08:00:00", mail=True), "--since-time=2026-07-01T08:00:00-04:00")
            self.assertEqual(tz.for_query("--since-time=2026-12-29T07:00:00Z", mail=True), "--since-time=2026-12-29T02:00:00-05:00")

    def test_unknown_zone_stops_the_agent_with_a_clear_message(self):
        r = subprocess.run([sys.executable, "-c", "import tz"], env={**os.environ, "TIMEZONE": "Taipei"}, cwd=os.path.join(ROOT, "agent"),
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("TIMEZONE 設定不正確", r.stderr)

    def test_taiwan_still_works_without_zone_data(self):
        with mock.patch.object(tz, "ZoneInfo", side_effect=KeyError("no tzdata")):
            z = tz.zone_of("Asia/Taipei")
        with mock.patch.object(tz, "ZONE", z):
            self.assertEqual(tz.local("2026-12-29T03:58:36Z"), "2026-12-29 11:58:36")
            self.assertEqual(tz.for_query("--since-time=2026-12-29T03:58:36Z", mail=True), "--since-time=2026-12-29T11:58:36+08:00")


# ---------- complete emails from fake data ----------
POD = "api-7d9f8b6c5d-x2x4z"
LABELS = {"app": "api"}
OBJECTS = {
    "namespace": [{"metadata": {"name": "shop", "creationTimestamp": "2026-12-01T00:00:00Z"}}],
    "pod": [{"metadata": {"name": POD, "namespace": "shop", "creationTimestamp": "2026-12-29T03:40:00Z", "labels": LABELS,
                          "ownerReferences": [{"kind": "ReplicaSet", "name": "api-7d9f8b6c5d"}]},
             "spec": {"nodeName": "w1", "containers": [{"name": "app", "image": "registry.example.com/api:1.4.2"}]},
             "status": {"phase": "Running", "containerStatuses": [{
                 "name": "app", "image": "registry.example.com/api:1.4.2", "ready": False, "restartCount": 6,
                 "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                 "lastState": {"terminated": {"reason": "Error", "exitCode": 1, "startedAt": "2026-12-29T03:58:36Z", "finishedAt": "2026-12-29T03:58:37Z"}}}]}}],
    "replicaset": [{"metadata": {"name": "api-7d9f8b6c5d", "namespace": "shop", "creationTimestamp": "2026-12-28T17:30:00Z", "labels": LABELS,
                                 "ownerReferences": [{"kind": "Deployment", "name": "api"}]},
                    "spec": {"replicas": 1, "template": {"spec": {"containers": [{"name": "app", "image": "registry.example.com/api:1.4.2"}]}}}}],
    "deployment": [{"metadata": {"name": "api", "namespace": "shop", "creationTimestamp": "2026-12-01T02:00:00Z", "labels": LABELS},
                    "spec": {"replicas": 1, "selector": {"matchLabels": LABELS},
                             "template": {"metadata": {"labels": LABELS}, "spec": {"containers": [{"name": "app", "image": "registry.example.com/api:1.4.2"}]}}},
                    "status": {"replicas": 1, "unavailableReplicas": 1,
                               "conditions": [{"type": "Available", "status": "False", "lastTransitionTime": "2026-12-29T03:58:40Z"}]}}],
    "event": [{"metadata": {"namespace": "shop"}, "lastTimestamp": t, "type": "Warning", "reason": r, "count": 1, "message": m,
               "involvedObject": {"kind": "Pod", "name": POD}} for t, r, m in (
        ("2026-12-29T03:58:37Z", "BackOff", "Back-off restarting failed container app"),
        ("2026-12-28T17:30:00Z", "Failed", "Error: secret \"api-db\" not found, see Job backup-2026-12-29t03-58-36z"))],
}
LOGS = [
    {"_time": "2026-12-29T03:58:36.123456789Z", "_msg": "2026-12-29 03:58:36,120 FATAL cannot read /etc/db/config.yaml: no such file",
     "level": "fatal", "kubernetes.pod_name": POD, "kubernetes.container_name": "app"},
    {"_time": "2026-12-29T03:58:35.900000000Z", "_msg": "audit", "kubernetes.pod_name": "kube-apiserver-m1", "kubernetes.container_name": "kube-apiserver",
     "verb": "delete", "user.username": "kubernetes-admin", "objectRef.resource": "secrets", "objectRef.name": "api-db",
     "requestReceivedTimestamp": "2026-12-29T03:58:35.800000Z", "stageTimestamp": "2026-12-29T03:58:35.900000Z"},
    {"_time": "2026-12-28T17:30:00Z", "_msg": "upstream said retry after 2026-12-29T02:30:00+09:00", "kubernetes.pod_name": POD,
     "kubernetes.container_name": "app"},
]
ALERT = {"status": "firing", "startsAt": "2026-12-29T03:59:00.000Z", "annotations": {"summary": "Pod 一直重啟", "description": "shop/api 持續重啟失敗"},
         "labels": {"alertname": "PodCrashLooping", "severity": "critical", "cluster": "lab", "namespace": "shop", "pod": POD, "container": "app"}}
COMMANDS = [     # (what the LLM wrote, what the email must show)
    ("kubectl -n shop rollout restart deploy/api", "kubectl -n shop rollout restart deploy/api"),
    ("kubectl -n shop logs deploy/api --since-time=2026-12-29T03:58:36Z", "kubectl -n shop logs deploy/api --since-time=2026-12-29T11:58:36+08:00"),   # UTC
    ("kubectl -n shop logs deploy/api --since-time=2026-12-29T11:58:36", "kubectl -n shop logs deploy/api --since-time=2026-12-29T11:58:36+08:00"),   # no zone
    ("kubectl -n shop logs deploy/api --since-time=2026-12-29T11:40:00Z", "kubectl -n shop logs deploy/api --since-time=2026-12-29T11:40:00+08:00"),  # local marked Z
]
VERIFY = "curl -s http://vlsingle:9428/select/logsql/query --data-urlencode 'query=_time:[2026-12-29T03:50:00Z, 2026-12-29T04:00:00Z] kubernetes.pod_namespace:=\"shop\"'"
VERIFY_SHOWN = VERIFY.replace("2026-12-29T03:50:00Z, 2026-12-29T04:00:00Z", "2026-12-29T11:50:00+08:00, 2026-12-29T12:00:00+08:00")
ANSWER = {
    "title": "kubernetes-admin 在 03:58Z 刪掉 Secret api-db，Deployment api 起不來", "needs_action": True, "confidence": "高",
    "summary": "namespace shop 的 Deployment api（container app）從 2026-12-29 03:58:36 UTC 開始 CrashLoopBackOff，服務中斷。",
    "root_cause": "2026-12-29T03:58:36Z 到 03:58:37Z，kubernetes-admin 刪掉了 Secret api-db，Pod " + POD + " 在 11:58:36 重開後讀不到密碼。"
                  "前一晚 17:30:00Z 也出現過一次同樣的錯誤。",
    "solution": [{"step": "把 Secret api-db 建回來後重開 Deployment api（可先用 --since-time=2026-12-29T03:58:36Z 看 03:58:36Z 之後的 log）", "command": COMMANDS[0][0]}]
                + [{"step": f"看重開後的 log（{i}）", "command": c} for i, (c, _) in enumerate(COMMANDS[1:], 1)],
    "verify": VERIFY, "evidence": ["audit log：2026-12-29T03:58:35.800000Z kubernetes-admin delete secrets/api-db"], "related": ["shop/api"],
}
TOOL_CALLS = [
    ("query_logs", {"query": '_time:[2026-12-29T11:50:00, 2026-12-29T12:00:00] objectRef.name:="api-db"', "minutes": 30}),      # copied from the data
    ("query_logs", {"query": '_time:>=2026-12-29T03:50:00Z kubernetes.pod_namespace:="shop"', "minutes": 30}),                  # converted by the LLM
    ("get_events", {"namespace": "shop", "name": "api"}),
    ("query_metrics", {"query": "kube_pod_created{namespace=\"shop\"}"}),
]


class Fake:
    """Everything outside the agent: VictoriaMetrics, VictoriaLogs, vmalert, the Kubernetes state, the LLM and SMTP."""

    def __init__(self, answer=ANSWER, llm_down=False):
        self.answer, self.llm_down, self.requests, self.shown, self.mails = answer, llm_down, [], [], []

    def get(self, url, params, timeout=30, headers=None):
        self.requests.append((url, dict(params)))
        if url.endswith("/api/v1/rules"):
            return json.dumps({"data": {"groups": [{"rules": [{"name": "PodCrashLooping", "type": "alerting", "duration": 120,
                                                              "query": "increase(kube_pod_container_status_restarts_total[10m]) >= 3"}]}]}})
        if url.endswith("/select/logsql/query"):
            return "\n".join(json.dumps(r) for r in LOGS)
        q = params["query"]
        if q.startswith("ALERTS"):
            return json.dumps({"data": {"resultType": "vector", "result": []}})
        metric = {"__name__": "kube_pod_created", "namespace": "shop", "pod": POD, "container": "app"}
        value = calendar.timegm((2026, 12, 29, 3, 40, 0)) if "kube_pod_created" in q and "time()" not in q else 6
        return json.dumps({"data": {"resultType": "vector", "result": [{"metric": metric, "value": [NOW, str(value)]}]}})

    def state(self, kind, namespace=None, name=None):
        return [o for o in OBJECTS.get(kind, []) if not name or o["metadata"].get("name") == name]

    def chat(self, messages, tools=None, tool_choice=None, timeout=None, effort=None):
        if self.llm_down:
            raise clients.QueryError("HTTP 503: LLM down")
        self.shown = [m["content"] for m in messages if m["role"] in ("system", "user", "tool")]
        if not any(m["role"] == "tool" for m in messages):
            return {"content": "", "tool_calls": [{"id": str(i), "function": {"name": n, "arguments": json.dumps(a)}} for i, (n, a) in enumerate(TOOL_CALLS)]}
        return {"content": json.dumps(self.answer, ensure_ascii=False)}

    @contextlib.contextmanager
    def running(self):
        with fixed_now(), mock.patch.object(clients, "_get", side_effect=self.get), mock.patch.object(clients, "k8s_state", side_effect=self.state), \
                mock.patch.object(clients, "chat", side_effect=self.chat), mock.patch.object(clients, "k8s_get", side_effect=clients.QueryError("no API")), \
                mock.patch.object(notify, "send", side_effect=lambda *a: self.mails.append(a)), mock.patch.object(main.time, "sleep"), \
                mock.patch.object(main, "known", Incidents(3600)), mock.patch.object(main, "patrol_known", Incidents(3600)), \
                mock.patch.dict(cluster._cache, {"at": float("inf"), "names": {"lab"}}):
            yield self

    def alert_mail(self):
        with self.running():
            main.handle([ALERT])
        return self.mails[-1]

    def patrol_mail(self):
        with self.running(), cluster.use("lab"):
            main._patrol("lab")
        return self.mails[-1]


def outside_commands(text):
    """The email without the commands to copy: whole lines, and the flag quoted inside a sentence. Those keep the ISO form, with +08:00."""
    keep = [x[1] for x in COMMANDS] + [VERIFY_SHOWN]
    return re.sub(r"--since-time=\S+", "", "\n".join(line for line in text.splitlines() if line not in keep))


class MailTest(unittest.TestCase):
    def check(self, fake, mail):
        subject, text, page = mail
        for part in (subject, outside_commands(text), outside_commands(html.unescape(re.sub(r"<[^>]+>", "\n", page)))):
            self.assertIsNone(UTC_LEFT.search(part), UTC_LEFT.search(part))
        self.assertIsNone(re.search(r"\d{2}:\d{2}(?:\.\d+)?Z", subject + text + page))      # commands included: no time ends in Z
        self.assertEqual(instants(text), [x.astimezone(timezone.utc) for x in instants(text)])
        self.assertEqual(text.count("信中的時間都是台灣時間（UTC+8）。"), 1)
        self.assertIn("台灣時間（UTC+8）", page)
        return subject, text

    def test_alert_mail(self):
        fake = Fake()
        subject, text = self.check(fake, fake.alert_mail())
        self.assertEqual(subject, "[嚴重][lab] kubernetes-admin 在 11:58 刪掉 Secret api-db，Deployment api 起不來")
        self.assertIn("從 2026-12-29 11:58:36 開始 CrashLoopBackOff", text)
        self.assertIn("2026-12-29 11:58:36 到 11:58:37，kubernetes-admin 刪掉了 Secret api-db，Pod " + POD + " 在 11:58:36 重開後讀不到密碼。"
                      "前一晚 01:30:00 也出現過一次同樣的錯誤。", text)
        self.assertIn("（可先用 --since-time=2026-12-29T11:58:36+08:00 看 11:58:36 之後的 log）", text)
        for written, shown in COMMANDS:
            self.assertIn("\n" + shown + "\n", text)
            self.assertEqual(instants(shown)[:1], instants(written.replace("11:58:36", "11:58:36+08:00").replace("11:40:00Z", "11:40:00+08:00"))[:1])
        self.assertIn("\n" + VERIFY_SHOWN + "\n", text)
        self.assertEqual(instants(VERIFY_SHOWN), instants(VERIFY))

    def test_the_llm_is_only_shown_local_times(self):
        fake = Fake()
        fake.alert_mail()
        shown = "\n".join(fake.shown)
        self.assertIsNone(UTC_LEFT.search(re.sub(r"--since-time=\S+|_time:\[[^\]]*\]|_time:>=\S+", "", shown)), UTC_LEFT.search(shown))     # the two examples in the prompt
        for want in ["現在台灣時間（UTC+8）：2026-12-29 12:05:00", "開始於 2026-12-29 11:59:00.000", "created=2026-12-29 11:40:00",
                     "startedAt=2026-12-29 11:58:36, finishedAt=2026-12-29 11:58:37", "建立於 2026-12-29 01:30:00",                # Pod, ReplicaSet
                     "2026-12-29 11:58:37 Warning BackOff", "2026-12-29 01:30:00 Warning Failed",                                # Events
                     "2026-12-29 11:58:36.123 " + POD, "requestReceivedTimestamp=2026-12-29 11:58:35.800",                        # log, audit log
                     "retry after 2026-12-29 01:30:00", "（2026-12-29 11:40:00）",                                                 # +09:00 in a log, metric
                     "2026-12-29 03:58:36,120 FATAL", "Job backup-2026-12-29t03-58-36z"]:                                        # no zone, a name: untouched
            self.assertIn(want, shown)

    def test_tool_calls_query_the_range_the_llm_meant(self):
        fake = Fake()
        fake.alert_mail()
        asked = [p for url, p in fake.requests if url.endswith("/select/logsql/query") and p["query"].startswith("_time:")]
        self.assertEqual([p["query"] for p in asked], ['_time:[2026-12-29T11:50:00+08:00, 2026-12-29T12:00:00+08:00] objectRef.name:="api-db"',
                                                       '_time:>=2026-12-29T03:50:00Z kubernetes.pod_namespace:="shop"'])
        self.assertEqual([(p["start"], p["end"]) for p in asked], [(NOW - 1800, NOW + 1)] * 2)       # "minutes" is still counted from now

    def test_mail_with_the_raw_data_when_the_llm_is_down(self):
        fake = Fake(llm_down=True)
        subject, text = self.check(fake, fake.alert_mail())
        self.assertTrue(subject.startswith("[嚴重][lab] AI 分析失敗"))
        for want in ["開始於 2026-12-29 11:59:00.000", "created=2026-12-29 11:40:00", "2026-12-29 11:58:37 Warning BackOff", "2026-12-29 11:58:36.123 " + POD]:
            self.assertIn(want, text)

    def test_patrol_mail(self):
        fake = Fake({**ANSWER, "title": "巡檢：Deployment api 從 03:58:36Z 起一直重開"})
        subject, text = self.check(fake, fake.patrol_mail())
        self.assertEqual(subject, "[巡檢][lab] 巡檢：Deployment api 從 11:58:36 起一直重開")
        self.assertIn("2026-12-29 11:58:36 到 11:58:37，kubernetes-admin 刪掉了", text)
        for _, shown in COMMANDS:
            self.assertIn("\n" + shown + "\n", text)
        self.assertIn("現在台灣時間（UTC+8）：2026-12-29 12:05:00", fake.shown[1])

    def test_prompt_tells_the_llm_the_zone(self):
        self.assertIn("換算成台灣時間（UTC+8）", analyze.system_prompt())
        self.assertIn("--since-time=2026-12-29T11:58:36+08:00", analyze.system_prompt())
        self.assertIn("補充說明：\nKNOWLEDGE", analyze.system_prompt("KNOWLEDGE"))


if __name__ == "__main__":
    if sys.argv[1:] == ["sample"]:
        for title, mail in (("告警信", Fake().alert_mail()), ("巡檢信", Fake({**ANSWER, "title": "巡檢：Deployment api 從 03:58:36Z 起一直重開"}).patrol_mail()),
                            ("AI 分析失敗時的信", Fake(llm_down=True).alert_mail())):
            print(f"===== {title} =====\nSubject: {mail[0]}\n\n{mail[1]}\n")
    else:
        unittest.main()
