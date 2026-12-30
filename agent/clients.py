"""對外連線：VictoriaMetrics、VictoriaLogs、LLM。Kubernetes API 只有收集器和指令檢查（OpenAPI）會用到。"""
import calendar
import json
import logging
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

import cluster
import settings

log = logging.getLogger("agent")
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


def alert_rules():
    """vmalert 目前載入的所有規則：[(群組, 規則)]。群組帶有 file（規則檔的路徑）和 name。"""
    groups = json.loads(_get(settings.VMALERT_URL + "/api/v1/rules", {}))["data"]["groups"]
    return [(g, r) for g in groups for r in g.get("rules", [])]


def alert_rule(name):
    """向 vmalert 查詢告警規則的內容，找不到回傳 None。"""
    for _, r in alert_rules():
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
RENAME_GAP = 180         # 同一個叢集的新名稱比舊名稱晚這麼久還在回報，才確定舊名稱已經不用了
_sync_cache = {"at": None, "data": {}, "all": {}, "ids": {}, "renamed": {}}   # all 包含已經改名的舊名稱，data 不包含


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


def _epoch(text):
    return calendar.timegm(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S"))


def _identities():
    """{叢集名稱: (kube-system namespace 的 UID, 它的建立時間)}。UID 從叢集建立到刪除都不變，改名也不會變。

    讀的是 collector 本來就會送的 namespace 物件，所以任何版本的 collector、升級前寫入的資料都適用。
    collector 每 30 分鐘重送一次全部物件，所以多往前查一點。"""
    out = {}
    for r in _state_query('kind:="namespace" name:="kube-system" | sort by (_time desc) partition by (cluster) limit 1', time.time() - 90000):
        try:
            md = json.loads(r["_msg"])["metadata"]
            out[r["cluster"]] = (md["uid"], _epoch(md["creationTimestamp"]))
        except (ValueError, KeyError, TypeError):
            continue
    return out


def successor(name, gap=0):
    """同一個叢集（kube-system 的 UID 相同）比 name 晚回報超過 gap 秒的名稱，也就是它改名後的名稱；沒有就回傳 None。

    要有另一個名稱接手才算改名，所以叢集真的失聯時（沒有名稱在回報）一定還是會告警。"""
    sync, ids = _sync_cache["all"], _sync_cache["ids"]
    uid = ids.get(name, ("",))[0]
    new = max((c for c in sync if c != name and uid and ids.get(c, ("",))[0] == uid), key=lambda c: sync[c][0], default=None)
    return new if new and name in sync and sync[new][0] - sync[name][0] > gap else None


def k8s_sync(max_age=15):
    """{叢集: (最後更新時間, {kind: 上次完整收集的時間})}，包含一天內有回報過的叢集；已經改名的舊名稱不算。"""
    if _sync_cache["at"] is None or time.monotonic() - _sync_cache["at"] > max_age:
        rows = _state_query('kind:="sync" | sort by (_time desc) partition by (cluster) limit 1', time.time() - 86400)
        data, before = {r["cluster"]: (_epoch(r["_time"]), json.loads(r["_msg"])) for r in rows}, _sync_cache["renamed"]
        try:
            ids = _identities()
        except QueryError as e:   # 認不出改名時，舊名稱照常當成停止回報的叢集，不會漏掉真的失聯
            log.warning("查詢叢集身分失敗: %s", e)
            ids = {}
        _sync_cache.update(all=data, ids=ids)
        # 相差不到 RENAME_GAP 可能是同一個叢集裡有兩個 collector 同時在跑，先不判斷
        old = {c: successor(c, RENAME_GAP) for c in data if successor(c, RENAME_GAP)}
        for o, n in old.items():
            if before.get(o) != n:
                log.info("叢集 %s 已改名為 %s（kube-system 的 UID 相同），舊名稱不再當成失聯的叢集", o, n)
        _sync_cache.update(data={c: v for c, v in data.items() if c not in old}, renamed=old, at=time.monotonic())
    return _sync_cache["data"]


def k8s_ids():
    """最近一次 k8s_sync 讀到的 {叢集名稱: (UID, 建立時間)}，包含已經改名的舊名稱。"""
    return _sync_cache["ids"]


def _fresh_state(kind):
    """(叢集名稱, 這種物件上次完整收集的時間)。資料不完整或太舊時拋出 QueryError。"""
    c = cluster.current() if cluster.current() is not None else settings.CLUSTER_NAME
    if not c:
        raise QueryError("這個告警沒有標示叢集，無法查詢 K8s 狀態")
    seen, kinds = k8s_sync().get(c, (0, {}))
    if time.time() - seen > STATE_MAX_AGE:
        other = [n for who, n, m in cluster.mismatches() if m == c and who == "k8s-state-collector"]
        if other:
            raise QueryError(f"叢集 {c} 的 K8s 狀態是用另一個名稱 {other[0]} 送來的："
                             "k8s-state-collector 的 CLUSTER_NAME 和 vmagent 的 externalLabels.cluster 不一樣")
        if c in _sync_cache["renamed"]:
            raise QueryError(f"叢集 {c} 已經改名為 {_sync_cache['renamed'][c]}，但這份資料還帶著舊名稱：送出它的元件（例如 VLAgent 的 extraFields）還沒有改")
        raise QueryError(f"叢集 {c} 沒有最新的 K8s 狀態（collector 沒有安裝或已停止）")
    if kind not in kinds:
        raise QueryError(f"叢集 {c} 最近一次收集 {kind} 失敗")
    return c, kinds[kind]


def _state_filter(c, kind, namespace, name):
    q = f"cluster:={json.dumps(c)} kind:={json.dumps(kind)}"
    return q + "".join(f" {k}:={json.dumps(str(v))}" for k, v in (("namespace", namespace), ("name", name)) if v)


def k8s_state(kind, namespace=None, name=None):
    """目前叢集中某種物件的最新狀態。資料不完整或太舊時拋出 QueryError，不會回傳空清單。"""
    c, full_at = _fresh_state(kind)
    rows = _state_query(_state_filter(c, kind, namespace, name) + " | sort by (_time desc) partition by (namespace, name) limit 1", full_at)
    return [json.loads(r["_msg"]) for r in rows if r.get("deleted") != "true"]


HISTORY_SECONDS = 7 * 86400   # 往前找多久的刪除紀錄；不會超過 VictoriaLogs 的保留期限


def k8s_history(kind, namespace=None, name=None):
    """某種物件最近的紀錄，已經刪除的也算：{(namespace, name): {"exists", "deleted_at", "obj"}}。

    exists：現在還在。deleted_at：collector 發現它不見的時間（Unix 秒）；collector 停止期間刪掉的沒有紀錄，是 None。
    obj：最後一次看到的內容，沒有就是 None。資料不完整或太舊時拋出 QueryError。"""
    c, full_at = _fresh_state(kind)
    rows = _state_query(_state_filter(c, kind, namespace, name) + " | sort by (_time desc) partition by (namespace, name) limit 2",
                        time.time() - HISTORY_SECONDS)
    out = {}
    for r in sorted(rows, key=lambda r: r["_time"], reverse=True):
        key, gone = (r.get("namespace", ""), r.get("name", "")), r.get("deleted") == "true"
        if key not in out:   # 最新的一筆：刪除標記，或是物件本身；比上次完整收集還舊的物件，代表那次收集已經沒有它
            out[key] = {"exists": not gone and _epoch(r["_time"]) >= full_at, "deleted_at": _epoch(r["_time"]) if gone else None, "obj": None}
        if not gone and out[key]["obj"] is None:
            try:
                out[key]["obj"] = json.loads(r["_msg"])
            except ValueError:
                pass
    return out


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
