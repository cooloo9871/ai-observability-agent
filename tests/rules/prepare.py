"""Write what the rule tests need into a directory: the spec of the VMRule as rules.yaml, and every test file.

In a test file, `query: {kind: metrics.pod, title: ..., pod: ...}` under metricsql_expr_test becomes `expr:` with the
query of that title from config/queries.toml, its $variables filled from the other keys. Needs PyYAML.
"""
import glob
import os
import re
import sys
import tomllib

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def query(queries, kind, title, **values):
    items = queries
    for key in kind.split("."):
        items = items[key]
    return re.sub(r"\$([a-z_]+)", lambda m: values[m[1]], next(x["query"] for x in items if x["title"] == title))


def main(out):
    with open(os.path.join(ROOT, "alerting/vmrule-generic.yaml"), encoding="utf-8") as f:
        rules = yaml.safe_load(f)["spec"]
    with open(os.path.join(out, "rules.yaml"), "w", encoding="utf-8") as f:
        yaml.safe_dump(rules, f, allow_unicode=True, width=float("inf"))
    with open(os.path.join(ROOT, "config/queries.toml"), "rb") as f:
        queries = tomllib.load(f)
    for path in sorted(glob.glob(os.path.join(ROOT, "tests/rules/*.yaml"))):
        with open(path, encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        for test in doc["tests"]:
            for case in test.get("metricsql_expr_test", []):
                if "query" in case:
                    case["expr"] = query(queries, **case.pop("query"))
        with open(os.path.join(out, os.path.basename(path)), "w", encoding="utf-8") as f:
            yaml.safe_dump(doc, f, allow_unicode=True, width=float("inf"))


if __name__ == "__main__":
    main(sys.argv[1])
