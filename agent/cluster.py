"""目前正在處理哪個叢集。設定後，所有 metrics、log、K8s 狀態的查詢都只會看到這個叢集的資料。"""
import contextvars
import logging
import re
import threading
import time
from contextlib import contextmanager

import settings

log = logging.getLogger("agent")
VALID = re.compile(r"^[A-Za-z0-9][\w.-]{0,99}$")
_current = contextvars.ContextVar("cluster", default=None)
_cache = {"at": None, "names": set(), "metrics": {}, "own": set()}   # metrics：{有 metrics 的名稱: kube-system 的建立時間}
_lock = threading.Lock()


def current():
    """None：不限叢集。空字串：告警沒有標示叢集。"""
    return _current.get()


@contextmanager
def use(name):
    token = _current.set(name)
    try:
        yield
    finally:
        _current.reset(token)


def known(max_age=60):
    """有資料匯入的叢集名稱，已經改名的舊名稱不算。查詢失敗時沿用上一次的結果。"""
    import clients
    with _lock:
        if _cache["at"] is None or time.monotonic() - _cache["at"] > max_age:
            _cache["at"] = time.monotonic()
            try:
                with use(None):
                    rows = clients.query_metrics("count by (cluster) (up)")
                    made = clients.query_metrics('max by (cluster) (kube_namespace_created{namespace="kube-system"})')
                    own = clients.query_metrics('group by (cluster) (up{namespace="monitoring", service="ai-agent"})')
                metrics = {m.get("cluster", ""): None for m, _ in rows}
                metrics.update({m.get("cluster", ""): int(v) for m, v in made})
                names = set(metrics) | set(clients.k8s_sync())
                # 剛改名的幾分鐘內舊名稱的資料還查得到；新名稱已經有 K8s 狀態和 metrics，舊名稱就不再算一個叢集
                _cache["names"] = {n for n in names if VALID.match(n) and clients.successor(n) not in metrics}
                _cache["metrics"], _cache["own"] = metrics, {m.get("cluster", "") for m, _ in own}
            except clients.QueryError as e:
                log.warning("查詢叢集清單失敗: %s", e)
        return _cache["names"] | ({settings.CLUSTER_NAME} if settings.CLUSTER_NAME else set())


def mismatches():
    """同一個叢集卻用了不同名稱的設定：[(元件, 它的 CLUSTER_NAME, 那個叢集的 metrics 用的名稱)]。

    collector：某個名稱只有 K8s 狀態、另一個名稱只有 metrics，而且兩邊 kube-system 的建立時間相同。
    ai-agent：它自己的 metrics 帶的 cluster 標籤（來自 vmagent）和 CLUSTER_NAME 不同。"""
    import clients
    known()
    metrics, own = _cache["metrics"], _cache["own"]
    try:
        sync, ids = clients.k8s_sync(), clients.k8s_ids()
    except clients.QueryError:
        sync, ids = {}, {}
    fresh = {c for c, (at, _) in sync.items() if time.time() - at <= clients.STATE_MAX_AGE}
    out = [("k8s-state-collector", s, m) for s in sorted(fresh - set(metrics)) for m in sorted(set(metrics) - fresh)
           if VALID.match(s) and VALID.match(m) and metrics[m] and metrics[m] == ids.get(s, ("", 0))[1]]
    if len(own) == 1 and settings.CLUSTER_NAME not in own and VALID.match(min(own)):
        out.append(("ai-agent", settings.CLUSTER_NAME, min(own)))
    return out


def same(name):
    """同一個叢集用過的所有名稱（含 name 自己），用來讓改名前寄過的事件不會用新名稱再寄一次。"""
    import clients
    known()
    ids, made = clients.k8s_ids(), _cache["metrics"]

    def uid(n):   # 沒有 K8s 狀態的名稱，用 kube-system 的建立時間對到有狀態的名稱
        found = {u for x, (u, t) in ids.items() if x == n} or {u for u, t in ids.values() if made.get(n) and t == made[n]}
        return min(found) if len(found) == 1 else None
    return {name} | ({n for n in set(ids) | set(made) if uid(n) == uid(name)} if name and uid(name) else set())


def of(labels):
    """告警屬於哪個叢集。沒有 cluster label 時，只有一個叢集才能確定；無法判斷回傳空字串。"""
    name = labels.get("cluster") or ""
    if name:
        return name if VALID.match(name) else ""
    names = known()
    return next(iter(names)) if len(names) == 1 else ""
