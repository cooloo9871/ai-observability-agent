"""Check every connection the agent needs. Sends no mail and changes nothing.

Usage: kubectl -n monitoring exec -i deploy/ai-agent -- python - < scripts/check_connections.py
"""
import os
import sys
import time

sys.path.insert(0, "/app")
import clients  # noqa: E402
import cluster  # noqa: E402
import notify  # noqa: E402
import settings as s  # noqa: E402


def metrics():
    rows = clients.query_metrics("count(kube_pod_info)")
    assert rows, "connected, but there are no kube-state-metrics data"
    return f"{rows[0][1]:.0f} pods"


def logs():
    assert clients.query_logs("kubernetes.pod_namespace:*", 15, 1), "connected, but no Kubernetes logs in the last 15 minutes"
    return "receiving Kubernetes logs"


def kubernetes():
    sync, names = clients.k8s_sync(), cluster.known()
    old = [c for c in names if time.time() - sync.get(c, (0, {}))[0] > clients.STATE_MAX_AGE]
    assert not old, f"no recent state from {', '.join(sorted(old))}; check the k8s-state-collector in that cluster, and that CLUSTER_NAME matches the cluster label of its metrics"
    return "receiving state from " + ", ".join(sorted(names))


def llm():
    tool = [{"type": "function", "function": {"name": "ping", "description": "Check connectivity",
                                              "parameters": {"type": "object", "properties": {}}}}]
    msg = clients.chat([{"role": "user", "content": "Call the ping tool."}], tool)
    assert msg.get("tool_calls"), "connected, but the model did not call the tool; use a model that supports tool calling"
    return f"{s.LLM_MODEL} supports tool calling"


def smtp():
    with notify.login(timeout=20):
        pass
    if s.SMTP_TLS_SKIP_VERIFY:
        return "login succeeded (certificate not verified)"
    return "login succeeded" + (" (using ca.crt)" if os.path.exists(s.SMTP_CA_FILE) else "")


failed = False
for name, check in (("VictoriaMetrics", metrics), ("VictoriaLogs", logs), ("Kubernetes state", kubernetes), ("LLM", llm), ("SMTP", smtp)):
    try:
        print(f"OK    {name}: {check()}")
    except Exception as e:
        failed = True
        print(f"FAIL  {name}: {e or type(e).__name__}")
sys.exit(failed)
