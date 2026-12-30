"""K8s 狀態收集器，每個叢集各裝一個：把 K8s 物件與 Events 送進中央的 VictoriaLogs。

- 只送有變動的物件，每 FULL_SECONDS 重送一次全部，所以資料量不大。
- 不收集 Secret 與 ConfigMap；環境變數的值在送出前就遮罩。
- 每輪最後送一筆 sync 紀錄，agent 用它判斷資料是否完整、是否還在更新。
"""
import hashlib
import json
import logging
import time

import clients
import cluster
import k8s
import settings
from mask import mask

log = logging.getLogger("collector")
MAX_LINE = 200_000        # VictoriaLogs 單筆上限是 256 KB
BATCH = 4_000_000
NOISE = ("managedFields", "selfLink")
LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"   # 內含完整 YAML，可能有明文密碼


def redact(v, key=None):
    """遮罩環境變數的值與疑似密碼的字串，物件結構保持不變。"""
    if isinstance(v, dict):
        return {k: redact(x, k) for k, x in v.items() if k not in NOISE and k != LAST_APPLIED}
    if isinstance(v, list):
        if key == "env":
            return [{**e, "value": "***"} if isinstance(e, dict) and e.get("value") else e for e in v]
        return [redact(x, key) for x in v]
    return mask(v) if isinstance(v, str) else v


def fingerprint(obj):
    """內容沒變就不重送；Node 的 heartbeat 時間與 resourceVersion 一直在變，不列入比較。"""
    def walk(v):
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items() if k not in ("resourceVersion", "lastHeartbeatTime", "generation")}
        return [walk(x) for x in v] if isinstance(v, list) else v
    return hashlib.sha1(json.dumps(walk(obj), sort_keys=True).encode()).digest()


def list_all(kind):
    base, plural = k8s.KINDS[kind]
    out, token = [], None
    while True:
        d = clients.k8s_get(f"{base}/{plural}", {"limit": 500, **({"continue": token} if token else {})})
        out += d.get("items", [])
        token = d.get("metadata", {}).get("continue")
        if not token:
            return out


class Collector:
    def __init__(self, name, full_seconds=1800):
        self.name, self.full_seconds = name, full_seconds
        self.sent, self.full_at = {}, {}      # kind -> {(namespace, name): 指紋}、kind -> 上次完整送出的時間
        self.skipped = {}                     # 讀不到的選用物件 -> 原因，只在原因改變時寫一次 log

    def _record(self, now, kind, ns, name, body, **extra):
        return {"_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "_msg": body, "cluster": self.name,
                "kind": kind, "namespace": ns, "name": name, **extra}

    def _kind(self, kind, now):
        """回傳 (要送出的紀錄, 新的指紋, 是否完整重送)。"""
        full = now - self.full_at.get(kind, 0) >= self.full_seconds
        old, new, rows = {} if full else self.sent.get(kind, {}), {}, []
        for obj in list_all(kind):
            obj = redact(obj)
            md = obj["metadata"]
            key = (md.get("namespace", ""), md["name"])
            new[key] = fingerprint(obj)
            if old.get(key) == new[key]:
                continue
            body = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
            if len(body.encode()) > MAX_LINE:
                log.warning("物件太大，只送名稱 %s %s/%s", kind, *key)
                body = json.dumps({"metadata": {"namespace": key[0], "name": key[1]}, "spec": {}, "status": {}})
            rows.append(self._record(now, kind, *key, body))
        if kind != "event":     # Event 過期是正常的，不用標記刪除
            rows += [self._record(now, kind, *key, "{}", deleted="true") for key in old if key not in new]
        return rows, new, full

    def cycle(self, now=None):
        now = int(now or time.time())
        done, count, failed = {}, 0, []
        for kind in k8s.KINDS:
            try:
                rows, new, full = self._kind(kind, now)
                self._push(rows)
            except clients.QueryError as e:
                why = next((x for x in ("HTTP 403", "HTTP 404") if x in str(e)), "") if kind in k8s.OPTIONAL else ""
                if why:   # 沒有權限或叢集沒有這種資源：不列入 sync，agent 會知道這種物件沒有資料
                    if self.skipped.get(kind) != why:
                        log.warning("略過 %s（%s）：%s", kind, why, "collector 的 ClusterRole 還沒有這個權限，套用 collector/alert-rules-rbac.yaml 就會開始收集"
                                    if why == "HTTP 403" else "這個叢集沒有這種資源")
                    self.skipped[kind] = why
                    self.sent.pop(kind, None)
                    self.full_at.pop(kind, None)
                    continue
                failed.append(kind)
                log.error("收集失敗 %s: %s", kind, e)
                continue
            if self.skipped.pop(kind, None):
                log.info("開始收集 %s", kind)
            self.sent[kind] = new
            if full:
                self.full_at[kind] = now
            done[kind] = self.full_at[kind]
            count += len(rows)
        if done:     # 失敗的 kind 不列入，agent 才不會把「沒收到」當成「已刪除」
            clients.push_state([self._record(now, "sync", "", "", json.dumps(done))])
        return count, failed

    def _push(self, rows):
        batch, size = [], 0
        for r in rows:
            batch.append(r)
            size += len(r["_msg"].encode())
            if size > BATCH:
                clients.push_state(batch)
                batch, size = [], 0
        if batch:
            clients.push_state(batch)


def main():
    for name in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        logging.addLevelName(getattr(logging, name), name.lower())
    logging.basicConfig(level=logging.INFO, format="level=%(levelname)s msg=%(message)s")
    if not cluster.VALID.match(settings.CLUSTER_NAME):
        raise SystemExit("CLUSTER_NAME 沒有設定或格式不正確，只能使用英數字、-、_、.")
    log.info("收集器啟動 cluster=%s interval=%ss", settings.CLUSTER_NAME, settings.COLLECT_INTERVAL)
    c, n = Collector(settings.CLUSTER_NAME), 0
    while True:
        start = time.monotonic()
        try:
            count, failed = c.cycle()
            if n % 30 == 0 or failed:
                log.info("已送出 %d 筆變動，失敗 %d 種", count, len(failed))
        except Exception:
            log.exception("收集失敗")
        n += 1
        time.sleep(max(5, settings.COLLECT_INTERVAL - (time.monotonic() - start)))


if __name__ == "__main__":
    main()
