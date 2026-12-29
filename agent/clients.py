"""對外連線：VictoriaMetrics、VictoriaLogs、LLM。Kubernetes API 只有收集器和指令檢查（OpenAPI）會用到。"""
import calendar
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

import cluster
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


def _get(url, params, timeout=30, headers=None):
    return _open(urllib.request.Request(url + "?" + urllib.parse.urlencode(params), headers=headers or {}), timeout)


def query_metrics(promql):
    """即時查詢，回傳 [(labels, value)]。"""
    c, params = cluster.current(), {"query": promql}
    if c:   # 由伺服器強制套用，不論查詢怎麼寫都只會看到這個叢集
        params["extra_filters[]"] = '{cluster=~"%s|"}' % c.replace(".", "[.]") if c == settings.CLUSTER_NAME else '{cluster="%s"}' % c
    d = json.loads(_get(settings.VM_URL + "/api/v1/query", params))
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
    now, c = time.time(), cluster.current()
    params = {"query": logsql, "start": int(now - minutes * 60), "end": int(now) + 1, "limit": limit, "timeout": "25s"}
    if c:
        params["extra_filters"] = f'cluster:="{c}"' + (' or cluster:=""' if c == settings.CLUSTER_NAME else "")
    return _lines(_get(settings.VL_URL + "/select/logsql/query", params))


def _lines(body):
    return [json.loads(line) for line in body.splitlines() if line.strip()]


# ---------- K8s 狀態（由各叢集的 collector 送進 VictoriaLogs）----------
STATE_MAX_AGE = 600      # 超過這個時間沒更新，就不再相信這份狀態
_sync_cache = {"at": None, "data": {}}


def _tenant():
    return {"AccountID": "0", "ProjectID": settings.K8S_STATE_PROJECT}


def push_state(rows):
    req = urllib.request.Request(settings.VL_URL + "/insert/jsonline?_stream_fields=cluster,kind", method="POST",
                                 data="\n".join(json.dumps(r, ensure_ascii=False) for r in rows).encode(),
                                 headers={**_tenant(), "Content-Type": "application/stream+json"})
    _open(req, 30)


def _state_query(logsql, start):
    return _lines(_get(settings.VL_URL + "/select/logsql/query",
                       {"query": logsql, "start": int(start), "end": int(time.time()) + 300, "timeout": "25s"}, headers=_tenant()))


def k8s_sync(max_age=15):
    """{叢集: (最後更新時間, {kind: 上次完整收集的時間})}，包含一天內有回報過的叢集。"""
    if _sync_cache["at"] is None or time.monotonic() - _sync_cache["at"] > max_age:
        rows = _state_query('kind:="sync" | sort by (_time desc) partition by (cluster) limit 1', time.time() - 86400)
        _sync_cache["data"] = {r["cluster"]: (calendar.timegm(time.strptime(r["_time"][:19], "%Y-%m-%dT%H:%M:%S")), json.loads(r["_msg"])) for r in rows}
        _sync_cache["at"] = time.monotonic()
    return _sync_cache["data"]


def k8s_state(kind, namespace=None, name=None):
    """目前叢集中某種物件的最新狀態。資料不完整或太舊時拋出 QueryError，不會回傳空清單。"""
    c = cluster.current() if cluster.current() is not None else settings.CLUSTER_NAME
    if not c:
        raise QueryError("這個告警沒有標示叢集，無法查詢 K8s 狀態")
    seen, kinds = k8s_sync().get(c, (0, {}))
    if time.time() - seen > STATE_MAX_AGE:
        raise QueryError(f"叢集 {c} 沒有最新的 K8s 狀態（collector 沒有安裝或已停止）")
    if kind not in kinds:
        raise QueryError(f"叢集 {c} 最近一次收集 {kind} 失敗")
    q = f"cluster:={json.dumps(c)} kind:={json.dumps(kind)}"
    q += "".join(f" {k}:={json.dumps(str(v))}" for k, v in (("namespace", namespace), ("name", name)) if v)
    rows = _state_query(q + " | sort by (_time desc) partition by (namespace, name) limit 1", kinds[kind])
    return [json.loads(r["_msg"]) for r in rows if r.get("deleted") != "true"]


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


PING = [{"type": "function", "function": {"name": "ping", "description": "Check connectivity",
                                          "parameters": {"type": "object", "properties": {}}}}]


def llm_check():
    """用一個很小的請求確認 LLM 連得上、模型存在、會呼叫工具；不能用時拋出 QueryError。"""
    msg = chat([{"role": "user", "content": "Call the ping tool."}], PING, timeout=settings.LLM_CHECK_TIMEOUT)
    if not msg.get("tool_calls"):
        raise QueryError("模型沒有呼叫工具")
