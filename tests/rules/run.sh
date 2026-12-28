#!/bin/sh
# 檢查告警規則的語法，並用假資料測試平台自我監控規則。需要 python3（含 PyYAML）和 podman 或 docker。
set -eu
cd "$(dirname "$0")/../.."
run=$(command -v podman || command -v docker)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
# vmalert 讀的是 VMRule 的 spec
python3 -c 'import sys, yaml; yaml.safe_dump(yaml.safe_load(open(sys.argv[1]))["spec"], open(sys.argv[2], "w"), allow_unicode=True)' \
  alerting/vmrule-generic.yaml "$tmp/rules.yaml"
cp tests/rules/ai-agent.yaml "$tmp/"
chmod -R a+rX "$tmp"
"$run" run --rm -v "$tmp:/t:ro,Z" docker.io/victoriametrics/vmalert:v1.159.0 -dryRun -rule=/t/rules.yaml
"$run" run --rm -v "$tmp:/t:ro,Z" docker.io/victoriametrics/vmalert-tool:v1.159.0 unittest --files=/t/ai-agent.yaml
