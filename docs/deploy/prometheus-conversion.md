# Prometheus 物件的轉換

這份文件補充[建置手冊](ai-observability-deploy.md)的階段 2。只有下面兩種情況需要看：

- 叢集裝過 kube-prometheus（或其他使用 Prometheus Operator 的套件），不論現在是否還在使用。
- 平台已經安裝好，要套用新的 Operator 設定。

內容以 chart `victoria-metrics-operator` 0.69.0（operator v0.76.0）為準。

## 1. 為什麼要改設定

VictoriaMetrics Operator 預設會把叢集裡 Prometheus Operator 的物件，複製成同名、同 namespace 的 `VM*` 資源。**原物件刪除後，複製出來的資源預設不會跟著刪除。**

這個平台的 vmalert 會執行所有 namespace 的 `VMRule`，VMAlertmanager 會載入所有 `VMAlertmanagerConfig`。所以別人的規則一旦被複製，就會由這個平台執行並寄信。

實際發生過的例子：kube-prometheus 的 `KubeletDown` 規則查的是 `up{job="kubelet", metrics_path="/metrics"}`。這個平台抓 kubelet 時不會加上這個 label，所以規則永遠成立，一直寄出 `critical` 的信。Prometheus 移除之後，複製出來的 `VMRule` 還留著，信也就繼續寄。

階段 2 的 `vmo-values.yaml` 因此改成這樣：

| Prometheus 物件 | 會複製成 | 設定 | 原因 |
|---|---|---|---|
| `PrometheusRule` | `VMRule` | **不轉換** | 規則是為別的抓取設定寫的，放到這個平台會誤報 |
| `AlertmanagerConfig` | `VMAlertmanagerConfig` | **不轉換** | 別人的路由會被加進這個平台的 Alertmanager，可能把告警接走 |
| `ServiceMonitor`、`PodMonitor`、`Probe`、`ScrapeConfig` | `VMServiceScrape`、`VMPodScrape`、`VMProbe`、`VMScrapeConfig` | 繼續轉換，原物件刪除時一起刪除 | 你的應用可能靠它們被抓到指標。它們只收資料，不會寄信 |

兩個設定各自的作用：

- `controller.disableReconcileFor: PrometheusRule,AlertmanagerConfig`：Operator 不再處理這兩種物件。新建立或修改的 `PrometheusRule`、`AlertmanagerConfig` 不會被複製。
- `operator.enable_converter_ownership: true`：複製出來的資源會記錄它的原物件（ownerReference）。原物件刪除時，Kubernetes 會把複製出來的那一份一起刪除。

要注意的事：

- **自己寫的 `VMRule` 不受影響**，放在任何 namespace 都照常執行。
- 想讓這個平台執行某一條 `PrometheusRule`，請把它另外寫成 `VMRule`。`spec.groups` 的寫法相同。
- **這兩個設定都不會刪除已經存在的複製品。** 要照第 3 節清除。
- Operator 只在啟動時檢查叢集有沒有 Prometheus Operator 的 CRD。CRD 是之後才安裝的話，要執行 `kubectl -n monitoring rollout restart deploy/vmo-victoria-metrics-operator`，才會開始轉換。

### kube-prometheus 還在使用時

它的 `ServiceMonitor` 也會被複製，這個平台就會把 kubelet、kube-state-metrics 這些目標再抓一次，造成重複的資料，還可能收到誤報的 `TargetDown`。建議把轉換全部關掉，`vmo-values.yaml` 改成：

```yaml
operator:
  disable_prometheus_converter: true    # 六種物件都不轉換
```

kube-prometheus 自己的 `PrometheusRule`、`ServiceMonitor` 都**不要動**，它的 Prometheus 還要用。要刪的只有這個平台這邊複製出來的 `VM*` 資源，見第 3 節。

## 2. 已經安裝好的環境：套用新設定

照階段 2 建立 `vmo-values.yaml`，然後：

```bash
$ helm upgrade vmo vm/victoria-metrics-operator --version 0.69.0 -n monitoring -f vmo-values.yaml

$ kubectl -n monitoring rollout status deploy/vmo-victoria-metrics-operator
deployment "vmo-victoria-metrics-operator" successfully rolled out

$ kubectl -n monitoring get deploy vmo-victoria-metrics-operator -o yaml | grep disableReconcileFor
        - --controller.disableReconcileFor=PrometheusRule,AlertmanagerConfig
```

只有 Operator 自己的 Pod 會重啟，大約幾十秒。VMAgent、vmalert、VMAlertmanager 的 Pod 不會重啟，指標和告警不會中斷。重啟的這段時間，對 `VM*` 資源的修改會晚一點才生效。

套用之後，還留著原物件的 `VMServiceScrape` 這類複製品會自動補上 ownerReference。

接著做第 3 節。

## 3. 找出並清除已經複製出來的資源

**順序很重要：先套用新設定，再清除。** 否則還留著原物件的複製品，刪掉後又會被建立出來。

還沒有安裝過這個 Operator 的叢集不會有複製品，可以跳過這一節。

### 3.1 列出來

複製品沒有特別的 label，名稱也和原物件一樣，所以不能用名稱判斷。可以判斷的是：**複製品的 `spec` 是 Operator 寫入的**（寫入者記錄為 `app`），你用 `kubectl`、Helm、Argo CD 建立的資源不是。下面的指令就是用這一點來找，並且排除 Operator 為自己的元件建立的 `VMServiceScrape`：

```bash
$ for p in vmrule:prometheusrule vmalertmanagerconfig:alertmanagerconfig vmservicescrape:servicemonitor vmpodscrape:podmonitor vmprobe:probe vmscrapeconfig:scrapeconfig; do
  kubectl get ${p%:*} -A -o json --show-managed-fields | jq -r '.items[]
    | select(any(.metadata.managedFields[]; .manager == "app" and .subresource == null and (.fieldsV1 | has("f:spec"))))
    | select(all(.metadata.ownerReferences[]?; .apiVersion | startswith("operator.victoriametrics.com") | not))
    | "\(.metadata.namespace) \(.metadata.name)"' |
  while read ns name; do
    kubectl -n $ns get ${p#*:}.monitoring.coreos.com $name >/dev/null 2>&1 && src=source-exists || src=source-gone
    echo "${p%:*} $ns $name $src"
  done
done | tee converted.txt
vmrule monitoring-system monitoring-kube-prometheus-kubernetes-system-kubelet source-gone
vmrule monitoring-system thanos-rules source-exists
vmalertmanagerconfig monitoring-system other-team-routes source-gone
vmservicescrape monitoring-system monitoring-kube-prometheus-kubelet source-gone
vmservicescrape shop shop-sm source-exists
```

每一行是一個複製品：種類、namespace、名稱，以及原物件還在不在（`source-exists` 還在，`source-gone` 已經刪除）。沒有輸出就代表沒有複製品，不用再往下做。

你自己寫的 `VMRule`（例如選用 A.5 的 `promgo-rules`）不會出現在這裡。

### 3.2 決定要刪哪些

| 種類 | 原物件 | 怎麼處理 |
|---|---|---|
| `vmrule`、`vmalertmanagerconfig` | 不論還在不在 | 刪除。想保留的規則，先從清單拿掉那一行，它之後就是一條由你自己維護的 `VMRule` |
| 其他（抓取設定） | `source-gone` | 刪除。原物件已經不在，沒有人維護這一份了 |
| 其他（抓取設定） | `source-exists` | 你自己應用的，保留。屬於還在使用的 kube-prometheus 的，把轉換全部關掉後刪除 |

先把前兩種挑出來：

```bash
$ grep -E '^(vmrule|vmalertmanagerconfig) | source-gone$' converted.txt > leftovers.txt
```

kube-prometheus 還在使用時，再把它的抓取設定加進去。下面以它裝在 `monitoring-system` 為例，請換成你的 namespace：

```bash
$ grep -E '^vm(servicescrape|podscrape|probe|scrapeconfig) monitoring-system ' converted.txt >> leftovers.txt
```

**打開 `leftovers.txt` 逐行看過**，把想保留的那幾行刪掉。不要用刪除整個 namespace 的資源來代替這一步，同一個 namespace 裡可能有你自己寫的規則。

### 3.3 備份後刪除

```bash
$ while read kind ns name src; do kubectl -n $ns get $kind $name -o yaml; echo ---; done < leftovers.txt > leftovers-backup.yaml

$ while read kind ns name src; do kubectl -n $ns delete $kind $name; done < leftovers.txt
```

刪除的只有 `VM*` 資源，`PrometheusRule`、`ServiceMonitor` 這些原物件不會被動到。vmalert、VMAgent、VMAlertmanager 會在一分鐘內自動重新載入設定，不用重啟。

刪錯了可以用 `kubectl apply -f leftovers-backup.yaml` 放回去。

### 3.4 檢查

再執行一次 3.1 的指令，剩下的應該只有你決定保留的。規則移除後，vmalert 就不會再執行它。

## 4. 收到的告警不在附錄 D 裡

建置手冊的附錄 D 列出這個平台所有的告警。收到不在裡面、也不是你自己加的告警，代表有別的規則在執行。用告警名稱找出它來自哪一條 `VMRule`（把 `KubeletDown` 換成信裡的名稱）：

```bash
$ kubectl get vmrule -A -o json | jq -r '.items[] | select(any(.spec.groups[].rules[]; .alert == "KubeletDown")) | "\(.metadata.namespace)/\(.metadata.name)"'
monitoring-system/monitoring-kube-prometheus-kubernetes-system-kubelet
```

再用 3.1 的指令確認它是不是複製品。是的話照第 2、3 節處理；不是的話，它是有人直接建立的 `VMRule`，請找建立的人確認。
