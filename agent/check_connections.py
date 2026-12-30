"""Check every connection the agent needs. Sends no mail and changes nothing.

Usage: kubectl -n monitoring exec deploy/ai-agent -- python /app/check_connections.py
"""
import os
import sys
import time

import clients
import cluster
import notify
import settings as s


def metrics():
    rows = clients.query_metrics("count(kube_pod_info)")
    assert rows, "connected, but there are no kube-state-metrics data"
    return f"{rows[0][1]:.0f} pods"


def logs():
    assert clients.query_logs("kubernetes.pod_namespace:*", 15, 1), "connected, but no Kubernetes logs in the last 15 minutes"
    return "receiving Kubernetes logs"


def kubernetes():
    sync, names = clients.k8s_sync(), cluster.known()
    wrong = [f"{who} uses CLUSTER_NAME={name}, but the VMAgent of the same cluster uses externalLabels.cluster={metrics}" for who, name, metrics in cluster.mismatches()]
    assert not wrong, "cluster name mismatch: " + "; ".join(wrong) + "; make them the same"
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
