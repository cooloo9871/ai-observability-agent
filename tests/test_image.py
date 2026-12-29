"""The connection check must be in the image, and every document must use it and agree on the version."""
import fnmatch
import os
import re
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = "agent/check_connections.py"
COMMAND = "kubectl -n monitoring exec deploy/ai-agent -- python /app/check_connections.py"
GUIDE = "docs/deploy/ai-observability-deploy.md"
MANIFESTS = ["deploy/deployment.yaml", "collector/collector.yaml", "node-problem-detector/node-problem-detector.yaml"]


def read(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


class ConnectionCheckTest(unittest.TestCase):
    def test_image_contains_the_script(self):
        self.assertIn("COPY agent/ /app/", read("Dockerfile"))
        included = False            # .dockerignore: the last matching line wins
        for line in read(".dockerignore").split():
            if fnmatch.fnmatch(SCRIPT, line.lstrip("!")):
                included = line.startswith("!")
        self.assertTrue(included, f".dockerignore excludes {SCRIPT}")

    def test_starts_without_network_and_reports_every_connection(self):
        closed = "http://127.0.0.1:1"
        env = {"PATH": os.environ["PATH"], "VM_URL": closed, "VL_URL": closed, "VMALERT_URL": closed, "LLM_URL": closed,
               "SMTP_HOST": "127.0.0.1", "SMTP_PORT": "1"}
        r = subprocess.run([sys.executable, os.path.join(ROOT, SCRIPT)], env=env, cwd="/", capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual([line.split(":")[0] for line in r.stdout.splitlines()],
                         ["FAIL  VictoriaMetrics", "FAIL  VictoriaLogs", "FAIL  Kubernetes state", "FAIL  LLM", "FAIL  SMTP"])

    def test_every_document_uses_the_command_in_the_image(self):
        paths = ["README.md", GUIDE, SCRIPT, "alerting/vmrule-generic.yaml", "tests/rules/ai-agent.yaml"]
        for path in paths:
            self.assertTrue(COMMAND in read(path), f"{path} does not show the command")
        tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True).stdout.split()
        for path in tracked:        # empty outside a git checkout
            if path.endswith((".md", ".yaml", ".py", ".sh")) and path != "tests/test_image.py" and os.path.isfile(os.path.join(ROOT, path)):
                for line in read(path).splitlines():
                    if "check_connections" in line:
                        self.assertRegex(line, r"(/app|agent)/check_connections\.py", f"{path} still uses the old location")


class VersionTest(unittest.TestCase):
    """The release step changes all of these together; the guide must never pin a different image than the manifests."""

    def test_manifests_and_guide_pin_one_version(self):
        found = {}
        for path in MANIFESTS + [GUIDE]:
            found[path] = set(re.findall(r"ai-observability-agent:([\w.]+)", read(path)))
        versions = set().union(*found.values())
        self.assertEqual(len(versions), 1, found)
        version = versions.pop()
        guide = read(GUIDE)
        self.assertEqual(set(re.findall(r"ai-observability-agent/(?:(?:blob|tree)/)?v(\d[\w.]*)/", guide)), {version})


if __name__ == "__main__":
    unittest.main()
