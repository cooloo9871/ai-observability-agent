"""把這台 Node 的 kernel log（/dev/kmsg，也就是 dmesg）印到 stdout，由 log 收集器送進 VictoriaLogs。

Node Problem Detector 只回報比對到的那一行；有了完整的 kernel log，AI 才看得到前後文。
"""
import os
import re
import sys
import time

LEVELS = ("emerg", "alert", "crit", "err", "warning", "notice", "info", "debug")
LOOKBACK = int(os.environ.get("KMSG_LOOKBACK", "600"))      # 啟動時補印多久以前的紀錄（秒），重啟時才不會整份重送
MAX_LEVEL = int(os.environ.get("KMSG_MAX_LEVEL", "6"))      # 6 = info，不收 debug
_ESCAPE = re.compile(rb"\\x([0-9a-fA-F]{2})")


def parse(record, boot):
    """一筆 /dev/kmsg 紀錄 -> (等級, 發生時間, 訊息)；格式不對回傳 None。"""
    head, sep, body = record.partition(b";")
    fields = head.split(b",")
    if not sep or len(fields) < 3:
        return None
    try:
        level, seconds = int(fields[0]) & 7, int(fields[2]) / 1e6
    except ValueError:
        return None
    msg = _ESCAPE.sub(lambda m: bytes([int(m.group(1), 16)]), body.split(b"\n", 1)[0])   # 第二行起是裝置資訊，不需要
    return level, boot + seconds, msg.decode("utf-8", "replace").strip()


def line(level, when, msg):
    return f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(when))} kernel {LEVELS[level]}: {msg}"


def main(path="/dev/kmsg"):
    boot = time.time() - time.clock_gettime(time.CLOCK_MONOTONIC)
    since = time.time() - LOOKBACK
    fd = os.open(path, os.O_RDONLY)
    while True:
        try:
            record = os.read(fd, 8192)
        except BrokenPipeError:      # 讀得太慢，舊紀錄被覆蓋，從目前最舊的繼續
            continue
        except OSError as e:
            if e.errno == 22:        # 單筆紀錄超過緩衝區，跳過
                continue
            raise
        r = parse(record, boot)
        if r and r[0] <= MAX_LEVEL and r[1] >= since and r[2]:
            print(line(*r), flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
