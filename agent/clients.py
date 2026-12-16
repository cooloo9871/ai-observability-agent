"""對外連線：VictoriaMetrics、VictoriaLogs、Kubernetes API、LLM。除了 LLM 之外全部只發 GET。"""
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

import settings

SA = "/var/run/secrets/kubernetes.io/serviceaccount/"


class QueryError(Exception):
    pass


def _open(req, timeout, context=None):
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise QueryError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:500]}") from None
    except (OSError, ValueError) as e:
        raise QueryError(f"{type(e).__name__}: {e}") from None


def _get(url, params, timeout=30):
    return _open(urllib.request.Request(url + "?" + urllib.parse.urlencode(params)), timeout)


def query_metrics(promql):
    """即時查詢，回傳 [(labels, value)]。"""
    d = json.loads(_get(settings.VM_URL + "/api/v1/query", {"query": promql}))
    if d["data"]["resultType"] == "scalar":
        return [({}, float(d["data"]["result"][1]))]
    return [(s["metric"], float(s["value"][1])) for s in d["data"]["result"]]


def alert_rule(name):
    """向 vmalert 查詢告警規則的內容，找不到回傳 None。"""
    for g in json.loads(_get(settings.VMALERT_URL + "/api/v1/rules", {}))["data"]["groups"]:
        for r in g.get("rules", []):
            if r.get("name") == name and r.get("type") == "alerting":
                return r
    return None


def query_logs(logsql, minutes=15, limit=50):
    """回傳 log 物件的 list。時間範圍用 start 參數限制，不受查詢內容影響。"""
    now = time.time()
    body = _get(settings.VL_URL + "/select/logsql/query",
                {"query": logsql, "start": int(now - minutes * 60), "end": int(now) + 1,
                 "limit": limit, "timeout": "25s"})
    return [json.loads(line) for line in body.splitlines() if line.strip()]


def k8s_get(path, params=None):
    with open(SA + "token") as f:
        token = f.read()
    url = "https://kubernetes.default.svc" + urllib.parse.quote(path)
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
    return json.loads(_open(req, 20, ssl.create_default_context(cafile=SA + "ca.crt")))


def chat(messages, tools=None, tool_choice=None, timeout=None, effort=None):
    body = {"model": settings.LLM_MODEL, "messages": messages, "stream": False, "temperature": 0.2,
            "max_tokens": settings.LLM_MAX_TOKENS}
    if tools:
        body["tools"] = tools
    if tool_choice:
        body["tool_choice"] = tool_choice
    if effort:
        body["reasoning_effort"] = effort
    req = urllib.request.Request(
        settings.LLM_URL + "/chat/completions", data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + settings.LLM_API_KEY,
                 "Content-Type": "application/json", "User-Agent": "ai-observability-agent"})
    raw = _open(req, timeout or settings.LLM_TIMEOUT)
    try:
        choice = json.loads(raw)["choices"][0]
        return {**choice["message"], "finish_reason": choice.get("finish_reason")}
    except (ValueError, KeyError, IndexError, TypeError):
        raise QueryError("LLM 回傳格式不正確: " + raw[:200]) from None
