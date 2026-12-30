#!/bin/sh
# 檢查告警規則的語法，並用假資料測試用到 increase() 的規則、平台自我監控規則、叢集改名與失聯，和 config/queries.toml 的重啟次數查詢。
# 需要 python3（含 PyYAML）和 podman 或 docker。
set -eu
cd "$(dirname "$0")/../.."
run=$(command -v podman || command -v docker)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
python3 tests/rules/prepare.py "$tmp"
chmod -R a+rX "$tmp"
"$run" run --rm -v "$tmp:/t:ro,Z" docker.io/victoriametrics/vmalert:v1.159.0 -dryRun -rule=/t/rules.yaml
for f in tests/rules/*.yaml; do
  "$run" run --rm -v "$tmp:/t:ro,Z" docker.io/victoriametrics/vmalert-tool:v1.159.0 unittest --files="/t/$(basename "$f")"
done
