# 殘留的告警規則

服務被刻意移除了，看它的告警規則卻還留著，就會一直告警。常見的情況：用 `helm uninstall` 移除一個 release，chart 裡的 PrometheusRule 跟著刪掉了，但 Operator 從它轉換出來的 `VMRule` 和 `VMServiceScrape` 沒有 `ownerReferences`，所以留了下來。`absent(up{...})` 這類規則沒有 namespace、pod 標籤，從告警本身看不出它在看誰。

ai-agent 會自己判斷這種情況，在信裡指出是哪一份規則，並附上備份和刪除的指令。**它只提供建議，不會刪除任何東西。**

## 判斷的依據

每一項都是程式直接查到的，不是 AI 推測的：

| 要知道的事 | 資料來源 |
|---|---|
| 告警來自哪一份規則 | vmalert 的規則 API（群組、規則名稱、運算式），對上 `k8s-state-collector` 收集的 `VMRule` 內容 |
| 規則看的服務原本是誰 | 運算式裡的指標最後一次出現時的 `namespace`、`pod`、`service` 標籤（往前找 30 天） |
| 服務現在還在不在 | `k8s-state-collector` 收集的 Deployment、StatefulSet、DaemonSet、Pod、Service、PVC，包含它記下的「什麼時候不見的」（保留 7 天） |
| 誰在什麼時候用什麼工具刪的 | kube-apiserver 的 audit log（要有送進 VictoriaLogs，見下面） |
| 規則是不是 Helm 或 GitOps 管理的 | `VMRule` 的 label、annotation、`ownerReferences` |

## 信裡會怎麼寫

| 查到的情況 | 信的內容 |
|---|---|
| 工作負載都不在了，audit log 有人為刪除的紀錄（例如 `helm uninstall`），PVC 和 Service 也沒有留下，而且已經超過 5 分鐘 | **主要做法**是刪掉殘留的 `VMRule` 和抓取設定：先備份、再刪除，指令是實際的資源名稱。把服務裝回去只列為備選 |
| 工作負載都不在了，但查不到人為刪除的紀錄，或 PVC、Service 還留著 | 兩種做法都列出來：「做法 A：確定不再使用，刪掉殘留規則」和「做法 B：還要用，把服務裝回去」 |
| 服務還在：Pod 壞掉、被縮到 0、節點失聯、抓不到指標 | 照一般流程分析，把服務修好。**不會建議刪除規則** |
| 5 分鐘內才不見，或同一個 namespace 有同一套服務的元件剛建立（重新部署、升級中） | 同上，不會建議刪除規則 |
| 查不到 K8s 狀態、K8s 紀錄裡完全沒有這個服務、指標沒有 `namespace` 標籤、Pod 由看不到的自訂資源管理、無法確定是哪個叢集 | 同上，不會建議刪除規則 |

另外還有幾條固定的限制：

- 同一個 `VMRule` 裡還有仍在使用的規則時，不會建議整份刪除，只給「移除那幾條告警」的指令。指令是帶 `test` 的 JSON patch，內容和當時查到的不同就整個失敗，不會刪錯。
- 同一個 `VMRule`、同一個 namespace 裡還有別的告警在響、而且它看的服務還在時，整份都不建議移除：這套服務可能沒有完全移除。
- 平台自己的規則（`monitoring` 的 `generic-alerts`、`log-error-recording`、`apiserver-recording`、`kubernetes-mixin-recording`、`node-exporter-recording`，以及 `AIAgent` 開頭的告警）一律不建議刪除。
- 規則帶有 Helm、Argo CD、Flux 的標籤時，信裡會提醒要從來源移除，不然下次同步或安裝時會再出現。`VMRule` 有 `ownerReferences` 時不給刪除指令，改成請你從上層物件移除。
- 對不出規則來自哪個資源時，信裡會明講，只附上找出它的查詢指令，不會寫猜的資源名稱。
- AI 自己寫的「刪除告警規則或抓取設定」指令一律會被拿掉，不論哪一種情況。刪除指令只會由程式在確認過之後加上。
- 同一份規則造成的多個告警（例如四個元件各一個）只寄一封信，其餘的在紀錄裡是 `同一件事已處理過`。

判斷寧可保守：會漏掉一些其實可以刪的規則，但不會在服務只是故障時叫你把告警刪掉。

## 需要的權限

新版的 VictoriaMetrics Operator（本專案部署文件使用的 v0.76.0）會把所有 `VMRule` 合併成同一個 `rules.yaml` 交給 vmalert，所以 vmalert 的 API 看不出一條規則來自哪個資源，一定要讀 `VMRule` 本身才對得出來。

因此 `k8s-state-collector` 多了一組唯讀權限，放在獨立的檔案 `collector/alert-rules-rbac.yaml`，`kubectl apply -k .` 會一併套用：

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: k8s-state-collector-alert-rules
rules:
  - apiGroups: ["operator.victoriametrics.com"]
    resources: ["vmrules", "vmservicescrapes", "vmpodscrapes"]
    verbs: ["get", "list"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: k8s-state-collector-alert-rules
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: k8s-state-collector-alert-rules
subjects:
  - kind: ServiceAccount
    name: k8s-state-collector
    namespace: monitoring
```

- 只有 `get` 和 `list`，只有這三種資源；ai-agent 本身仍然沒有任何 K8s 讀取權限。
- 照部署文件手動建立 `k8s-state-collector.yaml` 的環境，把上面這段另外套用一次即可。
- 只有 vmalert 所在的中央叢集需要。其他叢集套用了也沒有影響；沒有裝 Operator 的叢集，collector 會略過這三種資源。
- 不套用也能運作：collector 的 log 會有一行 `略過 vmrule（HTTP 403）`，信裡會寫「查不到是哪個資源」，並且不會建議刪除任何規則。

套用後大約一分鐘，collector 的 log 會出現 `開始收集 vmrule`。

## audit log

「誰、什麼時候、用什麼工具刪的」來自 kube-apiserver 的 audit log。預設的查詢適用於 audit log 寫到 kube-apiserver 的 stdout（`--audit-log-path=-`）、由 VLAgent 收進 VictoriaLogs 的環境。

- 沒有 audit log 也能運作，只是永遠不會判斷成「人為移除」，信裡會列出兩種做法。
- audit policy 至少要記錄 `deployments`、`statefulsets`、`daemonsets`、`services`、`persistentvolumeclaims`、`secrets`、`namespaces` 的 `delete`，`Metadata` 等級就夠。`secrets` 只用到名稱：Helm 把每個 release 記在名為 `sh.helm.release.v1.<release>.v<版本>` 的 Secret，刪掉它就是 `helm uninstall`。
- 使用者名稱以 `system:serviceaccount:`、`system:node:`、`system:kube-` 開頭的刪除不算人為（例如 garbage collector、GitOps 控制器）。
- audit log 的格式或存放位置不同時，修改 `config/queries.toml` 的 `[audit]` 查詢。攤平成欄位（`verb`、`objectRef.name`、`user.username`、`userAgent`）或整筆 JSON 留在 `_msg`，兩種都讀得懂。

## 已知限制

- 只認得由 `VMRule` 載入、由 `VMALERT_URL` 那個 vmalert 執行的規則。`vmalert-logs` 的 log 規則查不到來源，信裡會明講。
- 兩個 `VMRule` 有同名的群組、同名的規則、相同的運算式時，無法分辨是哪一個，信裡會明講。
- 刪除紀錄只保留 7 天（VictoriaLogs 的保留期限）。K8s 紀錄裡完全找不到這個服務時（移除超過 7 天，或指標的 `pod`、`service` 標籤不是服務自己的，例如來自 kube-state-metrics），不會建議刪除規則；audit log 過期但 K8s 紀錄還在時，會列出兩種做法。
- 服務是不是「還要用」只看得到叢集裡的物件。由自訂資源管理、而且沒有 Deployment 或 StatefulSet 的服務，一律不判斷。
- 同一個 `VMRule` 裡現在沒有指標、也沒有在告警的其他規則，會被當成同一批殘留規則。所以整份刪除之前一定先備份，信裡的第一步就是備份。
- 刪掉 `VMRule` 之後又出現，代表有來源在產生它（PrometheusRule、Helm chart、GitOps），要從來源移除。
