#!/bin/sh
# 建置 image，用 Deployment 的限制（非 root、唯讀檔案系統、沒有任何 capability）執行連線檢查，確認腳本在 image 裡而且能啟動。
# 容器沒有網路，所以五條連線都應該是 FAIL。需要 podman 或 docker。
# 也確認 image 裡有時區資料：信件的時間靠它換算，少了的話非預設的 TIMEZONE 會讓 agent 起不來。
set -eu
cd "$(dirname "$0")/.."
run=$(command -v podman || command -v docker)
"$run" build -t ai-observability-agent:test .
out=$("$run" run --rm --network none --read-only --user 65534:65534 --cap-drop ALL --security-opt no-new-privileges \
  --entrypoint python ai-observability-agent:test /app/check_connections.py) && { echo "連線檢查在沒有網路時應該失敗"; exit 1; }
echo "$out"
[ "$(echo "$out" | grep -c '^FAIL  ')" = 5 ]
"$run" run --rm --network none --read-only --user 65534:65534 --cap-drop ALL --security-opt no-new-privileges -e TIMEZONE=America/New_York \
  --entrypoint python ai-observability-agent:test -c "
import sys; sys.path.insert(0, '/app')
from zoneinfo import ZoneInfo; ZoneInfo('Asia/Taipei')
import tz; assert tz.local('2026-07-01T12:00:00Z') == '2026-07-01 08:00:00', tz.local('2026-07-01T12:00:00Z')
print('OK    時區資料')"
