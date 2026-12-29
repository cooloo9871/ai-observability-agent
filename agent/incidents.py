"""把同一個問題引發的多個告警視為同一事件，避免重複寄信。"""
import re
import threading
import time

import cluster

RANK = {"critical": 2}
_DEPLOY_POD = re.compile(r"^(.+)-[bcdfghjklmnpqrstvwxz2456789]{5,10}-[a-z0-9]{5}$")
_STS_POD = re.compile(r"^(.+)-\d+$")
_DS_POD = re.compile(r"^(.+)-[bcdfghjklmnpqrstvwxz2456789]{5}$")
_NAME_LABELS = ("deployment", "statefulset", "daemonset", "job_name", "persistentvolumeclaim", "service", "horizontalpodautoscaler")


def workload_of(pod):
    for p in (_DEPLOY_POD, _STS_POD, _DS_POD):
        m = p.match(pod)
        if m:
            return m.group(1)
    return pod


def where(labels):
    return labels.get("namespace") or ""


def scope(labels):
    """(叢集, namespace)：不同叢集的同名對象是不同事件。"""
    return cluster.of(labels), where(labels)


def names(labels):
    """這個告警指的是哪些對象。"""
    out = {labels[k] for k in _NAME_LABELS if labels.get(k)}
    if labels.get("pod") and labels.get("alert_target") != "node":
        out |= {labels["pod"], workload_of(labels["pod"])}
    elif labels.get("container") and labels.get("alert_target") != "node":
        out.add(labels["container"])
    if not labels.get("namespace"):
        out |= {labels[k] for k in ("node", "instance") if labels.get(k)}
    return out or {labels.get("alertname", "?")}


def rank(labels):
    return RANK.get(labels.get("severity"), 1)


class Incidents:
    def __init__(self, ttl, clock=time.monotonic):
        self.ttl, self.clock, self.seen, self.lock = ttl, clock, {}, threading.Lock()

    def known(self, labels):
        """已經處理過就回傳 True；嚴重程度升高時視為新事件。"""
        c, ns = scope(labels)
        scopes = [(x, ns) for x in cluster.same(c)]   # 叢集改名後，用舊名稱處理過的也算
        with self.lock:
            now = self.clock()
            self.seen = {k: v for k, v in self.seen.items() if now - v[0] < self.ttl}
            return any(self.seen.get((s, n), (0, 0))[1] >= rank(labels) for s in scopes for n in names(labels))

    def record(self, labels_list, related=(), level=None):
        """related：LLM 指出同一根因影響的對象，格式為 namespace/name。labels_list 必須屬於同一個叢集。"""
        scopes = [scope(x) for x in labels_list]
        c = scopes[0][0] if scopes else ""
        with self.lock:
            now = self.clock()
            level = level or max([rank(x) for x in labels_list], default=1)
            keys = {(s, n) for s, x in zip(scopes, labels_list) for n in names(x)}
            for s, x in zip(scopes, labels_list):   # Pod 告警的 container 名稱也記下，供只有 container 的 log 告警比對
                if x.get("container"):
                    keys.add((s, x["container"]))
            for r in list(related)[:15]:
                parts = str(r).strip().split("/")
                if len(parts) == 2 and all(parts):
                    keys |= {((c, parts[0]), parts[1]), ((c, parts[0]), workload_of(parts[1]))}
            for k in keys:
                self.seen[k] = (now, max(level, self.seen.get(k, (0, 0))[1]))
