"""The guide's list of events that send mail (appendix D) must match the rules and the patrol checks."""
import os
import re
import tomllib
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUIDE = "docs/deploy/ai-observability-deploy.md"
RULES = ["alerting/vmrule-generic.yaml", "alerting/vmrule-logs.yaml"]
APPENDIX = "\n# 附錄 D："


def read(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


def defined(text):
    """{alert name: (duration, severity)} for every `- alert:` in a rule file."""
    out = {}
    for chunk in text.split("- alert: ")[1:]:
        head = chunk.split("annotations:")[0]
        wait = re.search(r"^\s*for: (\d+)m$", head, re.M)
        out[head.split()[0]] = (f"{wait.group(1)} 分鐘" if wait else "立即", re.search(r"severity: (\w+)", head).group(1))
    return out


def rows(text):
    """The cells of every table row, header included."""
    return [[c.strip() for c in x.strip("|").split("|")] for x in text.splitlines() if x.startswith("| ")]


class AlertListTest(unittest.TestCase):
    def setUp(self):
        self.body, self.appendix = read(GUIDE).split(APPENDIX)

    def test_every_alert_is_listed_with_its_duration_and_severity(self):
        expected = defined(self.body)       # rules the guide itself tells the reader to create
        for path in RULES:
            expected.update(defined(read(path)))
        listed = {}
        for cells in rows(self.appendix):
            name = re.fullmatch(r"`([A-Z][A-Za-z0-9]+)`", cells[0])    # alert names have no underscore; settings do
            if name:
                self.assertNotIn(name.group(1), listed, "listed twice")
                listed[name.group(1)] = (cells[-2], cells[-1].strip("`"))
        self.maxDiff = None
        self.assertEqual(listed, expected)

    def test_every_patrol_check_is_listed(self):
        titles = {c["title"] for c in tomllib.loads(read("config/queries.toml"))["patrol"]}
        section = self.appendix.split("\n## D.2 ")[1].split("\n## ")[0]
        self.assertEqual({cells[0] for cells in rows(section) if cells[0] != "巡檢項目"}, titles)

    def test_counts_in_the_text_match(self):
        generic = defined(read(RULES[0]))
        own = sum(name.startswith("AIAgent") for name in generic)
        patrol = len(tomllib.loads(read("config/queries.toml"))["patrol"])
        self.assertIn(f"共 {len(generic) + patrol} 種：{len(generic) - own} 種一般告警、{patrol} 種巡檢、{own} 種平台自己的告警", self.appendix)


if __name__ == "__main__":
    unittest.main()
