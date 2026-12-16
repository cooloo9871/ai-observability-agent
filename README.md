# AI Observability Agent

在 VictoriaMetrics + VictoriaLogs 上運行的通用型 AI 值班工程師。收到告警後自動查詢 metrics、log 與 Kubernetes 狀態，交給 LLM 找出根本原因，再把分析寄到信箱；另外每小時主動巡檢一次。

```
VMAlert ─▶ Alertmanager ─▶ ai-agent ◀── 每小時巡檢
                              │ 1. 合併相關告警，依 label 執行查詢範本
                              │ 2. LLM 視情況用唯讀工具繼續追查
                              ▼
                  一個問題一封信：問題、原因、解決方法
```

## 特性

- **通用**：程式和規則都不寫死服務名稱，新服務部署後自動納入監控。
- **唯讀**：RBAC 只有 `get`、`list`，不含 Secret 與 ConfigMap，不會修改叢集。
- **指令檢查**：寄信前以 K8s OpenAPI 驗證 AI 給的 patch 指令，並確認目標存在；有錯會退回給 AI 修正，仍有問題則在信中註明。
- **遮罩**：密碼、token、私鑰、email 在送給 LLM 和寄信前會先遮罩（以樣式比對，無法保證涵蓋所有格式）。
- **一個問題一封信**：同一根本原因引發的多個告警會合併；AI 判斷不需處理的一般告警只留紀錄，不寄信。
- **可降級**：LLM 失敗時改寄查到的原始資料；agent 停止運作時，Alertmanager 會直接寄信通知。
- **輕量**：只用 Python 標準函式庫，沒有第三方套件。

## 目錄

| 路徑 | 內容 |
|---|---|
| `agent/` | 程式 |
| `config/queries.toml` | 各類對象的查詢範本與巡檢項目 |
| `config/knowledge.md` | 給 AI 的環境說明，例如已知的正常現象 |
| `config/runbook.md` | 給 AI 的修復通則，可依團隊習慣增修 |
| `deploy/` | RBAC、Deployment、Service、NetworkPolicy |
| `alerting/` | 通用告警規則、log 統計規則、Alertmanager 路由 |
| `tests/` | 單元測試、故障測試服務、`e2e/` 故障情境測試 |
| `scripts/check_queries.py` | 對實際環境驗證所有查詢 |

## Image

`ghcr.io/cooloo9871/ai-observability-agent`，支援 amd64 與 arm64。推送 `v*` tag 時由 GitHub Actions 測試、建置並發佈。

發佈新版：

```bash
git tag v0.1.4 && git push origin v0.1.4
# 完成後把 deploy/deployment.yaml 的 image 版號改成 0.1.4，再執行 kubectl apply -k .
```

## 部署

需求：VictoriaMetrics Operator、VMSingle、VLSingle、VLAgent、VMAlertmanager、kube-state-metrics、node-exporter，以及支援 tool calling 的 OpenAI 相容 API。

```bash
# 1. Secret
read -rsp 'LLM API key: ' K && echo
kubectl -n monitoring create secret generic ai-agent-llm --from-literal=api-key="$K"; unset K
# Gmail 應用程式密碼沿用 alertmanager-gmail-auth（key: password）

# 2. 設定
cp config/settings.env.example config/settings.env    # 填入 LLM 網址、模型、信箱

# 3. 部署 agent
kubectl apply -k .
kubectl -n monitoring logs deploy/ai-agent

# 4. 告警規則與路由（先把 vmalertmanagerconfig.yaml 的 your.email@gmail.com 換成實際信箱）
kubectl apply -f alerting/
```

`alerting/vmalert.yaml` 會取代既有的 `vmalert`，讓它略過帶有 `datasource: vlogs` label 的規則；那些規則由 `vmalert-logs` 執行。

## 測試

```bash
python3 -m unittest discover -s tests

kubectl apply -f tests/faulty-apps.yaml     # 四種故障，約 5 分鐘內會收到分析信
kubectl delete -f tests/faulty-apps.yaml
```

### 故障情境測試

`tests/e2e` 會在測試叢集製造 49 種故障（啟動、設定、健康檢查、資源、排程、儲存、權限、網路、Job、發版等），用真正觸發的告警讓 AI 分析，再於隔離的 Pod 中執行它給的指令，確認服務是否恢復。**請勿在正式環境執行。**

```bash
python3 tests/e2e/run.py up       # 等約 13 分鐘讓告警觸發
python3 tests/e2e/run.py eval     # 需要 ai-agent-eval Deployment（與 ai-agent 相同，但 command 改為 sleep infinity）
python3 tests/e2e/run.py fix
python3 tests/e2e/run.py report
python3 tests/e2e/run.py down
```

## 調整

| 想做的事 | 修改 |
|---|---|
| 不監控某些 namespace | `settings.env` 的 `EXCLUDE_NAMESPACES` |
| 更換巡檢頻率，或關閉巡檢 | `PATROL_INTERVAL`（秒，0 為關閉） |
| 支援新的指標或 log 查詢 | `config/queries.toml` |
| 告訴 AI 某些現象是正常的 | `config/knowledge.md` |
| 讓 AI 採用團隊的修復做法 | `config/runbook.md` |

以上都是設定，不需要重新建置 image，改完執行 `kubectl apply -k .`，Pod 會自動更新。

## 已知限制

- 刻意縮到 0 的服務不算異常，重要服務請另外加 `absent(up{...})` 規則。
- 去重紀錄存在記憶體中，重啟後會清空，因此只能執行一個副本。
- 同一事件預設 4 小時內不重複寄信，嚴重程度升高時除外；一直未處理則每天提醒一次。
- agent 停止運作期間不會收到其他告警信，恢復後由 Alertmanager 重新送出仍在發生的告警。
- AI 的結論可能有誤，執行建議指令前請先確認。

## License

[MIT](LICENSE)
