#!/usr/bin/env python3
"""對實際環境執行所有告警規則與查詢範本，確認語法正確並顯示耗時。只查詢，不寫入。需要 PyYAML。

用法：VM_URL=http://... VL_URL=http://... python3 scripts/check_queries.py
"""
import json
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

import yaml

VM = os.environ["VM_URL"].rstrip("/") + "/api/v1/query"
VL = os.environ["VL_URL"].rstrip("/") + "/select/logsql/"
SAMPLE = {"namespace": "kube-system", "pod": "kube-apiserver-m1", "workload": "kube-apiserver",
          "container": "kube-apiserver", "service": "etcd-metrics", "node": "m1",
          "node_ip": "10.0.0.1", "persistentvolumeclaim": "none"}
failed = 0


def run(name, url, params, vector=True):
    global failed
    start = time.time()
    try:
        raw = urllib.request.urlopen(url + "?" + urllib.parse.urlencode(params), timeout=60).read().decode()
    except urllib.error.HTTPError as e:
        failed += 1
        print(f"FAIL {name}: {e.read().decode()[:300]}")
        return
    rows = json.loads(raw)["data"]["result"] if vector else raw.splitlines()
    sample = [(r["metric"], r["value"][1]) for r in rows[:3]] if vector else ""
    print(f"ok   {name}  {time.time() - start:.2f}s  {len(rows)} 筆 {sample}")


def main():
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    with open(os.path.join(root, "config/queries.toml"), "rb") as f:
        q = tomllib.load(f)

    def fill(s):
        return re.sub(r"\$([a-z_]+)", lambda m: SAMPLE[m[1]], s.replace("$ERRORS", q["errors"]))
    for path in ("alerting/vmrule-generic.yaml", "alerting/vmrule-logs.yaml"):
        with open(os.path.join(root, path)) as f:
            for g in yaml.safe_load(f)["spec"]["groups"]:
                for r in g["rules"]:
                    logs = g.get("type") == "vlogs"
                    run(f"規則 {r.get('alert') or r['record']}", VL + "stats_query" if logs else VM, {"query": r["expr"]})
    for kind, items in q["metrics"].items():
        for x in items:
            run(f"指標 {kind} {x['title']}", VM, {"query": fill(x["query"])})
    for kind, items in q["logs"].items():
        for x in items:
            run(f"log {kind} {x['title']}", VL + "query",
                {"query": fill(x["query"]), "start": int(time.time()) - 60 * x.get("minutes", 15), "limit": x.get("limit", 30)}, False)
    audit = q["audit"]
    run("audit 刪除紀錄", VL + "query", {"query": fill(audit["query"]), "start": int(time.time()) - 60 * audit["minutes"], "limit": audit["limit"]}, False)
    for x in q["patrol"]:
        run(f"巡檢 {x['title']}", VM, {"query": x["query"]})
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
