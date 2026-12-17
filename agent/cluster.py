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
_cache = {"at": None, "names": set()}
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
    """有資料匯入的叢集名稱。查詢失敗時沿用上一次的結果。"""
    import clients
    with _lock:
        if _cache["at"] is None or time.monotonic() - _cache["at"] > max_age:
            _cache["at"] = time.monotonic()
            try:
                with use(None):
                    rows = clients.query_metrics("count by (cluster) (up)")
                names = {m.get("cluster", "") for m, _ in rows} | set(clients.k8s_sync())
                _cache["names"] = {n for n in names if VALID.match(n)}
            except clients.QueryError as e:
                log.warning("查詢叢集清單失敗: %s", e)
        return _cache["names"] | ({settings.CLUSTER_NAME} if settings.CLUSTER_NAME else set())


def of(labels):
    """告警屬於哪個叢集。沒有 cluster label 時，只有一個叢集才能確定；無法判斷回傳空字串。"""
    name = labels.get("cluster") or ""
    if name:
        return name if VALID.match(name) else ""
    names = known()
    return next(iter(names)) if len(names) == 1 else ""
