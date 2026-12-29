#!/bin/sh
# 建置 image，用 Deployment 的限制（非 root、唯讀檔案系統、沒有任何 capability）執行連線檢查，確認腳本在 image 裡而且能啟動。
# 容器沒有網路，所以五條連線都應該是 FAIL。需要 podman 或 docker。
set -eu
cd "$(dirname "$0")/.."
run=$(command -v podman || command -v docker)
"$run" build -t ai-observability-agent:test .
out=$("$run" run --rm --network none --read-only --user 65534:65534 --cap-drop ALL --security-opt no-new-privileges \
  --entrypoint python ai-observability-agent:test /app/check_connections.py) && { echo "連線檢查在沒有網路時應該失敗"; exit 1; }
echo "$out"
[ "$(echo "$out" | grep -c '^FAIL  ')" = 5 ]
