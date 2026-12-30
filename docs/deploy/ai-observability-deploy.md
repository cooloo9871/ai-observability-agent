# AI 可觀測平台建置手冊

> 這份手冊從一個空的 Kubernetes 叢集開始，照順序做一次，就會得到我們現在執行的架構。
> - 每個元件只部署一次，部署時就是最終設定。後面的步驟不會回頭修改前面部署的東西。
> - 需要你填值的 YAML 和短的 manifest，完整寫在文件裡。很長、而且不需要修改的 YAML 放在 GitHub，用固定版本的網址直接套用。
> - 不需要 `git clone`，也不需要用 `sed` 改檔。
> - 需要換成你自己環境的值，在建立檔案的當下就填好，之後不再更動。

整份手冊就這一個檔案，請由上往下依序做：

| 章節 | 內容 |
|---|---|
| 1～5 | 架構、元件、前置需求、要替換的值、放在 GitHub 的檔案 |
| 階段 0～2 | control plane、Namespace 與 Secret、Operator |
| 階段 3～5 | 儲存、指標收集、log 收集 |
| 階段 6 | AI agent |
| 階段 7 | 告警 |
| 階段 8 | Perses 面板 |
| 階段 9 | 總驗收 |
| 選用驗證 | promgo、logapp、故障測試、假的 kernel 錯誤，不屬於平台 |
| 附錄 A～D | 疑難排解、已知限制、移除平台、會寄信的事件 |

---

# 1. 架構與資料流

![AI 可觀測平台架構圖](https://raw.githubusercontent.com/cooloo9871/ai-observability-agent/87968c51fe4ac4d84f0881f5f0bd20cfaf691f08/docs/deploy/architecture.png)

白底實線的方塊是平台的 Pod，綠色的是本專案提供的 Pod。灰底虛線的方塊不是平台的 Pod，而是叢集本身、資料來源或叢集外的服務。左邊的「ai-agent 的 /metrics」和右邊的 ai-agent 是同一個 Pod。

圖上的編號對應下面的步驟：

1. VMAgent 從 kube-state-metrics、node-exporter、kubelet、control plane 元件、Node Problem Detector 和 ai-agent 抓指標，存進 VMSingle。
2. VLAgent 收集每個容器的 log，存進 VLSingle。Node Problem Detector 的 `kernel-log` 容器會把節點的 kernel log 印出來，所以 kernel log 也會一起收進去。
3. k8s-state-collector 每分鐘讀一次 K8s API，把資源狀態和 Events 存進 VLSingle。它只有 `get`、`list` 權限，不讀 Secret 和 ConfigMap。Node Problem Detector 寫進 K8s API 的 Node condition 和 Event 也是這樣進來的。
4. vmalert-logs 每分鐘查一次 VLSingle，算出各容器的 error log 筆數，當成指標存回 VMSingle。
5. vmalert 每 30 秒查一次 VMSingle，把 recording rule 的結果寫回去，觸發的告警送給 VMAlertmanager。
6. VMAlertmanager 把 `critical` 和 `warning` 告警用 webhook 轉給 ai-agent。
7. ai-agent 查相關資料，全部只讀不寫：
   - VMSingle 的指標
   - VLSingle 的 log，以及 k8s-state-collector 存進去的資源狀態和 Events
   - vmalert 的規則內容
8. ai-agent 把資料交給 LLM 找原因。LLM 需要更多資料時，會請 ai-agent 再查，也就是回到第 7 步。
9. ai-agent 透過 Gmail SMTP 寄一封信，寫明問題、原因和修正方法。
10. 平台自己壞掉時，VMAlertmanager 不經過 ai-agent，直接透過 Gmail SMTP 寄信（圖上的紅色虛線）。

補充：

- ai-agent 不讀 K8s API 上的資源。它只讀 API server 的 OpenAPI schema，用來檢查信裡建議的指令欄位對不對。
- 除了告警，ai-agent 每小時也會主動巡檢一次。會寄信的事件全部列在[附錄 D](#alert-list)。
- Perses 是面板，從 VMSingle 和 VLSingle 讀資料（圖上的虛線），使用者用瀏覽器看。它不在告警流程內，所以沒有編號。
- VictoriaMetrics Operator 依照 VM*、VL* 這些資源，建立並管理對應的 Pod。它不在資料流內，所以圖上沒有連線，也沒有編號。

> **第 10 步的告警**名稱都以 `AIAgent` 開頭，共六種：ai-agent 停止、LLM 不能用、分析一直失敗、寄信失敗、告警處理不完、叢集名稱設錯。條件見[附錄 D.3](#alert-list)。
>
> VMAgent 平常就會抓 ai-agent 的 `/metrics`，所以能發現這些狀況。

# 2. 元件

所有元件都在 `monitoring` namespace，只有 control plane 的三個 Service 和 scrape 在 `kube-system`，kube-apiserver 的 scrape 在 `default`。

| 元件 | 用途 | 版本 | 種類 | Port |
|---|---|---|---|---|
| VictoriaMetrics Operator | 管理下面所有 `VM*`、`VL*` 資源 | Helm chart `victoria-metrics-operator` 0.69.0（operator v0.76.0） | Deployment | 8080（指標）、9443（webhook） |
| VMSingle | 儲存和查詢指標，保留 30 天 | victoria-metrics v1.157.0 | Deployment + PVC 50Gi | 8429；Service 另有別名 8428 指到同一個 port；NodePort 30080 |
| VMAgent | 抓指標，寫進 VMSingle | vmagent v1.157.0 | Deployment | 8429 |
| kube-state-metrics | K8s 物件狀態的指標 | v2.21.0 | Deployment | 8080、8081 |
| node-exporter | 節點硬體和作業系統的指標 | v1.9.1 | DaemonSet（hostNetwork） | 9100 |
| VLSingle | 儲存和查詢 log，保留 7 天 | victoria-logs v1.55.0 | Deployment + PVC 20Gi | 9428；NodePort 30081 |
| VLAgent | 收集每個節點上的容器 log | vlagent v1.55.0 | DaemonSet | 9429 |
| ai-agent | 收告警、查資料、問 LLM、寄信 | `ghcr.io/cooloo9871/ai-observability-agent:0.1.19` | Deployment（只能 1 個副本） | 8080 |
| k8s-state-collector | 把 K8s 資源狀態和 Events 送進 VLSingle | 同上，0.1.19 | Deployment | 無 |
| Node Problem Detector | 把節點的 kernel 問題寫成 Node condition 和 Event；`kernel-log` 容器印出 kernel log | node-problem-detector v1.37.0；`kernel-log` 用 ai-agent 映像檔 0.1.19 | DaemonSet（privileged） | 20257（指標） |
| VMAlertmanager | 告警分組和路由 | alertmanager v0.34.2 | StatefulSet | 9093 |
| vmalert | 對 VMSingle 執行 recording rule 和告警規則 | vmalert v1.157.0 | Deployment | 8080 |
| vmalert-logs | 對 VLSingle 執行 log 規則 | vmalert v1.157.0 | Deployment | 8080 |
| Perses | 面板 | Helm chart `perses` 0.24.1（Perses v0.55.1，sidecar `k8s-sidecar` 2.14.3） | StatefulSet + PVC 1Gi | 8080；NodePort 30808 |
| percli | Perses 的命令列工具，裝在你的工作機上 | 0.55.1 | 執行檔 | 無 |

> `VM*`、`VL*` 元件的映像檔版本由 Operator v0.76.0 決定，所以只要固定 Helm chart 版本，這些版本就固定了。每個由 Operator 管理的 Pod 另外會有一個 `config-reloader` 容器（v0.76.0）。

我們的 lab 是 kubeadm 建的 Kubernetes v1.35.0，3 台 control plane、3 台 worker，containerd，網路用 Cilium（取代 kube-proxy），StorageClass 是 `local-path`。

# 3. 前置需求

| 項目 | 需求 |
|---|---|
| Kubernetes | kubeadm 建立的叢集，v1.35。其他版本可能要調整階段 0 和面板 |
| 權限 | 一台有 `kubectl` 的工作機，具備 cluster-admin 權限；階段 0 需要每台 control plane 節點的 `sudo` |
| Helm | v3（我們用 v3.20.0） |
| 工作機 | 有 `curl`、`tar`、`jq`，而且連得到 `raw.githubusercontent.com` 和 `codeload.github.com` |
| StorageClass | 能動態建立 PVC。共需要 71Gi（50Gi + 20Gi + 1Gi） |
| 網路 | 節點能拉 `registry.k8s.io`、`quay.io`、`docker.io`、`ghcr.io` 的映像檔；Pod 能連到 `smtp.gmail.com:587` 和你的 LLM |
| NodePort | 30080、30081、30808 沒有被占用，而且你的瀏覽器連得到節點 |
| Pod Security | `monitoring` namespace 不能強制 `baseline` 或 `restricted`。node-exporter 要用 hostNetwork，Node Problem Detector 要用 privileged |
| LLM | 相容 OpenAI API，而且模型**支援 tool calling** |
| Gmail | 一個開啟兩步驟驗證的 Gmail 帳號，用來寄信 |

這份文件只涵蓋單一叢集。要把其他叢集的資料送進來，請看 [ai-observability-agent 的 README](https://github.com/cooloo9871/ai-observability-agent#add-another-cluster)。

# 4. 需要換成你自己環境的值

建立檔案時就把值換好。**文件後面沒有任何「回頭修改」的步驟**，所以這張表是唯一需要對照的地方。

| 值 | 文件裡的寫法 | 出現的位置 |
|---|---|---|
| 叢集名稱 | `victoria-lab` | 4.1 的 `vmagent.yaml`（`externalLabels.cluster`）、6.2 的 `ai-agent-settings.yaml`（兩個 `CLUSTER_NAME`）。**三處必須完全一樣** |
| StorageClass | `local-path` | 3.1 的 `vmsingle.yaml`、3.2 的 `vlsingle.yaml`；8.1 的 `perses-values.yaml` |
| LLM 網址 | `https://<LLM_HOST>/api` | 6.2 的 `ai-agent-settings.yaml`（`LLM_URL`） |
| LLM 模型名稱 | `local-main` | 6.2 的 `ai-agent-settings.yaml`（`LLM_MODEL`） |
| LLM API key | 執行指令時輸入，不寫進檔案 | 階段 1，Secret `ai-agent-llm` |
| 寄件的 Gmail 信箱 | `<SMTP_USER>` | 6.2 的 `ai-agent-settings.yaml`（`SMTP_USER`）；7.2 的 `vmalertmanagerconfig.yaml`（`from`、`auth_username`） |
| 收件信箱 | `<MAIL_TO>` | 6.2 的 `ai-agent-settings.yaml`（`MAIL_TO`）；7.2 的 `vmalertmanagerconfig.yaml`（`to`） |
| Gmail 應用程式密碼 | 執行指令時輸入，不寫進檔案 | 階段 1，Secret `alertmanager-gmail-auth` |
| 節點位址 | `<NODE_IP>` | 瀏覽器網址、`curl`、`percli login`。任何一台節點的 IP 都可以 |
| control plane 節點 | 每一台都要做 | 階段 0 |
| 環境說明（選填） | 「這是測試用的 Kubernetes lab」等兩行 | 6.1 下載的 `knowledge.md`。寫給 AI 看的，請改成你的環境 |

`LLM_URL` 常見的寫法：

| LLM server | `LLM_URL` |
|---|---|
| Open WebUI | `https://<LLM_HOST>/api` |
| vLLM | `http://<LLM_HOST>:8000/v1` |
| Ollama | `http://<LLM_HOST>:11434/v1` |

先建立一個工作目錄，後面所有檔案都放在這裡。目錄名稱可以自己取，但**後面每個階段的指令都要在這個目錄裡執行**，因為指令裡的檔名都是相對路徑：

```bash
$ mkdir -p ~/observability && cd ~/observability
```

> 套用任何檔案之前，可以在工作目錄裡用這個指令確認沒有漏掉還沒換的值。沒有輸出才是對的：
> ```bash
> $ grep -rn -E '<(LLM_HOST|SMTP_USER|MAIL_TO)>' .
> ```

# 5. 放在 GitHub 的檔案

下面這些 YAML 很長，而且不需要填任何值，所以沒有寫在文件裡，而是放在 [cooloo9871/ai-observability-agent](https://github.com/cooloo9871/ai-observability-agent)。每個階段會用網址直接套用，**不需要 clone**。

| 用在 | 檔案 | 版本 | 部署什麼 |
|---|---|---|---|
| 4.2 | `platform/kube-state-metrics.yaml` | commit `f9edb67` | kube-state-metrics v2.21.0 和它的 RBAC、Service |
| 6.1 | `config/queries.toml`、`knowledge.md`、`runbook.md` | `v0.1.19` | ai-agent 的查詢範本、環境說明、修復手冊，組成 ConfigMap `ai-agent-config` |
| 6.5 | `node-problem-detector/node-problem-detector.yaml` | `v0.1.19` | Node Problem Detector 的 DaemonSet、RBAC、VMPodScrape |
| 7.3 | `platform/vmrule-k8s.yaml`、`vmrule-apiserver.yaml`、`vmrule-node-exporter.yaml` | commit `f9edb67` | 面板要用的 recording rule，共 40 條 |
| 7.4 | `alerting/vmrule-generic.yaml`、`vmrule-logs.yaml` | `v0.1.19` | 33 條告警規則，以及統計 error log 的規則 |
| 8.5 | `perses/dashboards/` 裡的 23 個 YAML | commit `f9edb67` | Perses 的 23 個面板 |
| 選用 C、D | `tests/faulty-apps.yaml`、`tests/node-kernel-error.yaml` | `v0.1.19` | 測試用的故障服務 |

- 標 `v0.1.19` 的檔案是 ai-observability-agent 這個版本原本就有的，和 ai-agent 的映像檔版本一致。
- 標 commit 的檔案是配合這份手冊新增的，還沒有包含在任何版本裡，所以固定在一個 commit。
- 兩種網址的內容都不會變動。

---

# 階段 0：讓 control plane 元件開放指標

kubeadm 預設讓 kube-controller-manager、kube-scheduler 和 etcd 的指標只聽 `127.0.0.1`，VMAgent 抓不到。這是**叢集本身的設定**，不是這份文件部署的東西，所以放在最前面，做一次就好。

最終設定只有三項，寫成 kubeadm 的 `ClusterConfiguration`（`v1beta4`，Kubernetes 1.31 以上）是這樣：

```yaml
apiVersion: kubeadm.k8s.io/v1beta4
kind: ClusterConfiguration
controllerManager:
  extraArgs:
    - name: bind-address
      value: 0.0.0.0                    # 預設 127.0.0.1，VMAgent 抓不到
scheduler:
  extraArgs:
    - name: bind-address
      value: 0.0.0.0
etcd:
  local:
    extraArgs:
      - name: listen-metrics-urls
        value: http://0.0.0.0:2381      # 2381 只提供指標，純 HTTP
```

## 情況一：還沒建立叢集

把上面三段放進 `kubeadm init --config` 用的設定檔，叢集一建好就是最終狀態，不需要改任何檔案。這個階段可以直接跳到「檢查」。

## 情況二：叢集已經在執行

老實說，這種情況**一定要改一次每台 control plane 節點上的檔案**，沒有辦法只用 `kubectl apply` 完成。要做兩件事：

**1. 更新 `kubeadm-config`**，以後 `kubeadm upgrade` 才不會把設定改回去。把上面三段加進 `ClusterConfiguration`，原有的其他設定都保留：

```bash
$ kubectl -n kube-system edit cm kubeadm-config
```

**2. 在每一台 control plane 節點**，編輯三個 static Pod 檔案，讓下面這三行變成這樣：

| 檔案 | 這一行的最終內容 |
|---|---|
| `/etc/kubernetes/manifests/kube-controller-manager.yaml` | `    - --bind-address=0.0.0.0` |
| `/etc/kubernetes/manifests/kube-scheduler.yaml` | `    - --bind-address=0.0.0.0` |
| `/etc/kubernetes/manifests/etcd.yaml` | `    - --listen-metrics-urls=http://0.0.0.0:2381` |

```bash
$ sudo nano /etc/kubernetes/manifests/kube-controller-manager.yaml
$ sudo nano /etc/kubernetes/manifests/kube-scheduler.yaml
$ sudo nano /etc/kubernetes/manifests/etcd.yaml
```

存檔後 kubelet 會自動重啟這三個 Pod，不用重啟 kubelet。請一台做完、確認正常，再做下一台。

> - 2381 是純 HTTP，只提供指標，不需要憑證，也沒有驗證。請用防火牆限制只有叢集內部能連。
> - 10257、10259 是 HTTPS，需要 ServiceAccount token 才能讀。

## 檢查

在每一台 control plane 節點執行：

```bash
$ sudo grep -h -E 'bind-address|listen-metrics-urls' /etc/kubernetes/manifests/kube-controller-manager.yaml /etc/kubernetes/manifests/kube-scheduler.yaml /etc/kubernetes/manifests/etcd.yaml
    - --bind-address=0.0.0.0
    - --bind-address=0.0.0.0
    - --listen-metrics-urls=http://0.0.0.0:2381

$ sudo ss -lnt | grep -E ':(10257|10259|2381) '
LISTEN 0      4096               *:10259            *:*
LISTEN 0      4096               *:10257            *:*
LISTEN 0      4096               *:2381             *:*
```

三個 port 都要是 `*`，不能是 `127.0.0.1`。

沒辦法登入每一台節點時，改用 kubectl 檢查：

```bash
# 應該是 control plane 節點數的兩倍
$ kubectl -n kube-system get pod -l 'component in (kube-controller-manager,kube-scheduler)' -o yaml | grep -c -- '- --bind-address=0.0.0.0'
6

# 應該等於 control plane 節點數
$ kubectl -n kube-system get pod -l component=etcd -o yaml | grep -c -- '- --listen-metrics-urls=http://0.0.0.0:2381'
3
```

---

# 階段 1：Namespace 與 Secret

階段 6 的 ai-agent 和階段 7 的 VMAlertmanager 都要用到這兩個 Secret，所以先建立。

## 1.1 建立 namespace

建立 `namespace.yaml`：

```yaml
apiVersion: v1
kind: Namespace
metadata:
  name: monitoring
```

```bash
# namespace 已經存在就跳過這一步
$ kubectl apply -f namespace.yaml
namespace/monitoring created
```

## 1.2 取得 Gmail 應用程式密碼

ai-agent 和 VMAlertmanager 都用 Gmail 的 SMTP 寄信，需要一組 Google 應用程式密碼。

1. 登入 Gmail 後，點選右上角的頭像，再點選下方的「管理你的 Google 帳戶」

![image](https://hackmd.io/_uploads/Bk-iTNDweg.png)

2. 選擇左側的「安全性」選單，確認「兩步驟驗證」有開啟

![image](https://hackmd.io/_uploads/S1_QnzDDgg.png)

3. 到最上方的搜尋框內輸入：「應用」，選擇下方出現的「應用程式密碼」

![image](https://hackmd.io/_uploads/ryt82GDwxg.png)

4. 登入後，輸入「官網SMTP」後建立（可自行取名，但不要含特殊符號）

![image](https://hackmd.io/_uploads/HJRY2GDvlg.png)

5. 把畫面上的 16 個字元複製下來，下一步會用到。

## 1.3 建立兩個 Secret

密碼用 `read` 輸入，不會留在 shell 的歷史紀錄裡。Secret 已經存在（例如移除平台時留下的）就跳過這一步，直接做下面的檢查。

```bash
# Gmail 應用程式密碼：16 個字元，不要有空格
$ read -rsp 'Gmail app password: ' P && echo
$ kubectl -n monitoring create secret generic alertmanager-gmail-auth --from-literal=password="$P"; unset P
secret/alertmanager-gmail-auth created

# LLM 的 API key（LLM 不需要 key 時，隨便輸入一段文字）
$ read -rsp 'LLM API key: ' K && echo
$ kubectl -n monitoring create secret generic ai-agent-llm --from-literal=api-key="$K"; unset K
secret/ai-agent-llm created
```

| Secret | Key | 誰會用 |
|---|---|---|
| `alertmanager-gmail-auth` | `password` | ai-agent（寄分析信）、VMAlertmanager（直接寄平台自己的告警） |
| `ai-agent-llm` | `api-key` | ai-agent |

## 檢查

```bash
$ kubectl -n monitoring get secret ai-agent-llm alertmanager-gmail-auth
NAME                      TYPE     DATA   AGE
ai-agent-llm              Opaque   1      10s
alertmanager-gmail-auth   Opaque   1      25s
```

---

# 階段 2：VictoriaMetrics Operator

Operator 會安裝所有 `VM*`、`VL*` 的 CRD，後面每個階段都要用到，所以排在最前面。Operator 預設會把 Prometheus Operator 的物件複製成 `VM*` 資源。別人的告警規則和路由不該由這個平台執行，所以關掉這兩種。裝過 kube-prometheus 或這個 Operator 的叢集，先看 [Prometheus 物件的轉換](prometheus-conversion.md)。

建立 `vmo-values.yaml`：

```yaml
extraArgs:
  controller.disableReconcileFor: PrometheusRule,AlertmanagerConfig
operator:
  enable_converter_ownership: true    # 原物件刪除時，複製品一起刪除
```

```bash
$ helm repo add vm https://victoriametrics.github.io/helm-charts/

$ helm repo update

$ helm install vmo vm/victoria-metrics-operator --version 0.69.0 -n monitoring -f vmo-values.yaml
```

## 檢查

```bash
$ kubectl -n monitoring rollout status deploy/vmo-victoria-metrics-operator
deployment "vmo-victoria-metrics-operator" successfully rolled out

$ kubectl -n monitoring get pod
NAME                                             READY   STATUS    RESTARTS   AGE
vmo-victoria-metrics-operator-588bb6f6cf-v7mmw   1/1     Running   0          33s

$ kubectl get crd -o name | grep -c operator.victoriametrics.com
27
```

Pod 要是 `Running`，CRD 要有 27 個，才能繼續。

---

# 階段 3：儲存

先確認 StorageClass 的名稱：

```bash
$ kubectl get sc
NAME                   PROVISIONER             RECLAIMPOLICY   VOLUMEBINDINGMODE      ALLOWVOLUMEEXPANSION   AGE
local-path (default)   rancher.io/local-path   Delete          WaitForFirstConsumer   false                  68d
```

## 3.1 VMSingle（儲存指標）

* VMSingle 只負責儲存和查詢，不會主動去抓指標。

建立 `vmsingle.yaml`：

```yaml
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMSingle
metadata:
  name: vmsingle
  namespace: monitoring
spec:
  retentionPeriod: "30d"
  storage:
    storageClassName: local-path       # 換成你叢集裡的 StorageClass 名稱
    accessModes:
      - ReadWriteOnce
    resources:
      requests:
        storage: 50Gi
  serviceSpec:
    spec:
      type: NodePort
      ports:
        - name: http
          port: 8429
          targetPort: 8429
          nodePort: 30080
```

```bash
$ kubectl apply -f vmsingle.yaml
```

> VMSingle 只聽 8429 一個 port。Operator 建立的 Service `vmsingle-vmsingle` 另外開了 8428 當別名，指到同一個 port，所以兩個都能用。這份文件的習慣是：
> - 元件之間寫入和查詢：`http://vmsingle-vmsingle.monitoring.svc:8428`
> - Perses 的 datasource：`http://vmsingle-vmsingle.monitoring.svc:8429`
> - 瀏覽器：`http://<NODE_IP>:30080`

## 3.2 VLSingle（儲存 log）

* `VLSingle` 是存 log 的資料庫。Operator 會為它建立一個 Deployment。

建立 `vlsingle.yaml`：

```yaml
apiVersion: operator.victoriametrics.com/v1
kind: VLSingle
metadata:
  name: vlsingle
  namespace: monitoring
spec:
  retentionPeriod: "7d"
  storage:
    storageClassName: local-path       # 換成你叢集裡的 StorageClass 名稱
    accessModes:
      - ReadWriteOnce
    resources:
      requests:
        storage: 20Gi
  serviceSpec:
    spec:
      type: NodePort
      ports:
        - name: http
          port: 9428
          targetPort: 9428
          nodePort: 30081
```

```bash
$ kubectl apply -f vlsingle.yaml
```

## 檢查

```bash
$ kubectl -n monitoring get vmsingle
NAME       STATUS        AGE
vmsingle   operational   40s

$ kubectl -n monitoring get vlsingle -o custom-columns=NAME:.metadata.name,STATUS:.status.updateStatus
NAME       STATUS
vlsingle   operational

$ kubectl -n monitoring get pod | grep -E 'vmsingle|vlsingle'
vlsingle-vlsingle-5cf9d86664-84kv8               1/1     Running   0          45s
vmsingle-vmsingle-6547bdb6bd-5p5ql               1/1     Running   0          60s

$ kubectl -n monitoring get pvc
NAME                STATUS   VOLUME                                     CAPACITY   ACCESS MODES   STORAGECLASS   VOLUMEATTRIBUTESCLASS   AGE
vlsingle-vlsingle   Bound    pvc-41cd35b0-d8df-4d80-8221-5381df32ce66   20Gi       RWO            local-path     <unset>                 45s
vmsingle-vmsingle   Bound    pvc-07ad3be6-e281-45b2-bce6-2a8a279224d3   50Gi       RWO            local-path     <unset>                 60s
```

* 瀏覽器開 `http://<NODE_IP>:30080`，點選 vmui，可以看到 VictoriaMetrics 的介面。現在還沒有資料。

![image](https://hackmd.io/_uploads/H1PTil0oMe.png)

---

# 階段 4：收集指標

## 4.1 VMAgent

* 抓指標這件事交給 VMAgent，再搭配 `VMServiceScrape`、`VMNodeScrape`、`VMPodScrape` 告訴它要抓哪些目標。
* `selectAllByDefault` 讓 VMAgent 去所有 namespace 找這些 scrape 資源。後面部署的 ai-agent 也靠這個設定才會被抓到，少了它會收到誤報的 `AIAgentDown`。

> `externalLabels.cluster` **一定要加**。社群面板每個查詢都帶 `{cluster="$cluster"}`，告警規則也都依 `cluster` 分組。沒有這個 label，面板沒資料，告警信也不知道是哪個叢集。

建立 `vmagent.yaml`：

```yaml
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMAgent
metadata:
  name: vmagent
  namespace: monitoring
spec:
  selectAllByDefault: true
  scrapeInterval: 30s
  externalLabels:
    cluster: victoria-lab          # 叢集名稱：換成你的名稱，必須和 ai-agent-settings.yaml 的 CLUSTER_NAME 一樣
  remoteWrite:
    - url: "http://vmsingle-vmsingle.monitoring.svc:8428/api/v1/write"
```

```bash
$ kubectl apply -f vmagent.yaml

$ kubectl -n monitoring get vmagent
NAME      SHARDS COUNT   REPLICA COUNT   STATUS        AGE
vmagent   1                              operational   30s
```

> 剛套用時 `STATUS` 可能是空白或 `expanding`，等幾十秒再查一次。4.4、4.5 的檢查也一樣。

> Operator 會自動幫它管理的元件（VMSingle、VMAgent、VLSingle，以及之後的 vmalert、VMAlertmanager）建立 `VMServiceScrape`，幫 VLAgent 建立 `VMPodScrape`。這些不用自己寫。

## 4.2 kube-state-metrics（K8s 物件狀態指標）

* 提供 `kube_pod_*`、`kube_deployment_*`、`kube_pod_owner` 等指標。workload、namespace、Pod 的面板和大部分告警規則都靠它。

kube-state-metrics 的 manifest 不需要修改，直接從 GitHub 套用：[`platform/kube-state-metrics.yaml`](https://github.com/cooloo9871/ai-observability-agent/blob/f9edb67cc436610926844c4c5056d72c20b3bf5a/platform/kube-state-metrics.yaml)。
它部署 ServiceAccount、ClusterRole、ClusterRoleBinding、Deployment（映像檔 `registry.k8s.io/kube-state-metrics/kube-state-metrics:v2.21.0`）和 Service（port 8080、8081），都在 `monitoring`。

建立 `ksm-scrape.yaml`：

```yaml
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMServiceScrape
metadata:
  name: kube-state-metrics
  namespace: monitoring
spec:
  selector:
    matchLabels:
      app.kubernetes.io/name: kube-state-metrics
  endpoints:
    - port: http-metrics
      path: /metrics
      interval: 30s
      honorLabels: true                # 必加，保留指標原本的 namespace / pod label
    - port: telemetry
      path: /metrics
      interval: 30s
```

```bash
$ kubectl apply -f https://raw.githubusercontent.com/cooloo9871/ai-observability-agent/f9edb67cc436610926844c4c5056d72c20b3bf5a/platform/kube-state-metrics.yaml

$ kubectl apply -f ksm-scrape.yaml
```

## 4.3 node-exporter（節點硬體和作業系統指標）

> 面板和 recording rule 都寫 `job="node-exporter"`，所以 scrape 要把 `job` 固定成這個值。

建立 `node-exporter.yaml`：

```yaml
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: node-exporter
  namespace: monitoring
  labels:
    app.kubernetes.io/name: node-exporter
spec:
  selector:
    matchLabels:
      app.kubernetes.io/name: node-exporter
  template:
    metadata:
      labels:
        app.kubernetes.io/name: node-exporter
    spec:
      hostNetwork: true
      hostPID: true
      tolerations:
        - operator: Exists             # 連 control-plane 有 taint 的節點也跑
      containers:
        - name: node-exporter
          image: quay.io/prometheus/node-exporter:v1.9.1
          args:
            - --path.procfs=/host/proc
            - --path.sysfs=/host/sys
            - --path.rootfs=/host/root
            - --web.listen-address=:9100
            - --collector.filesystem.mount-points-exclude=^/(dev|proc|sys|var/lib/docker/.+|var/lib/kubelet/.+)($|/)
          ports:
            - name: metrics
              containerPort: 9100
              protocol: TCP
          resources:
            requests:
              cpu: 10m
              memory: 24Mi
            limits:
              memory: 128Mi
          securityContext:
            runAsNonRoot: true
            runAsUser: 65534
          volumeMounts:
            - name: proc
              mountPath: /host/proc
              readOnly: true
            - name: sys
              mountPath: /host/sys
              readOnly: true
            - name: root
              mountPath: /host/root
              mountPropagation: HostToContainer
              readOnly: true
      volumes:
        - name: proc
          hostPath:
            path: /proc
        - name: sys
          hostPath:
            path: /sys
        - name: root
          hostPath:
            path: /
---
apiVersion: v1
kind: Service
metadata:
  name: node-exporter
  namespace: monitoring
  labels:
    app.kubernetes.io/name: node-exporter
spec:
  clusterIP: None
  selector:
    app.kubernetes.io/name: node-exporter
  ports:
    - name: metrics
      port: 9100
      targetPort: 9100
```

建立 `node-scrape.yaml`：

```yaml
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMServiceScrape
metadata:
  name: node-exporter
  namespace: monitoring
spec:
  selector:
    matchLabels:
      app.kubernetes.io/name: node-exporter
  endpoints:
    - port: metrics
      path: /metrics
      interval: 30s
      relabelConfigs:
        - action: replace            # 強制 job=node-exporter
          targetLabel: job
          replacement: node-exporter
```

```bash
$ kubectl apply -f node-exporter.yaml

$ kubectl apply -f node-scrape.yaml
```

## 4.4 kubelet

每個節點的 kubelet 有三個指標路徑，各用一個 `VMNodeScrape`。

* `/metrics/cadvisor`：每個容器的 CPU、記憶體、網路用量

建立 `vmnode-cadvisor.yaml`：

```yaml
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMNodeScrape
metadata:
  name: kubelet-cadvisor
  namespace: monitoring
spec:
  scheme: https
  port: "10250"
  path: /metrics/cadvisor
  bearerTokenFile: /var/run/secrets/kubernetes.io/serviceaccount/token
  tlsConfig:
    insecureSkipVerify: true
  relabelConfigs:
    - action: replace
      targetLabel: job
      replacement: cadvisor
```

* `/metrics`：kubelet 自己的指標

建立 `vmnode-kubelet.yaml`：

```yaml
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMNodeScrape
metadata:
  name: kubelet
  namespace: monitoring
spec:
  scheme: https
  port: "10250"
  path: /metrics
  bearerTokenFile: /var/run/secrets/kubernetes.io/serviceaccount/token
  tlsConfig:
    insecureSkipVerify: true
  relabelConfigs:
    - action: replace
      targetLabel: job
      replacement: kubelet
```

* `/metrics/probes`：probe 成功和失敗的次數，告警規則 `LivenessProbeFailing` 會用到

建立 `vmnode-probes.yaml`：

```yaml
# kubelet 的 probe 結果（成功、失敗次數），供 LivenessProbeFailing 使用
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMNodeScrape
metadata:
  name: kubelet-probes
  namespace: monitoring
spec:
  scheme: https
  port: "10250"
  path: /metrics/probes
  honorLabels: true                  # 保留指標原本的 namespace / pod label
  bearerTokenFile: /var/run/secrets/kubernetes.io/serviceaccount/token
  tlsConfig:
    insecureSkipVerify: true
  relabelConfigs:
    - action: replace
      targetLabel: job
      replacement: kubelet-probes
  metricRelabelConfigs:
    - action: keep
      sourceLabels: [__name__]
      regex: prober_probe_total
```

```bash
$ kubectl apply -f vmnode-cadvisor.yaml

$ kubectl apply -f vmnode-kubelet.yaml

$ kubectl apply -f vmnode-probes.yaml

$ kubectl -n monitoring get vmnodescrape
NAME               AGE   STATUS        SYNC ERROR
kubelet            12s   operational
kubelet-cadvisor   15s   operational
kubelet-probes     9s    operational
```

## 4.5 control plane 元件

這一節需要階段 0 已經完成。

* kube-apiserver：用內建的 `kubernetes` Service

建立 `apiserver-scrape.yaml`：

```yaml
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMServiceScrape
metadata:
  name: kube-apiserver
  namespace: default
spec:
  selector:
    matchLabels:
      component: apiserver
      provider: kubernetes
  endpoints:
    - port: https
      scheme: https
      path: /metrics
      interval: 30s
      bearerTokenFile: /var/run/secrets/kubernetes.io/serviceaccount/token
      tlsConfig:
        insecureSkipVerify: true
      relabelConfigs:
        - action: replace
          targetLabel: job
          replacement: kube-apiserver
```

* kube-controller-manager 和 kube-scheduler：各建立一個 headless Service 指到 static Pod，再用 `VMServiceScrape` 去抓

建立 `controlplane-scrape.yaml`：

```yaml
apiVersion: v1
kind: Service
metadata:
  name: kube-controller-manager-metrics
  namespace: kube-system
  labels:
    app.kubernetes.io/name: kube-controller-manager
spec:
  clusterIP: None
  selector:
    component: kube-controller-manager
  ports:
    - name: https-metrics
      port: 10257
      targetPort: 10257
---
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMServiceScrape
metadata:
  name: kube-controller-manager
  namespace: kube-system
spec:
  selector:
    matchLabels:
      app.kubernetes.io/name: kube-controller-manager
  endpoints:
    - port: https-metrics
      scheme: https
      path: /metrics
      interval: 30s
      bearerTokenFile: /var/run/secrets/kubernetes.io/serviceaccount/token
      tlsConfig:
        insecureSkipVerify: true
      relabelConfigs:
        - action: replace
          targetLabel: job
          replacement: kube-controller-manager
---
apiVersion: v1
kind: Service
metadata:
  name: kube-scheduler-metrics
  namespace: kube-system
  labels:
    app.kubernetes.io/name: kube-scheduler
spec:
  clusterIP: None
  selector:
    component: kube-scheduler
  ports:
    - name: https-metrics
      port: 10259
      targetPort: 10259
---
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMServiceScrape
metadata:
  name: kube-scheduler
  namespace: kube-system
spec:
  selector:
    matchLabels:
      app.kubernetes.io/name: kube-scheduler
  endpoints:
    - port: https-metrics
      scheme: https
      path: /metrics
      interval: 30s
      bearerTokenFile: /var/run/secrets/kubernetes.io/serviceaccount/token
      tlsConfig:
        insecureSkipVerify: true
      relabelConfigs:
        - action: replace
          targetLabel: job
          replacement: kube-scheduler
```

* etcd

建立 `etcd-scrape.yaml`：

```yaml
apiVersion: v1
kind: Service
metadata:
  name: etcd-metrics
  namespace: kube-system
  labels:
    app.kubernetes.io/name: etcd
spec:
  clusterIP: None
  selector:
    component: etcd
  ports:
    - name: http-metrics
      port: 2381
      targetPort: 2381
---
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMServiceScrape
metadata:
  name: etcd
  namespace: kube-system
spec:
  selector:
    matchLabels:
      app.kubernetes.io/name: etcd
  endpoints:
    - port: http-metrics
      scheme: http
      path: /metrics
      interval: 30s
      relabelConfigs:
        - action: replace
          targetLabel: job
          replacement: etcd
```

```bash
$ kubectl apply -f apiserver-scrape.yaml

$ kubectl apply -f controlplane-scrape.yaml

$ kubectl apply -f etcd-scrape.yaml

$ kubectl -n kube-system get vmservicescrape
NAME                      AGE   STATUS        SYNC ERROR
etcd                      8s    operational
kube-controller-manager   12s   operational
kube-scheduler            12s   operational
```

## 檢查

等 2 到 3 分鐘，再查每個 `job` 有幾個目標是正常的：

```bash
$ curl -s 'http://<NODE_IP>:30080/api/v1/query' --data-urlencode 'query=count by (job) (up == 1)' | jq -r '.data.result[] | "\(.metric.job)\t\(.value[1])"' | sort
cadvisor	6
etcd	3
kube-apiserver	3
kube-controller-manager	3
kubelet	6
kubelet-probes	6
kube-scheduler	3
kube-state-metrics	2
node-exporter	6
vlsingle-vlsingle	1
vmagent-vmagent	1
vmagent-vmagent-reloader-http	1
vmsingle-vmsingle	1
```

* `cadvisor`、`kubelet`、`kubelet-probes`、`node-exporter` 的數字要等於節點數（我們是 6）。
* `etcd`、`kube-apiserver`、`kube-controller-manager`、`kube-scheduler` 的數字要等於 control plane 節點數（我們是 3）。
* 數字比較少，但 `up == 0` 查不到東西，代表目標還沒全部被發現，再等一分鐘。查得到才回去檢查階段 0。
* `kube-state-metrics` 是 2，因為它有兩個 port。
* 叢集裡原本就有 VMServiceScrape、VMPodScrape，或 prometheus-operator 的 ServiceMonitor、PodMonitor（Operator 會自動轉換）時，清單會多出它們的 `job`；原有的 VMRule 也會被 vmalert 執行，出現在階段 7 的清單。這是 `selectAllByDefault` 的結果。

確認每筆指標都帶有叢集名稱：

```bash
$ curl -s 'http://<NODE_IP>:30080/api/v1/query' --data-urlencode 'query=count by (cluster) (up)' | jq -c '.data.result[].metric'
{"cluster":"victoria-lab"}
```

也可以在 vmui 用查詢確認：

* kube-state-metrics：`kube_deployment_spec_replicas{namespace="monitoring"}`，`monitoring` 裡每個 Deployment 的副本數

![image](https://hackmd.io/_uploads/ryWXWXag7e.png)

> 這張圖當時查的是 `deployment="dep-promgo"`。promgo 現在是選用的範例，要到最後的「選用驗證」才會部署，所以這裡改查 `monitoring`。

* node-exporter：`count(node_cpu_seconds_total{mode="idle"}) by (instance)`，每個節點的 CPU 數量

![image](https://hackmd.io/_uploads/rkfj9V6eXe.png)

* cAdvisor：`container_memory_working_set_bytes{container!=""}`，所有容器的記憶體用量

![image](https://hackmd.io/_uploads/HyzIkWRifl.png)

* kubelet：`up{job="kubelet"}`

![image](https://hackmd.io/_uploads/rk-acIRlQg.png)

* control plane：`up{job="kube-apiserver"}`、`up{job="kube-controller-manager"}`、`up{job="kube-scheduler"}`、`up{job="etcd"}`，都要是 `1`

![image](https://hackmd.io/_uploads/S1IK1DAl7x.png)
![image](https://hackmd.io/_uploads/Hks9Jv0g7l.png)
![image](https://hackmd.io/_uploads/S15sJvClmg.png)
![image](https://hackmd.io/_uploads/B1JTywAxXe.png)

---

# 階段 5：收集 log

* `VLAgent` 設定 `spec.k8sCollector.enabled: true` 後，Operator 會把它部署成 DaemonSet，並掛載節點上存放容器 log 的目錄。

建立 `vlagent.yaml`：

```yaml
apiVersion: operator.victoriametrics.com/v1
kind: VLAgent
metadata:
  name: vlagent
  namespace: monitoring
spec:
  k8sCollector:
    enabled: true
  remoteWrite:
    - url: "http://vlsingle-vlsingle.monitoring.svc:9428/internal/insert"
  # 讓 DaemonSet 也跑在 control-plane 節點上，收集該節點的 Pod logs
  tolerations:
    - key: node-role.kubernetes.io/control-plane
      operator: Exists
      effect: NoSchedule
```

```bash
$ kubectl apply -f vlagent.yaml
```

## 檢查

```bash
$ kubectl -n monitoring get vlagent
NAME      REPLICA COUNT   STATUS        AGE
vlagent                   operational   25s

$ kubectl -n monitoring get pod -o wide | grep vlagent
```

每個節點都要有一個 `vlagent-vlagent-xxxxx` Pod，狀態是 `Running`。

等一分鐘，確認 VLSingle 已經收到 log：

```bash
$ curl -s 'http://<NODE_IP>:30081/select/logsql/query' --data-urlencode 'query=_time:5m kubernetes.pod_namespace:monitoring | stats count() logs'
{"logs":"76"}
```

* 瀏覽器開 `http://<NODE_IP>:30081/select/vmui`，可以看到 VictoriaLogs 的介面

![image](https://hackmd.io/_uploads/H1lU1z0sfx.png)

* 查詢 `kubernetes.pod_namespace:monitoring`，看得到 `monitoring` 裡各個 Pod 的 log。

---

# 階段 6：AI agent

```
VMAlert ──▶ Alertmanager ──webhook──▶ ai-agent ──▶ Gmail（叢集、對象、問題、原因、解決方法）
                                        │  ▲
                                        ▼  │
              VMSingle（metrics）、VLSingle（log、K8s 狀態）、LLM
                                        ▲
                     K8s API ──▶ k8s-state-collector
```

ai-agent 的特性：

- **通用**：沒有寫死任何服務名稱，新的 workload 部署後自動納入。
- **唯讀**：ai-agent 自己沒有任何 K8s 權限。k8s-state-collector 只有 `get`、`list`，而且不包含 Secret 和 ConfigMap。
- **一個問題一封信**：同一個原因造成的告警會合併。不需要處理的非 critical 告警、Pod 已經被刪除的告警，只寫進 log，不寄信。
- **指令先檢查**：信裡建議的 `kubectl patch` 會先用叢集的 OpenAPI schema 檢查欄位。
- **遮罩**：環境變數的值在離開叢集前就會移除；密碼、token、私鑰、信箱在送給 LLM 或寄信前會遮罩。遮罩是比對格式，不保證能擋下所有格式。
- **LLM 壞掉時**：告警信改成附上收集到的原始資料。

## 6.1 ai-agent 的三個設定檔

| 檔案 | 內容 |
|---|---|
| `knowledge.md` | 寫給 AI 看的環境說明：已知狀況、服務相依關係、哪些現象屬於正常。**請改成你的環境** |
| `queries.toml` | 查詢範本。依對象類型（Pod、workload、Node⋯⋯）執行，不寫死服務名稱 |
| `runbook.md` | 修復做法的通則，會附在給 AI 的提示裡 |

> 這三個檔案都不要寫入密碼。

這三個檔案放在 GitHub 的 [`config/`](https://github.com/cooloo9871/ai-observability-agent/tree/v0.1.19/config)。下載後直接做成 ConfigMap `ai-agent-config`：

```bash
$ for f in queries.toml knowledge.md runbook.md; do curl -fsSLO https://raw.githubusercontent.com/cooloo9871/ai-observability-agent/v0.1.19/config/$f; done

$ nano knowledge.md        # 改成你的環境。原本的內容是「這是測試用的 Kubernetes lab」「儲存使用 local-path」兩行

$ kubectl -n monitoring create configmap ai-agent-config --from-file=knowledge.md --from-file=queries.toml --from-file=runbook.md
configmap/ai-agent-config created
```

## 6.2 連線設定

這個檔案有**六個地方要換成你的值**：兩個 `CLUSTER_NAME`、`LLM_URL`、`LLM_MODEL`、`SMTP_USER`、`MAIL_TO`。

* 叢集名稱必須和 `vmagent.yaml` 的一樣：

```bash
$ kubectl -n monitoring get vmagent vmagent -o jsonpath='{.spec.externalLabels.cluster}{"\n"}'
victoria-lab
```

建立 `ai-agent-settings.yaml`：

```yaml
# ai-agent 的設定。ConfigMap 的值都是字串，所以數字與 true/false 也要加引號
apiVersion: v1
kind: ConfigMap
metadata:
  name: ai-agent-settings
  namespace: monitoring
data:
  # 這個叢集的名稱，必須與 vmagent.yaml 的 externalLabels.cluster 相同；會顯示在信件中
  CLUSTER_NAME: "victoria-lab"
  # 設為 true 時，信件中的 kubectl 會加上 --context <叢集名稱>（kubeconfig 的 context 名稱要與叢集名稱相同）
  KUBECTL_CONTEXT: "false"
  # LLM 的網址，不用加 /chat/completions；必須是叢集內連得到的位址，不能用 localhost
  LLM_URL: "https://<LLM_HOST>/api"
  # 模型名稱，必須支援 tool calling
  LLM_MODEL: "local-main"
  # 監控元件的位置；照這份文件部署就不用改
  VM_URL: "http://vmsingle-vmsingle.monitoring.svc:8428"
  VL_URL: "http://vlsingle-vlsingle.monitoring.svc:9428"
  VMALERT_URL: "http://vmalert-vmalert.monitoring.svc:8080"
  # 寄信用的 SMTP server（STARTTLS），預設是 Gmail；必須與 vmalertmanagerconfig.yaml 的 smarthost 一致
  SMTP_HOST: "smtp.gmail.com"
  SMTP_PORT: "587"
  # 取得應用程式密碼的 Gmail 信箱
  SMTP_USER: "<SMTP_USER>"
  # 保持 false。只有 SMTP server 使用自簽憑證、又拿不到 CA 憑證時才設為 true
  SMTP_TLS_SKIP_VERIFY: "false"
  # 收件信箱，多個用逗號分隔
  MAIL_TO: "<MAIL_TO>"
  # 不想監控的 namespace，用逗號分隔，可用萬用字元，例如 test-*
  EXCLUDE_NAMESPACES: ""
  # 巡檢間隔（秒），0 代表關閉
  PATROL_INTERVAL: "3600"
  # 每隔幾秒用一個很小的請求確認 LLM 可用（含 tool calling），連續失敗 10 分鐘會直接寄信通知；0 代表關閉
  LLM_CHECK_INTERVAL: "300"
  # 同一事件多久內不重複寄信（秒）
  DEDUPE_SECONDS: "14400"
---
# k8s-state-collector 的設定：只需要叢集名稱與 VictoriaLogs 的位置
apiVersion: v1
kind: ConfigMap
metadata:
  name: k8s-state-collector-settings
  namespace: monitoring
data:
  # 必須與上面的 CLUSTER_NAME 相同
  CLUSTER_NAME: "victoria-lab"
  VL_URL: "http://vlsingle-vlsingle.monitoring.svc:9428"
```

> `VMALERT_URL` 指向階段 7 才部署的 vmalert。ai-agent 只有在分析告警時才會去讀規則內容，而告警要等 vmalert 啟動後才會出現，所以現在先寫好網址沒有問題，之後也不用回來改。

```bash
$ kubectl apply -f ai-agent-settings.yaml
```

## 6.3 ai-agent

這個檔案包含五個資源：ServiceAccount、Deployment、Service、NetworkPolicy（只讓 Alertmanager 和 VMAgent 連進來）、VMServiceScrape（讓 VMAgent 抓 ai-agent 的指標，平台自我監控靠它）。

建立 `ai-agent.yaml`：

```yaml
# agent 的資料都來自 VictoriaMetrics 與 VictoriaLogs，不需要讀取 K8s 物件的權限。
# 只會用到所有 ServiceAccount 預設就能讀的 OpenAPI，用來檢查修復指令的欄位。
apiVersion: v1
kind: ServiceAccount
metadata:
  name: ai-agent
  namespace: monitoring
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: ai-agent
  namespace: monitoring
  labels:
    app.kubernetes.io/name: ai-agent
spec:
  replicas: 1                    # 去重紀錄存在記憶體，只能跑一個副本
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app.kubernetes.io/name: ai-agent
  template:
    metadata:
      labels:
        app.kubernetes.io/name: ai-agent
    spec:
      serviceAccountName: ai-agent
      securityContext:
        runAsNonRoot: true
        runAsUser: 65534
        runAsGroup: 65534
        fsGroup: 65534
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: ai-agent
          image: ghcr.io/cooloo9871/ai-observability-agent:0.1.19
          envFrom:
            - configMapRef:
                name: ai-agent-settings
          ports:
            - name: http
              containerPort: 8080
          readinessProbe:
            httpGet: { path: /healthz, port: http }
          livenessProbe:
            httpGet: { path: /healthz, port: http }
            initialDelaySeconds: 10
            periodSeconds: 30
          resources:
            requests: { cpu: 20m, memory: 64Mi }
            limits: { memory: 256Mi }
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities:
              drop: ["ALL"]
          volumeMounts:
            - { name: config, mountPath: /config, readOnly: true }
            - { name: llm, mountPath: /secrets/llm, readOnly: true }
            - { name: smtp, mountPath: /secrets/smtp, readOnly: true }
      volumes:
        - name: config
          configMap:
            name: ai-agent-config
        - name: llm
          secret:
            secretName: ai-agent-llm
            defaultMode: 0440
        - name: smtp
          secret:
            secretName: alertmanager-gmail-auth
            defaultMode: 0440
---
apiVersion: v1
kind: Service
metadata:
  name: ai-agent
  namespace: monitoring
  labels:
    app.kubernetes.io/name: ai-agent
spec:
  selector:
    app.kubernetes.io/name: ai-agent
  ports:
    - name: http
      port: 8080
      targetPort: http
---
# 只有 monitoring 內的 Alertmanager 與 vmagent 可以連進來
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: ai-agent
  namespace: monitoring
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/name: ai-agent
  policyTypes: ["Ingress"]
  ingress:
    - from:
        - podSelector:
            matchExpressions:
              - key: app.kubernetes.io/name
                operator: In
                values: ["vmalertmanager", "vmagent"]
      ports:
        - port: 8080
---
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMServiceScrape
metadata:
  name: ai-agent
  namespace: monitoring
spec:
  selector:
    matchLabels:
      app.kubernetes.io/name: ai-agent
  endpoints:
    - port: http
      path: /metrics
      interval: 30s
```

## 6.4 k8s-state-collector

每分鐘把 K8s 資源狀態和 Events 送進 VLSingle，存在獨立的 tenant，不會和一般 log 混在一起。

建立 `k8s-state-collector.yaml`：

```yaml
# K8s 狀態收集器：每個叢集安裝一個，把 K8s 物件與 Events 送進中央的 VictoriaLogs
# 唯讀權限：沒有任何寫入動作，也不包含 Secret 與 ConfigMap；環境變數的值在送出前就會遮罩
apiVersion: v1
kind: ServiceAccount
metadata:
  name: k8s-state-collector
  namespace: monitoring
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: k8s-state-collector-readonly
rules:
  - apiGroups: [""]
    resources: ["pods", "nodes", "events", "services", "namespaces", "persistentvolumeclaims", "persistentvolumes"]
    verbs: ["get", "list"]
  - apiGroups: ["apps"]
    resources: ["deployments", "replicasets", "statefulsets", "daemonsets"]
    verbs: ["get", "list"]
  - apiGroups: ["batch"]
    resources: ["jobs", "cronjobs"]
    verbs: ["get", "list"]
  - apiGroups: ["autoscaling"]
    resources: ["horizontalpodautoscalers"]
    verbs: ["get", "list"]
  - apiGroups: ["discovery.k8s.io"]
    resources: ["endpointslices"]
    verbs: ["get", "list"]
  - apiGroups: ["networking.k8s.io"]
    resources: ["networkpolicies", "ingresses"]
    verbs: ["get", "list"]
  - apiGroups: ["storage.k8s.io"]
    resources: ["storageclasses"]
    verbs: ["get", "list"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: k8s-state-collector-readonly
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: k8s-state-collector-readonly
subjects:
  - kind: ServiceAccount
    name: k8s-state-collector
    namespace: monitoring
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: k8s-state-collector
  namespace: monitoring
  labels:
    app.kubernetes.io/name: k8s-state-collector
spec:
  replicas: 1
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app.kubernetes.io/name: k8s-state-collector
  template:
    metadata:
      labels:
        app.kubernetes.io/name: k8s-state-collector
    spec:
      serviceAccountName: k8s-state-collector
      securityContext:
        runAsNonRoot: true
        runAsUser: 65534
        runAsGroup: 65534
        fsGroup: 65534
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: collector
          image: ghcr.io/cooloo9871/ai-observability-agent:0.1.19
          command: ["python", "/app/collector.py"]
          env:
            - name: CLUSTER_NAME
              valueFrom:
                configMapKeyRef: { name: k8s-state-collector-settings, key: CLUSTER_NAME }
            - name: VL_URL
              valueFrom:
                configMapKeyRef: { name: k8s-state-collector-settings, key: VL_URL, optional: true }   # 沒設定就用同叢集的 vlsingle
          resources:
            requests: { cpu: 20m, memory: 64Mi }
            limits: { memory: 512Mi }
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities:
              drop: ["ALL"]
```

## 6.5 Node Problem Detector

Kubernetes 看不到節點作業系統裡的問題，例如 kernel 出錯、檔案系統變成唯讀。Node Problem Detector 讀每台節點的 kernel log，把這些問題寫成 Node condition 和 Event。它只回報符合條件的那一行，所以同一個 Pod 裡另外有一個 `kernel-log` 容器，把完整的 kernel log 印到 stdout，由 VLAgent 收進 VLSingle，AI 才看得到前後文。

```
kernel log ─▶ Node Problem Detector ─▶ Node condition、Event ─▶ k8s-state-collector ─▶ VLSingle ─▶ ai-agent
                                    └▶ 指標 ─▶ VMAgent ─▶ VMSingle ─▶ 告警
kernel log ─▶ kernel-log 容器 ─▶ stdout ─▶ VLAgent ─▶ VLSingle ─▶ ai-agent
```

> 兩個容器都是 privileged，因為要讀 `/dev/kmsg`。

manifest 不需要修改，6.6 會直接從 GitHub 套用：[`node-problem-detector/node-problem-detector.yaml`](https://github.com/cooloo9871/ai-observability-agent/blob/v0.1.19/node-problem-detector/node-problem-detector.yaml)。
它部署 ServiceAccount、ClusterRoleBinding（綁定 Kubernetes 內建的 `system:node-problem-detector`）、DaemonSet（`node-problem-detector:v1.37.0` 加上 `kernel-log` 容器）和 VMPodScrape，都在 `monitoring`。

## 6.6 部署

```bash
$ kubectl apply -f https://raw.githubusercontent.com/cooloo9871/ai-observability-agent/v0.1.19/collector/alert-rules-rbac.yaml

$ kubectl apply -f k8s-state-collector.yaml

$ kubectl apply -f ai-agent.yaml

$ kubectl apply -f https://raw.githubusercontent.com/cooloo9871/ai-observability-agent/v0.1.19/node-problem-detector/node-problem-detector.yaml

$ kubectl -n monitoring rollout status deploy/k8s-state-collector
$ kubectl -n monitoring rollout status deploy/ai-agent
$ kubectl -n monitoring rollout status ds/node-problem-detector
```

第一行讓 collector 唯讀 VMRule 和抓取設定，信才能指出告警來自哪個 VMRule，[說明在此](leftover-alert-rules.md)。

## 6.7 連線檢查

ai-agent 的映像檔裡有一個檢查腳本 `/app/check_connections.py`，檢查 ai-agent 需要的五條連線。它直接在 Pod 裡執行，不需要下載任何東西，也不需要連到網際網路。它不會寄信，也不會改任何東西。下面的「檢查」和階段 9 都會用到。

> 如果指令回 `can't open file '/app/check_connections.py'`，表示 Pod 用的映像檔比這份文件舊，裡面還沒有這個腳本。請確認 `ai-agent.yaml` 的 `image` 和 6.3 寫的一樣，再 `kubectl apply -f ai-agent.yaml`。

## 檢查

```bash
$ kubectl -n monitoring get pod | grep -E 'ai-agent|collector'
ai-agent-694c7cb8c7-kjgvs                        1/1     Running   0          60s
k8s-state-collector-5c68dc9b9c-6t99v             1/1     Running   0          75s

$ kubectl -n monitoring get ds node-problem-detector
NAME                    DESIRED   CURRENT   READY   UP-TO-DATE   AVAILABLE   NODE SELECTOR            AGE
node-problem-detector   6         6         6       6            6           kubernetes.io/os=linux   50s

$ kubectl -n monitoring logs deploy/k8s-state-collector --tail=2
level=info msg=收集器啟動 cluster=victoria-lab interval=60s
level=info msg=已送出 541 筆變動，失敗 0 種

$ kubectl -n monitoring logs deploy/ai-agent --tail=2
level=info msg=AI agent 啟動 cluster=victoria-lab model=local-main patrol=3600s
level=info msg=LLM 檢查正常 model=local-main
```

每個節點都要多出 Node Problem Detector 回報的 condition，例如 `KernelDeadlock` 和 `ReadonlyFilesystem`：

```bash
$ kubectl get node -o custom-columns='NODE:.metadata.name,CONDITIONS:.status.conditions[*].type'
NODE   CONDITIONS
m1     XfsShutdown,CperHardwareErrorFatal,ReadonlyFilesystem,KernelDeadlock,NetworkUnavailable,MemoryPressure,DiskPressure,PIDPressure,Ready
m2     XfsShutdown,CperHardwareErrorFatal,ReadonlyFilesystem,KernelDeadlock,NetworkUnavailable,MemoryPressure,DiskPressure,PIDPressure,Ready
...
```

等一分鐘，讓第一批 K8s 狀態送進 VLSingle，再檢查五條連線：

```bash
$ kubectl -n monitoring exec deploy/ai-agent -- python /app/check_connections.py
OK    VictoriaMetrics: 131 pods
OK    VictoriaLogs: receiving Kubernetes logs
OK    Kubernetes state: receiving state from victoria-lab
OK    LLM: local-main supports tool calling
OK    SMTP: login succeeded
```

**五行都是 `OK` 才能繼續。** 有 `FAIL` 時請看文末的「附錄 A：疑難排解」。

---

# 階段 7：告警

```
VMSingle ◀── 每 30 秒查詢、寫回 recording rule ── vmalert ──────┐
VLSingle ◀── 每分鐘查詢 ── vmalert-logs ──（寫回 VMSingle）      │ 告警
                                                                 ▼
                                    VMAlertmanager（分組、路由）
                                       │                    │
                     critical、warning │                    │ alertname 以 AIAgent 開頭
                                       ▼                    ▼
                                   ai-agent              Gmail SMTP
```

## 7.1 VMAlertmanager

* `selectAllByDefault`：自動載入所有 `VMAlertmanagerConfig`。
* `disableNamespaceMatcher`：由 `monitoring` 集中處理所有 namespace 的告警。

> 兩個都要是 `true`。少了 `disableNamespaceMatcher`，`monitoring` 以外的 namespace 的告警會被默默丟掉。

建立 `vmalertmanager.yaml`：

```yaml
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMAlertmanager
metadata:
  name: vmalertmanager
  namespace: monitoring
spec:
  replicaCount: 1
  selectAllByDefault: true          # 自動載入所有 VMAlertmanagerConfig
  disableNamespaceMatcher: true     # 由 monitoring 集中處理所有 namespace 的告警
```

## 7.2 告警路由

這個檔案有**三個地方要換成你的信箱**：`to` 換成收件信箱，`from` 和 `auth_username` 換成寄件的 Gmail 信箱。信箱必須和 6.2 的 `ai-agent-settings.yaml` 的 `MAIL_TO`、`SMTP_USER` 一樣。

路由由上往下比對，符合第一條就停：

| 順序 | 條件 | 送到 | 說明 |
|---|---|---|---|
| 1 | `alertname` 以 `AIAgent` 開頭 | Gmail | 平台自己的問題，由 Alertmanager 直接寄信，不經過 ai-agent |
| 2 | `severity` 是 `critical` 或 `warning` | ai-agent | 由 ai-agent 分析後寄一封信 |
| 其他 | | 丟棄 | |

一直沒處理的問題，每 24 小時提醒一次。

建立 `vmalertmanagerconfig.yaml`：

```yaml
# 所有告警都交給 AI agent，由它分析後寄一封信。
# 只有平台自己的問題（alertname 以 AIAgent 開頭：agent 停止、LLM 不能用、分析或寄信失敗、告警處理不完）
# 由 Alertmanager 直接寄信通知，不經過 agent。這個 route 排在前面，符合的告警不會再送給 agent。
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMAlertmanagerConfig
metadata:
  name: alert-gmail-config
  namespace: monitoring
spec:
  route:
    receiver: "null"
    group_by: ["alertname", "cluster", "namespace"]
    group_wait: 30s
    group_interval: 5m
    repeat_interval: 24h             # 一直沒處理的問題，每天提醒一次
    routes:
      - matchers:
          - alertname=~"AIAgent.+"
        receiver: "gmail"
      - matchers:
          - severity=~"critical|warning"
        receiver: "ai-agent"
  receivers:
    - name: "null"
    - name: "ai-agent"
      webhook_configs:
        - url: "http://ai-agent.monitoring.svc:8080/alerts"
          send_resolved: false
    - name: "gmail"
      email_configs:
        - to: "<MAIL_TO>"                         # 收件信箱
          from: "<SMTP_USER>"                     # 取得應用程式密碼的 Gmail 信箱
          smarthost: "smtp.gmail.com:587"
          auth_username: "<SMTP_USER>"
          auth_password:
            name: alertmanager-gmail-auth
            key: password
          require_tls: true
          # SMTP server 使用自簽或內部 CA 憑證時，二選一取消註解
          # 1. 用 Secret 裡的 ca.crt 驗證（建議）
          # tls_config:
          #   ca:
          #     secret:
          #       name: alertmanager-gmail-auth
          #       key: ca.crt
          # 2. 不驗證憑證
          # tls_config:
          #   insecureSkipVerify: true
          send_resolved: false
          headers:
            Subject: '[{{ if eq .CommonLabels.severity "critical" }}嚴重{{ else }}警告{{ end }}] {{ .CommonAnnotations.summary }}'
```

```bash
$ kubectl apply -f vmalertmanager.yaml

$ kubectl apply -f vmalertmanagerconfig.yaml

$ kubectl -n monitoring get vmalertmanager
NAME             REPLICACOUNT   AGE   UPDATE STATUS
vmalertmanager   1              31s   operational

$ kubectl -n monitoring get vmalertmanagerconfig
NAME                 AGE   STATUS        SYNC ERROR
alert-gmail-config   4s    operational
```

* 這會產生 `vmalertmanager-vmalertmanager-0` 這個 Pod，它執行的就是 Alertmanager。

## 7.3 Recording rule

規則有兩種：

- Recording rule：把複雜的查詢先算好，存成新的指標，面板直接查結果，不用每次開畫面都即時運算大量原始資料。
- Alerting rule：條件成立時觸發告警，例如「節點 2 分鐘內都 NotReady」。

這一節的三個檔案都是 recording rule，Perses 的社群面板靠它們才有資料。它們不需要修改，7.4 的最後會直接從 GitHub 套用：

* kubernetes-mixin 規則

[`platform/vmrule-k8s.yaml`](https://github.com/cooloo9871/ai-observability-agent/blob/f9edb67cc436610926844c4c5056d72c20b3bf5a/platform/vmrule-k8s.yaml)：VMRule `kubernetes-mixin-recording`，18 條。把容器的 CPU、記憶體、requests、limits，以及 Pod 屬於哪個 workload 先算好。

* apiserver 規則

[`platform/vmrule-apiserver.yaml`](https://github.com/cooloo9871/ai-observability-agent/blob/f9edb67cc436610926844c4c5056d72c20b3bf5a/platform/vmrule-apiserver.yaml)：VMRule `apiserver-recording`，11 條。API server 的請求率、延遲分位數和 30 天可用率。

* node-exporter USE 規則

[`platform/vmrule-node-exporter.yaml`](https://github.com/cooloo9871/ai-observability-agent/blob/f9edb67cc436610926844c4c5056d72c20b3bf5a/platform/vmrule-node-exporter.yaml)：VMRule `node-exporter-recording`，11 條。每個節點的 CPU、記憶體、磁碟、網路使用率。

## 7.4 告警規則

[`alerting/vmrule-generic.yaml`](https://github.com/cooloo9871/ai-observability-agent/blob/v0.1.19/alerting/vmrule-generic.yaml) 是通用的告警規則（VMRule `generic-alerts`，33 條告警），涵蓋所有 namespace，新服務部署後自動納入：

- 27 條一般告警：Pod、workload、節點、儲存、log 和監控本身的問題，由 ai-agent 分析後寄信。
- 6 條 `AIAgent*` 告警：平台自己的問題，由 Alertmanager 直接寄信。

每一條的觸發條件、持續時間和嚴重程度，以及哪些情況不會寄信，見[附錄 D：會寄信的事件](#alert-list)。

[`alerting/vmrule-logs.yaml`](https://github.com/cooloo9871/ai-observability-agent/blob/v0.1.19/alerting/vmrule-logs.yaml)（VMRule `log-error-recording`）每分鐘統計各容器最近 5 分鐘的 error log 筆數，寫成指標 `log_errors:count5m`，告警 `LogErrorSpike` 會用到。它帶有 `datasource: vlogs` 這個 label，所以只會由 vmalert-logs 執行。

五個檔案都不需要修改，直接從 GitHub 套用：

```bash
$ kubectl apply -f https://raw.githubusercontent.com/cooloo9871/ai-observability-agent/f9edb67cc436610926844c4c5056d72c20b3bf5a/platform/vmrule-k8s.yaml

$ kubectl apply -f https://raw.githubusercontent.com/cooloo9871/ai-observability-agent/f9edb67cc436610926844c4c5056d72c20b3bf5a/platform/vmrule-apiserver.yaml

$ kubectl apply -f https://raw.githubusercontent.com/cooloo9871/ai-observability-agent/f9edb67cc436610926844c4c5056d72c20b3bf5a/platform/vmrule-node-exporter.yaml

$ kubectl apply -f https://raw.githubusercontent.com/cooloo9871/ai-observability-agent/v0.1.19/alerting/vmrule-generic.yaml

$ kubectl apply -f https://raw.githubusercontent.com/cooloo9871/ai-observability-agent/v0.1.19/alerting/vmrule-logs.yaml
```

## 7.5 vmalert 和 vmalert-logs

規則和路由都準備好了，最後才啟動執行規則的 vmalert。我們有兩個：

| 名稱 | 查詢對象 | 執行哪些 VMRule | 間隔 |
|---|---|---|---|
| `vmalert` | VMSingle | 所有 namespace 裡**沒有** `datasource: vlogs` label 的 | 30 秒 |
| `vmalert-logs` | VLSingle | 所有 namespace 裡**有** `datasource: vlogs` label 的 | 1 分鐘 |

兩個都把結果寫回 VMSingle，告警都送給 VMAlertmanager。

建立 `vmalert.yaml`：

```yaml
# 查詢 VictoriaMetrics 的 vmalert：執行所有 namespace 的 VMRule，但略過標記 datasource: vlogs 的規則（那些由 vmalert-logs 執行）
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMAlert
metadata:
  name: vmalert
  namespace: monitoring
spec:
  replicaCount: 1
  evaluationInterval: "30s"
  ruleSelector:
    matchExpressions:
      - key: datasource
        operator: NotIn
        values: ["vlogs"]
  ruleNamespaceSelector: {}
  datasource:
    url: "http://vmsingle-vmsingle.monitoring.svc:8428"
  remoteWrite:
    url: "http://vmsingle-vmsingle.monitoring.svc:8428"
  remoteRead:
    url: "http://vmsingle-vmsingle.monitoring.svc:8428"
  notifier:
    url: "http://vmalertmanager-vmalertmanager.monitoring.svc:9093"
```

建立 `vmalert-logs.yaml`：

```yaml
# 專門查詢 VictoriaLogs 的 vmalert
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMAlert
metadata:
  name: vmalert-logs
  namespace: monitoring
spec:
  replicaCount: 1
  evaluationInterval: "1m"
  ruleSelector:
    matchLabels:
      datasource: vlogs
  ruleNamespaceSelector: {}
  datasource:
    url: "http://vlsingle-vlsingle.monitoring.svc:9428"
  remoteWrite:
    url: "http://vmsingle-vmsingle.monitoring.svc:8428"
  remoteRead:
    url: "http://vmsingle-vmsingle.monitoring.svc:8428"
  notifier:
    url: "http://vmalertmanager-vmalertmanager.monitoring.svc:9093"
```

```bash
$ kubectl apply -f vmalert.yaml

$ kubectl apply -f vmalert-logs.yaml
```

## 檢查

```bash
$ kubectl -n monitoring get vmalert,vmrule,vmalertmanagerconfig
NAME                                                STATUS        REPLICACOUNT   AGE
vmalert.operator.victoriametrics.com/vmalert        operational   1              60s
vmalert.operator.victoriametrics.com/vmalert-logs   operational   1              55s

NAME                                                             AGE     STATUS        SYNC ERROR
vmrule.operator.victoriametrics.com/apiserver-recording          2m10s   operational
vmrule.operator.victoriametrics.com/generic-alerts               2m      operational
vmrule.operator.victoriametrics.com/kubernetes-mixin-recording   2m15s   operational
vmrule.operator.victoriametrics.com/log-error-recording          115s    operational
vmrule.operator.victoriametrics.com/node-exporter-recording      2m5s    operational

NAME                                                                   AGE     STATUS        SYNC ERROR
vmalertmanagerconfig.operator.victoriametrics.com/alert-gmail-config   3m      operational

$ kubectl -n monitoring get pod | grep -E 'vmalert'
vmalert-vmalert-6d54884988-zjjdg                 2/2     Running   0          60s
vmalert-vmalert-logs-587fd8d85-hq4gn             2/2     Running   0          55s
vmalertmanager-vmalertmanager-0                  2/2     Running   0          3m
```

全部都要是 `operational`。

> Recording rule 套用後大約要 1～2 分鐘才開始有值（`rate[5m]` 需要兩個以上的樣本），這是正常的。

在 vmui（`http://<NODE_IP>:30080`）查這兩個指標，要有資料：
`node_namespace_pod_container:container_cpu_usage_seconds_total:sum_rate5m`、`instance:node_cpu_utilisation:rate5m`

![image](https://hackmd.io/_uploads/ByGaGwAgXg.png)
![image](https://hackmd.io/_uploads/SkN0fPAlQe.png)

要看每條規則的狀態，可以開 vmalert 的介面：

```bash
$ kubectl -n monitoring port-forward svc/vmalert-vmalert 8080:8080
```

瀏覽器開 `http://127.0.0.1:8080/vmalert/groups`。

> 從這一刻起，叢集裡既有的問題會開始觸發告警，ai-agent 分析後會寄信給你。剛裝好就收到信是正常的。

### 平台自我監控

平台自己壞掉時，Alertmanager 直接寄信給你。這些告警不經過 ai-agent，所以 ai-agent 或 LLM 壞掉時信還是會到：

共六種：`AIAgentDown`、`AIAgentLLMDown`、`AIAgentAnalysisFailing`、`AIAgentMailFailing`、`AIAgentQueueStuck`、`AIAgentClusterNameConflict`。各自的條件和代表的意思見[附錄 D.3](#alert-list)。

* LLM 檢查是每 5 分鐘送一個很小的請求，要求模型呼叫一個 tool。它能發現 server 連不到、API key 錯誤、模型名稱不存在、模型不會 tool calling。
* 單獨一次分析失敗、單獨一次 LLM 檢查失敗、ai-agent 重啟，都不會寄信。

> **注意：** 這些信和 ai-agent 用同一個 SMTP 帳號、同一個 Secret（`alertmanager-gmail-auth`）。如果應用程式密碼被撤銷或帳號被鎖，ai-agent 寄不出信，Alertmanager 也沒辦法通知你，你什麼都收不到。

---

# 階段 8：Perses 面板

## 8.1 安裝 Perses

```bash
$ helm repo add perses https://perses.github.io/helm-charts

$ helm repo update
```

建立 `perses-values.yaml`：

```yaml
service:
  type: NodePort
  port: 8080
  nodePort: 30808

# 資料（專案、資料源、在 UI 上建立的 dashboard）存在 PVC 上，重啟不會遺失
persistence:
  enabled: true
  storageClass: local-path        # 換成你叢集裡的 StorageClass 名稱
  accessModes:
    - ReadWriteOnce
  size: 1Gi

config:
  security:
    readonly: false
    enable_auth: false            # 練習環境先不開驗證；正式環境請改成 true
  provisioning:
    folders:
      - /etc/perses/provisioning
    interval: 1m                  # 預設 10m，縮短成 1m，改完 ConfigMap 約 1 分鐘內生效

# Sidecar：監看所有 namespace 中帶有 perses.dev/resource: "true" label 的 ConfigMap，
# 把裡面的資料源 / 專案 / dashboard 自動載入 Perses
sidecar:
  enabled: true
  label: perses.dev/resource
  labelValue: "true"
  allNamespaces: true
  resources:
    requests:
      cpu: 10m
      memory: 64Mi
    limits:
      memory: 128Mi

resources:
  requests:
    cpu: 50m
    memory: 128Mi
  limits:
    memory: 512Mi
```

```bash
$ helm install perses perses/perses --version 0.24.1 -n monitoring -f perses-values.yaml

$ kubectl -n monitoring rollout status sts/perses

$ kubectl -n monitoring get pod -l app.kubernetes.io/name=perses
NAME       READY   STATUS    RESTARTS   AGE
perses-0   2/2     Running   0          60s
```

## 8.2 安裝 percli

在你的工作機上安裝，版本要和 Perses 一樣：

```bash
$ curl -L -o perses.tar.gz https://github.com/perses/perses/releases/download/v0.55.1/perses_0.55.1_linux_amd64.tar.gz; tar xzf perses.tar.gz percli; rm perses.tar.gz

$ sudo mv ./percli /usr/local/bin/

$ percli version
client:
    buildTime: "2026-11-02"
    version: 0.55.1
    commit: 34599751521f9b91ccffbf2fb198d727e1ccdc83
```

* 登入 Perses，這邊用 NodePort 連接

```bash
$ percli login http://<NODE_IP>:30808
successfully logged in http://<NODE_IP>:30808
```

## 8.3 建立 project

`demo` 這個 project 是 Perses 用來放 datasource 和面板的地方。

建立 `project.yaml`：

```yaml
kind: Project
metadata:
  name: demo
```

```bash
$ percli apply -f project.yaml
```

## 8.4 建立兩個 datasource

* 指標：連到 VMSingle

建立 `datasource.yaml`：

```yaml
kind: Datasource
metadata:
  name: prometheus-datasource
  project: demo
spec:
  default: true
  plugin:
    kind: PrometheusDatasource
    spec:
      proxy:
        kind: HTTPProxy
        spec:
          url: "http://vmsingle-vmsingle.monitoring.svc:8429"
```

* log：連到 VLSingle。先確認 Perses 已內建 VictoriaLogs plugin：

```bash
$ curl -s http://<NODE_IP>:30808/api/v1/plugins | grep -o 'VictoriaLogsDatasource' | head -1
VictoriaLogsDatasource
```

建立 `vlogs-datasource.yaml`：

```yaml
kind: Datasource
metadata:
  name: victorialogs-datasource
  project: demo
spec:
  default: true                    # 同類型 datasource 的預設，不影響 prometheus-datasource
  plugin:
    kind: VictoriaLogsDatasource
    spec:
      proxy:
        kind: HTTPProxy
        spec:
          url: "http://vlsingle-vlsingle.monitoring.svc:9428"
```

```bash
$ percli apply -f datasource.yaml

$ percli apply -f vlogs-datasource.yaml
object "Datasource" "victorialogs-datasource" has been applied in the project "demo"

$ percli get datasource -p demo
          NAME           │ PROJECT │    DATASOURCE TYPE     │ AGE
─────────────────────────┼─────────┼────────────────────────┼─────
 prometheus-datasource   │ demo    │ PrometheusDatasource   │ 10s
 victorialogs-datasource │ demo    │ VictoriaLogsDatasource │ 0s
```

## 8.5 套用面板

共 23 個面板：2 個是我們自己寫的 log 面板，21 個來自 [perses/community-dashboards](https://github.com/perses/community-dashboards)。

面板的 YAML 很長，所以放在 GitHub 的 [`perses/dashboards/`](https://github.com/cooloo9871/ai-observability-agent/tree/f9edb67cc436610926844c4c5056d72c20b3bf5a/perses/dashboards)。每一個檔案都**已經改好**，可以直接套用，不需要再用 `sed` 修改：

- `project` 都是 `demo`。
- node-exporter 的兩個面板，`job` 已經是 `node-exporter`。
- `scheduler-overview` 已經使用 Kubernetes 1.35 的指標名稱 `scheduler_scheduling_attempt_duration_seconds`。

> 21 個社群面板取自 perses/community-dashboards 的 commit `b9cc334`，著作權屬於 The Perses Authors，以 [Apache License 2.0](https://github.com/perses/community-dashboards/blob/main/LICENSE) 授權。每個檔案開頭都註明了來源和我們改了什麼，授權全文在 [`perses/dashboards/LICENSE`](https://github.com/cooloo9871/ai-observability-agent/blob/f9edb67cc436610926844c4c5056d72c20b3bf5a/perses/dashboards/LICENSE)。

在工作目錄裡建立 `dashboards` 資料夾，把 23 個檔案下載進去，確認數量後一次套用：

```bash
$ mkdir -p dashboards

$ curl -fsSL https://codeload.github.com/cooloo9871/ai-observability-agent/tar.gz/f9edb67cc436610926844c4c5056d72c20b3bf5a | tar -xz -C dashboards --strip-components=3 --wildcards '*/perses/dashboards/*.yaml'

$ ls dashboards/*.yaml | wc -l
23

$ percli apply -d dashboards/
```

## 檢查

```bash
$ percli get dashboard -p demo
                    NAME                     │ PROJECT │ AGE
─────────────────────────────────────────────┼─────────┼─────
 api-server-overview                         │ demo    │ 13s
 controller-manager-overview                 │ demo    │ 13s
 etcd-overview                               │ demo    │ 13s
 kubelet-overview                            │ demo    │ 13s
 kubernetes-cluster-networking-overview      │ demo    │ 12s
 kubernetes-cluster-resources-overview       │ demo    │ 12s
 kubernetes-logs-explorer                    │ demo    │ 12s
 kubernetes-logs-overview                    │ demo    │ 12s
 kubernetes-multi-cluster-resources-overview │ demo    │ 12s
 kubernetes-namespace-networking-overview    │ demo    │ 12s
 kubernetes-namespace-resources-overview     │ demo    │ 12s
 kubernetes-node-resources-overview          │ demo    │ 11s
 kubernetes-persistent-volume-overview       │ demo    │ 11s
 kubernetes-pod-networking-overview          │ demo    │ 11s
 kubernetes-pod-resources-overview           │ demo    │ 11s
 kubernetes-workload-networking-overview     │ demo    │ 11s
 kubernetes-workload-ns-networking-overview  │ demo    │ 11s
 kubernetes-workload-ns-resources-overview   │ demo    │ 11s
 kubernetes-workload-resources-overview      │ demo    │ 10s
 node-exporter-cluster-use-method            │ demo    │ 10s
 node-exporter-nodes                         │ demo    │ 10s
 proxy-overview                              │ demo    │ 10s
 scheduler-overview                          │ demo    │ 10s
```

要有 23 個。

* 瀏覽器開 `http://<NODE_IP>:30808`，進入 `demo` project

![image](https://hackmd.io/_uploads/Skv1s4CeQg.png)

> 這張圖顯示「21 dashboards」，是當時還沒加入 2 個 log 面板時截的。現在應該顯示 23 個。

* 確認面板資料正常

![image](https://hackmd.io/_uploads/SygziNRgQg.png)

![image](https://hackmd.io/_uploads/r147sEAeQx.png)

* 兩個 log 面板：

> - **Kubernetes / Logs / Overview**：看各 Pod 的 Log、Error、Warn 筆數
> - **Kubernetes / Logs / Explorer**：深入查詢，會自動判斷等級，nginx 這類沒有 `level` 欄位的 log 也能查
> - 關鍵字輸入後要按 **Tab** 或點其他地方才會生效，按 Enter 沒有作用
> - Explorer 選「全部 Namespace」時請縮短時間範圍，查 7 天會逾時

![image](https://hackmd.io/_uploads/HJ9zQukZXg.png)

![image](https://hackmd.io/_uploads/BkE_7_kZ7x.png)

> - `proxy-overview` 在我們的叢集是空的，因為叢集用 Cilium 取代 kube-proxy，而且這份文件沒有抓 kube-proxy 的指標。
> - `kubernetes-persistent-volume-overview` 的用量圖在 `local-path` 上是空的，因為 `local-path` 不回報 volume 用量。
> - API server 的 30 天可用率要累積資料後才有意義。

---

# 階段 9：總驗收

平台到這裡已經全部部署完成。做最後一次整體檢查。

**1. 所有 Pod 都在執行**

```bash
$ kubectl -n monitoring get pod | grep -vE 'node-exporter|vlagent|node-problem'
NAME                                             READY   STATUS    RESTARTS   AGE
ai-agent-694c7cb8c7-kjgvs                        1/1     Running   0          34m
k8s-state-collector-5c68dc9b9c-6t99v             1/1     Running   0          34m
kube-state-metrics-7bc855b64b-c4brg              1/1     Running   0          50m
perses-0                                         2/2     Running   0          10m
vlsingle-vlsingle-5cf9d86664-84kv8               1/1     Running   0          55m
vmagent-vmagent-69c5fbc97d-vlbfw                 2/2     Running   0          52m
vmalert-vmalert-6d54884988-zjjdg                 2/2     Running   0          20m
vmalert-vmalert-logs-587fd8d85-hq4gn             2/2     Running   0          20m
vmalertmanager-vmalertmanager-0                  2/2     Running   0          25m
vmo-victoria-metrics-operator-588bb6f6cf-v7mmw   1/1     Running   0          60m
vmsingle-vmsingle-6547bdb6bd-5p5ql               1/1     Running   0          55m

$ kubectl -n monitoring get ds
NAME                    DESIRED   CURRENT   READY   UP-TO-DATE   AVAILABLE   NODE SELECTOR            AGE
node-exporter           6         6         6       6            6           <none>                   50m
node-problem-detector   6         6         6       6            6           kubernetes.io/os=linux   34m
vlagent-vlagent         6         6         6       6            6           <none>                   45m
```

三個 DaemonSet 的 `READY` 都要等於節點數。

**2. 所有 Operator 資源都是 `operational`**

```bash
$ kubectl get vmsingle,vmagent,vmalert,vmalertmanager,vmalertmanagerconfig,vmrule,vmservicescrape,vmpodscrape,vmnodescrape,vlagent -A

# VLSingle 預設不顯示狀態，要另外查
$ kubectl -n monitoring get vlsingle -o custom-columns=NAME:.metadata.name,STATUS:.status.updateStatus
```

`STATUS` 欄不能出現 `failed`，`SYNC ERROR` 欄要是空的。

**3. 每個 scrape 目標都正常**

```bash
$ curl -s 'http://<NODE_IP>:30080/api/v1/query' --data-urlencode 'query=count by (job) (up == 0)' | jq -c '.data.result'
[]
```

空的才是對的。和階段 4 相比，`up == 1` 的清單會多出這些 `job`：`ai-agent`、`monitoring/node-problem-detector`、`monitoring/vlagent-vlagent`、`vmalert-vmalert`、`vmalert-vmalert-logs`、`vmalertmanager-vmalertmanager`，以及幾個 `-reloader-http`。

**4. 五條連線都正常**（輸出同 6.7，五行都是 `OK`）

```bash
$ kubectl -n monitoring exec deploy/ai-agent -- python /app/check_connections.py
```

**5. 平台自我監控沒有觸發**

```bash
$ curl -s 'http://<NODE_IP>:30080/api/v1/query' --data-urlencode 'query=ALERTS{alertname=~"AIAgent.+"}' | jq -c '.data.result'
[]
```

**6. Perses 有 23 個面板**，而且 `Kubernetes / Compute Resources / Cluster` 這類面板有資料。

六項都通過，平台就建置完成了。下面的「選用驗證」會實際製造故障，確認你收得到分析信。

---

# 選用驗證（不屬於平台）

> 這一章部署的東西**只是用來驗證**，不是平台的一部分。它們都裝在 `default` 和 `ai-agent-test` namespace，驗證完可以照「清除」那一節全部刪掉，平台不受影響。
> 這些測試會寄出真的告警信。

## 選用 A：promgo，驗證指標和告警

### A.1 部署範例應用

建立 `promgo-app.yaml`：

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: dep-promgo
  namespace: default
  labels:
    app: promgo
spec:
  replicas: 1
  selector:
    matchLabels:
      app: promgo
  template:
    metadata:
      labels:
        app: promgo
    spec:
      containers:
        - name: promgo
          image: quay.io/cooloo9871/promgo
          ports:
            - containerPort: 8888
---
apiVersion: v1
kind: Service
metadata:
  name: svc-promgo
  namespace: default
  labels:
    app: promgo
spec:
  selector:
    app: promgo
  ports:
  - port: 8888
    name: promgo
    targetPort: 8888
```

```bash
$ kubectl apply -f promgo-app.yaml

$ kubectl -n default get deploy,svc -l app=promgo
NAME                         READY   UP-TO-DATE   AVAILABLE   AGE
deployment.apps/dep-promgo   1/1     1            1           104s

NAME                 TYPE        CLUSTER-IP     EXTERNAL-IP   PORT(S)    AGE
service/svc-promgo   ClusterIP   10.98.64.186   <none>        8888/TCP   104s
```

### A.2 連接三次 go web server

在叢集內的 Pod，或任何連得到 Service 的地方執行：

```bash
$ curl http://svc-promgo.default:8888/ping; curl http://svc-promgo.default:8888/ping; curl http://svc-promgo.default:8888/ping; echo
pongpongpong
```

### A.3 直接查詢 promgo 的指標

```bash
$ curl -s http://svc-promgo.default:8888/metrics | grep ping_request_count
# HELP ping_request_count No of request handled by Ping handler
# TYPE ping_request_count counter
ping_request_count 3
```

### A.4 用 VMServiceScrape 抓 promgo 的指標

建立 `promgo-scrape.yaml`：

```yaml
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMServiceScrape
metadata:
  name: promgo
  namespace: default
spec:
  selector:
    matchLabels:
      app: promgo          # 對應 Service 的 metadata.labels
  endpoints:
    - port: promgo         # 對應 Service 中 ports[].name
      path: /metrics
      interval: 15s
```

```bash
$ kubectl apply -f promgo-scrape.yaml

$ kubectl -n default get vmservicescrape promgo
NAME     AGE   STATUS        SYNC ERROR
promgo   7s    operational
```

* 在 vmui 查詢 `up{service="svc-promgo"}`

![image](https://hackmd.io/_uploads/S1vbAlRjzg.png)

* 確認 `up` 為 1 之後，再查應用程式自己的指標：`ping_request_count`

![image](https://hackmd.io/_uploads/HkNrAxCjzg.png)

* 到 Explore → Explore Prometheus metrics，找到名稱 `svc-promgo`

![image](https://hackmd.io/_uploads/HykaTx0iGx.png)

### A.5 幫 promgo 加一條告警規則

ai-agent 的通用規則不會把「刻意縮到 0 個副本」當成問題。重要的服務要自己加一條 `absent(up{...})` 規則，像這樣：

* 超過一分鐘沒抓到 promgo 的指標就觸發告警

建立 `promgo-rules.yaml`：

```yaml
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMRule
metadata:
  name: promgo-rules
  namespace: monitoring
spec:
  groups:
    - name: promgo
      interval: 30s
      rules:
        - alert: PromgoDown
          # up == 0：目標還在，但 /metrics 抓不到
          # absent()：目標整個消失（例如 replicas 縮到 0）
          expr: |
            up{namespace="default", service="svc-promgo"} == 0
            or
            absent(up{namespace="default", service="svc-promgo"})
          for: 1m
          labels:
            severity: critical
          annotations:
            summary: "promgo metrics 無法抓取"
            description: "namespace {{ $labels.namespace }} 的 {{ $labels.service }} 已超過 1 分鐘無法抓取到 metrics"
```

```bash
$ kubectl apply -f promgo-rules.yaml

$ kubectl -n monitoring get vmrule promgo-rules
NAME           AGE   STATUS        SYNC ERROR
promgo-rules   69s   operational
```

* 可以在 vmalert 的介面（階段 7 的 port-forward）看到 `PromgoDown` 的狀態

![image](https://hackmd.io/_uploads/BJVHUDE2Gg.png)

> 這張圖上的規則還有 `notify=gmail` 這個 label。那是舊做法（Alertmanager 依這個 label 直接寄信）。現在的路由只看 `severity`，所以新的規則不需要它，畫面上只會有 `severity=critical`。

### A.6 觸發告警

把 promgo 縮到 0 個副本，讓指標消失：

```bash
$ kubectl -n default scale deploy dep-promgo --replicas=0
```

`PromgoDown` 是 `critical`，所以會經過 Alertmanager 送到 ai-agent。幾分鐘後，你會收到一封 ai-agent 寫的分析信，說明 promgo 的副本數被設成 0，以及怎麼調回來。

* 恢復副本數

```bash
$ kubectl -n default scale deploy dep-promgo --replicas=1
```

## 選用 B：logapp，驗證 log

### B.1 部署會產生 log 的範例應用

建立 `log-app.yaml`：

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: dep-logapp
  namespace: default
  labels:
    app: logapp
spec:
  replicas: 1
  selector:
    matchLabels:
      app: logapp
  template:
    metadata:
      labels:
        app: logapp
    spec:
      containers:
        - name: logapp
          image: busybox:1.36
          command: ["/bin/sh", "-c"]
          args:
            - |
              i=0
              while true; do
                i=$((i+1))
                case $((i % 10)) in
                  0) echo "{\"level\":\"error\",\"msg\":\"database connection failed\",\"order_id\":$i}" ;;
                  3|7) echo "{\"level\":\"warn\",\"msg\":\"slow response\",\"latency_ms\":$((i % 500 + 500)),\"order_id\":$i}" ;;
                  *) echo "INFO order $i processed successfully" ;;
                esac
                sleep 3
              done
```

```bash
$ kubectl apply -f log-app.yaml

$ kubectl -n default logs deploy/dep-logapp --tail=5
INFO order 2 processed successfully
{"level":"warn","msg":"slow response","latency_ms":503,"order_id":3}
INFO order 4 processed successfully
INFO order 5 processed successfully
INFO order 6 processed successfully
```

### B.2 用 VictoriaLogs 的介面查詢

* 瀏覽器開 `http://<NODE_IP>:30081/select/vmui`，查詢範例應用的 log：`kubernetes.pod_name:dep-logapp*`

![image](https://hackmd.io/_uploads/rkSj1zAoMl.png)

* 只顯示 `error` 等級的 log：`kubernetes.pod_name:dep-logapp* level:error`

![image](https://hackmd.io/_uploads/H1xjuGCifx.png)

### B.3 用 Perses 的 log 面板查詢

進入 Perses → `demo` → `Kubernetes / Logs / Explorer`，Namespace 選 `default`，確認看得到 `dep-logapp` 的 log。

## 選用 C：故障測試，驗證 AI 分析

部署四個故障的服務，大約 5 分鐘後會收到分析信：

| 服務 | 故障 |
|---|---|
| `order-api`、`mysql` | `order-api` 連不到 `mysql`，`mysql` 因為 PVC 指定了不存在的 StorageClass 而 Pending。真正的原因在別的服務 |
| `report-job` | 記憶體不足，被 OOMKilled |
| `web-front` | 映像檔 tag 不存在 |
| `pay-worker` | Pod 正常執行，但 error log 暴增 |

manifest 放在 GitHub：[`tests/faulty-apps.yaml`](https://github.com/cooloo9871/ai-observability-agent/blob/v0.1.19/tests/faulty-apps.yaml)。它建立 namespace `ai-agent-test` 和上表的五個 workload。

```bash
$ kubectl apply -f https://raw.githubusercontent.com/cooloo9871/ai-observability-agent/v0.1.19/tests/faulty-apps.yaml

$ kubectl -n ai-agent-test get pod
NAME                          READY   STATUS         RESTARTS      AGE
mysql-0                       0/1     Pending        0             33s
order-api-7c75c64-gpcmk       0/1     Error          2 (24s ago)   33s
pay-worker-9488cf869-5wc4l    1/1     Running        0             33s
report-job-57466c9d99-gwgdv   1/1     Running        1 (10s ago)   33s
web-front-5fb56dc654-jg7mw    0/1     ErrImagePull   0             33s

$ kubectl -n monitoring logs deploy/ai-agent -f
```

* 寄來的信會有問題、原因、解決方法、確認已修復的指令和判斷依據。主旨類似「[警告] report-job OOMKilled：⋯⋯」。

## 選用 D：假的 kernel 錯誤，驗證 Node Problem Detector

在某一台節點的 kernel log 寫入一段假的錯誤訊息。它只是幾行 log，不影響節點。大約 3 分鐘後會收到 `NodeKernelError` 的分析信。

manifest 放在 GitHub：[`tests/node-kernel-error.yaml`](https://github.com/cooloo9871/ai-observability-agent/blob/v0.1.19/tests/node-kernel-error.yaml)。它在 `default` 建立一個 privileged 的 Pod `node-kernel-error-test`，把幾行假的錯誤訊息寫進 `/dev/kmsg`。

```bash
$ kubectl apply -f https://raw.githubusercontent.com/cooloo9871/ai-observability-agent/v0.1.19/tests/node-kernel-error.yaml
```

要自己看某一台節點的 kernel log：

```bash
$ kubectl -n monitoring get pod -l app.kubernetes.io/name=node-problem-detector -o wide   # 找出那台節點上的 Pod
$ kubectl -n monitoring logs <pod> -c kernel-log --tail=50
```

## 清除選用驗證

```bash
$ kubectl delete -f https://raw.githubusercontent.com/cooloo9871/ai-observability-agent/v0.1.19/tests/node-kernel-error.yaml --ignore-not-found
$ kubectl delete -f https://raw.githubusercontent.com/cooloo9871/ai-observability-agent/v0.1.19/tests/faulty-apps.yaml --ignore-not-found
$ kubectl -n monitoring delete vmrule promgo-rules --ignore-not-found
$ kubectl -n default delete vmservicescrape promgo --ignore-not-found
$ kubectl -n default delete deployment dep-promgo dep-logapp --ignore-not-found
$ kubectl -n default delete service svc-promgo --ignore-not-found
```

> 其他情境範例可以參考：https://github.com/robusta-dev/kubernetes-demos

---

# 附錄 A：疑難排解

| 狀況 | 檢查什麼 |
|---|---|
| ai-agent 的 Pod 停在 `ContainerCreating` 或 `CreateContainerConfigError` | 階段 1 的 Secret 沒有建立，或階段 6 的 `ai-agent-config`、`ai-agent-settings` 還沒套用 |
| ai-agent 的 Pod 一直重啟，log 寫「缺少設定」 | log 列出的值在 `ai-agent-settings.yaml` 或 Secret 裡是空的 |
| `FAIL LLM`，HTTP 401 | API key 錯誤 |
| `FAIL LLM`，HTTP 404 | `LLM_URL` 錯誤，不要包含 `/chat/completions` |
| `FAIL LLM`，「did not call the tool」 | 模型不支援 tool calling，換一個模型 |
| `FAIL Kubernetes state` | k8s-state-collector 沒有執行、連不到 VLSingle，或名稱不一致（訊息會寫出來） |
| `FAIL SMTP` | 要用應用程式密碼，不是 Gmail 的登入密碼 |
| 告警有觸發，但沒有收到信 | 先確認 7.1 的兩個設定是 `true`，再看 ai-agent 的 log。出現「不需處理，不寄信」代表 AI 判斷不需要處理；出現「略過告警」代表是 D.5 的「同一件事已經寄過」或「namespace 被排除」。其他情況見附錄 D.5 |
| ai-agent 明明在執行，卻收到 `AIAgentDown` | VMAgent 沒有抓到 ai-agent。確認 `vmagent.yaml` 有 `selectAllByDefault: true` |
| 收到 `AIAgentLLMDown` | 原因寫在信裡。確認 `LLM_URL`、`LLM_MODEL` 和 Secret `ai-agent-llm` |
| ai-agent 壞了，卻沒有收到 `AIAgent*` 的信 | `vmalertmanagerconfig.yaml` 的信箱沒有換成你的，或 SMTP 帳號不能用了。用 `kubectl -n monitoring get vmalertmanagerconfig alert-gmail-config -o yaml` 確認 |
| 收到的告警不在附錄 D 裡（例如 `KubeletDown`） | 有別的規則在執行，通常是從 `PrometheusRule` 複製來的。見 [Prometheus 物件的轉換](prometheus-conversion.md)第 4 節 |
| control plane 的 `up` 是 0 或沒有資料 | 階段 0 沒有在每一台 control plane 節點都做 |
| 面板全部沒有資料 | `vmagent.yaml` 的 `externalLabels.cluster` 沒有設定，或階段 7 的 recording rule 還沒有值 |
| 想改叢集名稱 | `vmagent.yaml` 的 `externalLabels.cluster` 和 `ai-agent-settings.yaml` 的兩個 `CLUSTER_NAME` 改成新名稱，`kubectl apply -f` 後執行下面那行 `rollout restart` 就好。平台認得出是同一個叢集，舊名稱不會被當成失聯。只改一部分，10 分鐘後會收到 `AIAgentClusterNameConflict`。還沒修好的問題會再寄一次，面板的舊資料留在舊名稱下。0.1.19（含）以前會把舊名稱當成失聯（`ClusterMetricsMissing`、`K8sStateStale`） |

> 這份文件的原則是每個檔案只套用一次。如果建檔時填錯值，需要事後修正，請改好檔案再 `kubectl apply -f` 一次；改的是 `ai-agent-settings.yaml`、ConfigMap `ai-agent-config` 或 Secret 時，還要執行 `kubectl -n monitoring rollout restart deploy/ai-agent deploy/k8s-state-collector`，Pod 才會讀到新的值。

# 附錄 B：已知限制

- AI 可能判斷錯誤。信裡建議的每一個指令，執行前都要自己看過。
- 刻意縮到 0 個副本的 workload 不會被當成問題。重要的服務請加一條 `absent(up{...})` 規則，做法見「選用 A.5」。
- 去重紀錄存在記憶體裡，所以 ai-agent 只能跑一個副本，重啟後會清空；還在觸發的告警要等 Alertmanager 下次重送才會再寄。
- 一直沒修好的問題，大約每天會再通知一次。
- ai-agent 停止期間，只會收到 `AIAgentDown` 的信。它恢復後，Alertmanager 會把還在觸發的告警重新送過去。
- 平台自己的告警（`AIAgent*`）和 ai-agent 用同一個 SMTP 帳號。那個帳號不能用時，什麼信都收不到。
- `AIAgentLLMDown` 用很小的請求檢查 LLM。只有在真正的大型分析才會發生的失敗，要等第二次失敗後由 `AIAgentAnalysisFailing` 通知。
- K8s 狀態最多會慢一分鐘。ConfigMap 的內容不會被收集，所以 AI 只能告訴你該檢查哪一個 ConfigMap。
- kernel log 從 `kernel-log` 容器啟動時開始收集，另外加上啟動前 10 分鐘的內容。debug 訊息不收。
- `NodeKernelError` 不理會 `OOMKilling`，因為容器超過記憶體上限時 kernel 都會記這一筆。這種情況由 `PodOOMKilled` 通知。
- `PVCAlmostFull` 需要儲存驅動回報 volume 用量，`local-path` 不會回報。
- VMSingle、VLSingle、Perses 的 NodePort 都沒有驗證，Perses 也關閉了登入（`enable_auth: false`）。這是練習環境的設定，正式環境請限制來源或開啟驗證。

# 附錄 C：移除平台

照部署的相反順序移除。這裡的指令都用資源名稱，不需要當初的 YAML 檔，在任何目錄都能執行。

**開始之前先決定資料要不要留。** 平台的資料在三個 PVC 裡，下面三種動作會把資料刪掉，而且無法復原：

| 資料 | PVC | 什麼動作會刪掉它 |
|---|---|---|
| Perses 的 project、datasource、面板 | `perses` | C.2 的 `helm uninstall perses`。這個 PVC 是 chart 的一部分，會**立刻**跟著刪除 |
| 指標 | `vmsingle-vmsingle` | `kubectl delete pvc`，或刪除 `monitoring` namespace |
| log 和 K8s 狀態 | `vlsingle-vlsingle` | `kubectl delete pvc`，或刪除 `monitoring` namespace |

- 刪除 VMSingle、VLSingle 本身**不會**刪掉它們的 PVC。這兩個 PVC 平常有指向 VMSingle、VLSingle 的 ownerReference，但 Operator 在刪除時會先把它拿掉，讓 PVC 留下來。這是這份文件使用的 Operator v0.76.0 的行為，其他版本請先在 C.1 做好保護再刪。
- PVC 被刪掉以後資料還在不在，要看 PV 的 `RECLAIM POLICY`（`kubectl get pv`）。`Delete` 是 `local-path` 的預設值，PV 和節點上的資料會一起刪除；`Retain` 則會留下來。

所以有兩條路徑，請先選一條：

| 路徑 | 要做的章節 | 結果 |
|---|---|---|
| 保留資料 | C.1 → C.2 → C.4 | 服務都移除，三份資料都還在，之後可以照 C.5 接回去或刪掉 |
| 全部刪除 | C.2 → C.3 → C.4 | 服務和資料都刪除 |

有做過「選用驗證」的話，兩條路徑都要先做「清除選用驗證」那一節。

## C.1 只有「保留資料」要做：把三個 PV 改成 Retain

**一定要在 C.2 之前做**，否則 C.2 的第一個指令就會刪掉 Perses 的資料。

```bash
$ for c in vmsingle-vmsingle vlsingle-vlsingle perses; do kubectl patch pv "$(kubectl -n monitoring get pvc $c -o jsonpath='{.spec.volumeName}')" -p '{"spec":{"persistentVolumeReclaimPolicy":"Retain"}}'; done

$ kubectl get pv | grep monitoring/
pvc-41cd35b0-d8df-4d80-8221-5381df32ce66   20Gi   RWO   Retain   Bound   monitoring/vlsingle-vlsingle   local-path   <unset>   5m
pvc-44e19ae7-db66-42f7-963d-f28f1314c571   1Gi    RWO   Retain   Bound   monitoring/perses              local-path   <unset>   5m
pvc-07ad3be6-e281-45b2-bce6-2a8a279224d3   50Gi   RWO   Retain   Bound   monitoring/vmsingle-vmsingle   local-path   <unset>   5m
```

三行的第四欄都是 `Retain` 才能繼續。VMSingle、VLSingle 的 PVC 在 C.2 本來就會留下，這裡一起改是多一層保護：之後即使誤刪 PVC 或 namespace，資料也還在。

## C.2 移除服務

兩條路徑都要做。**`VM*`、`VL*` 資源一定要在 Operator 還在執行時刪除**，所以 Operator 排在最後。

```bash
# 階段 8。注意：PVC perses 會跟著刪除。要保留資料的話，先確認已經做完 C.1
$ helm -n monitoring uninstall perses

# 階段 7
$ kubectl -n monitoring delete vmalert vmalert vmalert-logs
$ kubectl -n monitoring delete vmrule kubernetes-mixin-recording apiserver-recording node-exporter-recording generic-alerts log-error-recording
$ kubectl -n monitoring delete vmalertmanagerconfig alert-gmail-config
$ kubectl -n monitoring delete vmalertmanager vmalertmanager

# 階段 6
$ kubectl -n monitoring delete daemonset,serviceaccount,vmpodscrape node-problem-detector
$ kubectl delete clusterrolebinding node-problem-detector
$ kubectl -n monitoring delete deployment,service,networkpolicy,serviceaccount,vmservicescrape ai-agent
$ kubectl -n monitoring delete deployment,serviceaccount k8s-state-collector
$ kubectl delete clusterrole,clusterrolebinding k8s-state-collector-readonly k8s-state-collector-alert-rules
$ kubectl -n monitoring delete configmap ai-agent-config ai-agent-settings k8s-state-collector-settings

# 階段 5
$ kubectl -n monitoring delete vlagent vlagent

# 階段 4
$ kubectl -n kube-system delete vmservicescrape etcd kube-controller-manager kube-scheduler
$ kubectl -n kube-system delete service etcd-metrics kube-controller-manager-metrics kube-scheduler-metrics
$ kubectl -n default delete vmservicescrape kube-apiserver
$ kubectl -n monitoring delete vmnodescrape kubelet kubelet-cadvisor kubelet-probes
$ kubectl -n monitoring delete daemonset,service,vmservicescrape node-exporter
$ kubectl -n monitoring delete deployment,service,serviceaccount,vmservicescrape kube-state-metrics
$ kubectl delete clusterrole,clusterrolebinding kube-state-metrics
$ kubectl -n monitoring delete vmagent vmagent

# 階段 3。兩個 PVC 會留下來
$ kubectl -n monitoring delete vlsingle vlsingle
$ kubectl -n monitoring delete vmsingle vmsingle
```

移除 Operator 之前，確認叢集裡已經沒有任何 `VM*`、`VL*` 資源。**沒有輸出才能繼續**：

```bash
$ for r in $(kubectl get crd -o name | grep operator.victoriametrics.com | cut -d/ -f2); do kubectl get $r -A --no-headers -o custom-columns=KIND:.kind,NAMESPACE:.metadata.namespace,NAME:.metadata.name 2>/dev/null; done
```

剛刪完的前幾秒，可能還會列出 Operator 自己建立的 `VMServiceScrape`（`vmsingle-vmsingle`、`vlsingle-vlsingle`），等幾秒再執行一次就會消失。其他的輸出，如果是上面漏掉的，先刪掉它。如果是別人建立的，請先和對方確認：Operator 移除後，這些資源還在，但不會再有東西去執行它們。

```bash
# 階段 2
$ helm -n monitoring uninstall vmo
$ kubectl -n monitoring delete lease 57410f0d.victoriametrics.com --ignore-not-found

$ kubectl -n monitoring get all
No resources found in monitoring namespace.

$ kubectl -n monitoring get pvc
```

`helm uninstall vmo` 不會刪除 27 個 CRD，也不會刪除 Operator 選 leader 用的 Lease，所以 Lease 要另外刪。`kubectl -n monitoring get all` 剛開始可能還看得到 `Terminating` 的 Pod，等它們結束就是空的。這時 `kubectl -n monitoring get pvc` 應該還看得到 `vmsingle-vmsingle` 和 `vlsingle-vlsingle`，兩個都是 `Bound`。

## C.3 只有「全部刪除」要做：刪除資料

注意：這一步之後，指標和 log 無法復原。

```bash
$ kubectl -n monitoring delete pvc vmsingle-vmsingle vlsingle-vlsingle

$ kubectl get pv | grep monitoring/
```

等幾秒再執行第二個指令。沒有輸出，表示三個 PV 和節點上的資料都已經刪除。如果還有 PV 留著（狀態是 `Released`），表示它的 `RECLAIM POLICY` 是 `Retain`，請照 C.5 的「刪除」處理。

## C.4 其他留下來的東西

下面每一項都可以保留。要刪的話，請先看每一項的說明。

**兩個 Secret**（Gmail 應用程式密碼和 LLM 的 API key）。之後還要重新部署就留著：

```bash
$ kubectl -n monitoring delete secret alertmanager-gmail-auth ai-agent-llm
```

**27 個 CRD**。注意：刪除 CRD 會同時刪掉叢集裡所有 namespace 中這些種類的資源。C.2 的檢查沒有輸出，才可以刪：

```bash
$ kubectl get crd -o name | grep operator.victoriametrics.com | xargs kubectl delete
```

**`monitoring` namespace**。注意：刪除 namespace 會刪掉裡面所有東西，包含 PVC。請先列出裡面還有什麼：

```bash
$ kubectl api-resources --verbs=list --namespaced -o name | grep -v events | xargs -n1 kubectl -n monitoring get --ignore-not-found --show-kind --no-headers 2>/dev/null
```

- `configmap/kube-root-ca.crt` 和 `serviceaccount/default` 是每個 namespace 都有的，可以忽略。
- 出現其他不是這份文件建立的東西，表示這個 namespace 還有別人在用，**不要刪除 namespace**。
- 走「保留資料」路徑時，PVC `vmsingle-vmsingle`、`vlsingle-vlsingle` 會跟著 namespace 一起刪除。做過 C.1 的話資料仍然留在 PV 裡，但之後要照 C.5 Perses 的做法才能接回去，所以建議保留 namespace。

```bash
$ kubectl delete namespace monitoring
```

**Node condition**。Node Problem Detector 在每個節點上寫的 `KernelDeadlock`、`ReadonlyFilesystem`、`XfsShutdown`、`CperHardwareErrorFatal` 會留在 Node 上，之後不再更新。它們不影響節點和排程，可以不管。要清掉必須逐一修改每個 Node 的 status，這份文件不提供指令。

**其他**。階段 0 對 control plane 的設定不需要還原。工作機上的 `percli`、Helm 的 `vm` 和 `perses` 兩個 repo、工作目錄裡的檔案，都不影響叢集，要不要刪除都可以。

## C.5 保留下來的資料：之後接回去，或刪除

做完「保留資料」路徑後，三個 PV 的狀態如下：

```bash
$ kubectl get pv | grep monitoring/
pvc-41cd35b0-d8df-4d80-8221-5381df32ce66   20Gi   RWO   Retain   Bound      monitoring/vlsingle-vlsingle   local-path   <unset>   9m
pvc-44e19ae7-db66-42f7-963d-f28f1314c571   1Gi    RWO   Retain   Released   monitoring/perses              local-path   <unset>   9m
pvc-07ad3be6-e281-45b2-bce6-2a8a279224d3   50Gi   RWO   Retain   Bound      monitoring/vmsingle-vmsingle   local-path   <unset>   9m
```

**接回去：VMSingle、VLSingle。** 不需要額外動作。重新做階段 2 和階段 3 時，Operator 會直接使用同名的 PVC。

**接回去：Perses。** PVC 已經不在，要在階段 8.1 的 `helm install` **之前**，把 PV 釋放出來，再建立一個指向它的 PVC。PVC 要帶 Helm 的標記，否則 `helm install` 會因為 PVC 已經存在而失敗。把 `<PV>` 換成上面 `monitoring/perses` 那一行的名稱，`storageClassName` 換成你的 StorageClass：

```bash
$ kubectl patch pv <PV> --type json -p '[{"op":"remove","path":"/spec/claimRef"}]'
```

建立 `perses-pvc.yaml`：

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: perses
  namespace: monitoring
  labels:
    app.kubernetes.io/managed-by: Helm
  annotations:
    meta.helm.sh/release-name: perses
    meta.helm.sh/release-namespace: monitoring
spec:
  storageClassName: local-path
  volumeName: <PV>
  accessModes:
    - ReadWriteOnce
  resources:
    requests:
      storage: 1Gi
```

```bash
$ kubectl apply -f perses-pvc.yaml
```

**刪除。** 注意：資料無法復原。把 PV 改回 `Delete`，再刪掉還在的 PVC。狀態是 `Released` 的 PV 改回 `Delete` 後會自己消失：

```bash
$ for pv in $(kubectl get pv --no-headers | awk '$6 ~ "^monitoring/(vmsingle-vmsingle|vlsingle-vlsingle|perses)$" {print $1}'); do kubectl patch pv $pv -p '{"spec":{"persistentVolumeReclaimPolicy":"Delete"}}'; done

$ kubectl -n monitoring delete pvc vmsingle-vmsingle vlsingle-vlsingle --ignore-not-found

$ kubectl get pv | grep monitoring/
```

等幾秒再執行最後一個指令。沒有輸出，表示資料都已經刪除。

## C.6 這個附錄驗證過的範圍

- **測試叢集**：一個用完就刪的單節點叢集（kind，Kubernetes v1.35.0，`local-path` provisioner），照這份文件部署階段 1 到 8.1 之後，把這個附錄的指令照原樣執行，兩條路徑各做一次。「刪除 VMSingle、VLSingle 後 PVC 會留下」「Perses 的 PVC 接回去」「`Released` 的 PV 改回 `Delete` 會自己消失」都是在這裡確認的。
- **我們的 lab**（6 個節點）：實際移除過一次平台並保留資料。確認了 `helm uninstall perses` 會立刻刪掉 PVC、PV 改成 `Retain` 後資料還在、`helm uninstall vmo` 會留下 CRD 和 Lease、Node condition 會留下，以及其他 namespace 的工作負載不受影響。lab 當時是用另一種方式安裝的，資源名稱和這份文件不完全相同，而且刪除 VMSingle、VLSingle 時加了 `--cascade=orphan`，所以 C.2 的指令沒有在 lab 上照原樣執行。lab 的 CRD、Secret、namespace 都保留，沒有執行 C.4 的刪除指令。
- **沒有驗證**：`local-path` 以外的儲存驅動；多節點叢集上照這個附錄從頭到尾執行；清除 Node condition。測試叢集的 Node Problem Detector 沒有成功啟動，所以 Node condition 留下這件事只在 lab 上看過。

<a id="alert-list"></a>

# 附錄 D：會寄信的事件

平台會寄信的事件共 37 種：27 種一般告警、4 種巡檢、6 種平台自己的告警。下面的表格和 GitHub 上的規則檔一致，有自動測試檢查。

- **持續**：條件要連續成立這麼久才會告警。「立即」代表條件成立後的下一次檢查就告警（規則每 30 秒或 1 分鐘檢查一次）。
- **嚴重程度**：`critical` 的信主旨開頭是 `[嚴重]`，`warning` 是 `[警告]`。
- 表格裡的數字都是預設值，修改方法見 D.6。

## D.1 一般告警（27 種）

規則在 [`alerting/vmrule-generic.yaml`](https://github.com/cooloo9871/ai-observability-agent/blob/v0.1.19/alerting/vmrule-generic.yaml)，涵蓋所有 namespace。告警先送到 ai-agent，由它分析後寄信。

**Pod（9 種）**

| 告警 | 說明 | 觸發條件 | 持續 | 嚴重程度 |
|---|---|---|---|---|
| `PodCrashLooping` | Pod 一直重啟 | 容器處於 `CrashLoopBackOff`，或 10 分鐘內重啟 3 次以上 | 2 分鐘 | `critical` |
| `PodOOMKilled` | 容器超過記憶體上限，被終止 | 10 分鐘內有重啟，而且上一次終止的原因是 `OOMKilled` | 立即 | `warning` |
| `PodCannotStart` | Pod 無法啟動 | 映像檔拉不下來（`ImagePullBackOff`、`ErrImagePull`、`InvalidImageName`），或容器建立失敗（`CreateContainerConfigError`、`CreateContainerError`、`RunContainerError`） | 2 分鐘 | `critical` |
| `PodPendingTooLong` | Pod 一直無法執行，例如排不上節點 | Pod 處於 `Pending`。容器已經回報其他等待原因的不算，例如拉不到映像檔 | 10 分鐘 | `warning` |
| `PodNotReady` | Pod 在執行，但 readiness probe 沒有通過 | Pod 是 `Running` 但未就緒。刪除中的不算 | 10 分鐘 | `warning` |
| `LivenessProbeFailing` | liveness probe 一直失敗，達到上限後容器會被重啟 | 5 分鐘內失敗超過 3 次，而且沒有任何一次成功 | 5 分鐘 | `warning` |
| `CPUThrottlingHigh` | 容器的 CPU 嚴重不足 | 超過 90% 的時間因為 CPU limit 被限速 | 15 分鐘 | `warning` |
| `PodEvicted` | Pod 被驅逐 | 有 Pod 被驅逐，而且它建立還不到 30 分鐘 | 立即 | `warning` |
| `PodStuckTerminating` | Pod 卡在 `Terminating`，刪不掉 | 開始刪除後超過 10 分鐘還在 | 1 分鐘 | `warning` |

**Workload（5 種）**

| 告警 | 說明 | 觸發條件 | 持續 | 嚴重程度 |
|---|---|---|---|---|
| `DeploymentReplicasUnavailable` | Deployment 副本不足 | 可用的副本數少於設定的副本數 | 10 分鐘 | `warning` |
| `StatefulSetReplicasNotReady` | StatefulSet 副本不足 | 就緒的副本數少於設定的副本數 | 10 分鐘 | `warning` |
| `DaemonSetNotReady` | DaemonSet 有節點沒有就緒 | 就緒的 Pod 數少於應該執行的節點數 | 10 分鐘 | `warning` |
| `HPANotWorking` | HPA 無法自動擴縮 | HPA 的 `ScalingActive` 是 `False`，而且目前副本數大於 0 | 10 分鐘 | `warning` |
| `JobFailed` | Job 執行失敗 | Job 被標記為失敗，而且是 1 小時內開始的 | 立即 | `warning` |

**節點（7 種）**

| 告警 | 說明 | 觸發條件 | 持續 | 嚴重程度 |
|---|---|---|---|---|
| `NodeNotReady` | 節點未就緒 | 節點的 `Ready` 不是 `True` | 2 分鐘 | `critical` |
| `NodeMemoryHigh` | 節點的記憶體快用完 | 記憶體使用率超過 90% | 10 分鐘 | `warning` |
| `NodeCPUHigh` | 節點的 CPU 很忙 | CPU 使用率（5 分鐘平均）超過 90% | 15 分鐘 | `warning` |
| `NodeDiskLow` | 節點的磁碟快滿 | 任何一個檔案系統剩餘不到 20%。tmpfs、overlay、squashfs、ramfs 不算 | 5 分鐘 | `warning` |
| `NodePressure` | 節點資源不足，kubelet 可能開始驅逐 Pod | 節點回報 `MemoryPressure`、`DiskPressure` 或 `PIDPressure` | 2 分鐘 | `warning` |
| `NodeProblem` | 節點的作業系統或硬體有問題 | 上面四種以外的 Node condition 變成 `True`，例如 Node Problem Detector 回報的 `KernelDeadlock`、`ReadonlyFilesystem` | 1 分鐘 | `critical` |
| `NodeKernelError` | 節點的 kernel 出現錯誤訊息 | Node Problem Detector 在 10 分鐘內記到 kernel 問題。`OOMKilling` 和會變成 Node condition 的問題不算 | 立即 | `warning` |

**儲存、log、監控本身（6 種）**

| 告警 | 說明 | 觸發條件 | 持續 | 嚴重程度 |
|---|---|---|---|---|
| `PVCAlmostFull` | PVC 快滿 | 剩餘空間不到 15% | 5 分鐘 | `warning` |
| `LogErrorSpike` | error log 突然變多 | 同一個容器 5 分鐘內的 error log 超過 30 筆，而且超過過去一天平均的 3 倍。統計要先累積 30 分鐘才開始判斷 | 2 分鐘 | `warning` |
| `ClusterMetricsMissing` | 整個叢集都沒有指標，這段時間它的問題都不會告警 | 1 小時前有指標的叢集，現在完全沒有。改名的不算 | 5 分鐘 | `critical` |
| `TargetDown` | 某個抓取目標抓不到指標 | 目標的 `up` 是 0 | 5 分鐘 | `warning` |
| `K8sStateStale` | K8s 狀態停止更新，分析時看不到 K8s 物件和 Events | k8s-state-collector 超過 10 分鐘沒有送資料。改名的不算 | 5 分鐘 | `warning` |
| `AlertRuleError` | 監控規則執行失敗，那條規則等於沒有作用 | 5 分鐘內有規則執行出錯 | 5 分鐘 | `warning` |

## D.2 巡檢（4 種）

ai-agent 啟動 1 分鐘後做第一次巡檢，之後每小時一次，用來補抓告警規則還沒觸發的問題。查詢寫在 `queries.toml` 的 `[[patrol]]`。

| 巡檢項目 | 條件 |
|---|---|
| 1 小時內重啟過的 container（次數） | 容器在 1 小時內重啟 1 次以上，而且 Pod 還在 |
| 超過 15 分鐘仍未就緒的 Pod | Pod 連續 15 分鐘未就緒。已經結束的、建立不到 15 分鐘的不算 |
| 依目前趨勢，3 天內磁碟會滿的節點（預估剩餘 bytes） | 照過去 12 小時的趨勢，節點的 `/` 會在 3 天內用完 |
| error log 明顯高於平常（每 5 分鐘筆數） | 同一個容器 5 分鐘內的 error log 超過 20 筆，而且超過過去一天平均的 2 倍 |

- 還沒恢復的問題依 namespace 各寄一封，已恢復的合成一封；主旨開頭是 `[巡檢]`。
- 已經在告警中（包含還在等「持續」時間）的對象會略過，由告警處理。
- 同一個對象 24 小時內只會被巡檢提出一次。
- AI 判斷不需要處理，或 AI 分析失敗時，巡檢不寄信。

## D.3 平台自己的告警（6 種）

同樣在 `vmrule-generic.yaml`（群組 `ai-agent`）。這些告警不經過 ai-agent，由 Alertmanager 直接寄信，信裡沒有 AI 分析。

| 告警 | 說明 | 觸發條件 | 持續 | 嚴重程度 |
|---|---|---|---|---|
| `AIAgentDown` | ai-agent 停止。恢復之前不會有其他告警信 | VMAgent 抓不到 ai-agent 的指標 | 5 分鐘 | `critical` |
| `AIAgentLLMDown` | LLM 連不上或不能用。告警信只會附原始資料。這封信會寫原因，例如 `HTTP 400: Model not found` | 每 5 分鐘一次的 LLM 檢查一直失敗 | 10 分鐘 | `critical` |
| `AIAgentAnalysisFailing` | LLM 檢查有回應，但真正的分析會失敗 | 2 天內有 2 次以上分析失敗。最後一次失敗的 12 小時後解除 | 立即 | `warning` |
| `AIAgentMailFailing` | 有告警沒有送到任何人手上 | 1 小時內有信重試 3 次後還是寄不出去 | 立即 | `critical` |
| `AIAgentQueueStuck` | 信件會延遲，ai-agent 過載或卡住 | 一直有告警在排隊等待分析 | 30 分鐘 | `warning` |
| `AIAgentClusterNameConflict` | 叢集名稱設錯，信裡會寫出名稱 | 同一個叢集的三處名稱不一樣，或兩個叢集用了同一個名稱 | 10 分鐘 | `warning` |

## D.4 自己加的規則

自己加的 VMRule 只要 `severity` 是 `critical` 或 `warning`，就會和 D.1 一樣送到 ai-agent 分析後寄信。這份文件只有選用 A.5 加了一條：

| 告警 | 說明 | 觸發條件 | 持續 | 嚴重程度 |
|---|---|---|---|---|
| `PromgoDown` | 範例應用 promgo 的指標抓不到 | `up` 是 0，或指標整個消失（例如副本數縮到 0） | 1 分鐘 | `critical` |

## D.5 有事情發生，但不會寄信的情況

| 情況 | 會怎麼樣 |
|---|---|
| AI 判斷不需要處理 | 只寫進 ai-agent 的 log（「不需處理，不寄信」）。只要其中有 `critical` 告警就一定寄信 |
| 同一件事已經寄過 | 同一個對象 4 小時內不重複寄信，嚴重程度升到 `critical` 時例外。問題一直沒修好時，Alertmanager 每 24 小時重送一次，所以大約每天收到一封 |
| 同一個 namespace 同時有好幾個告警 | 60 秒內到的告警合併成一封信。AI 指出是同一個原因影響到的其他對象，4 小時內也不再另外寄信 |
| 對象已經刪除 | Pod 的告警：Pod 或它的 namespace 已經刪除就不寄信。workload、HPA、PVC 的告警：對象已經刪除，而且告警也解除了才不寄。節點的告警和 `PodStuckTerminating` 不受影響 |
| namespace 被排除 | `EXCLUDE_NAMESPACES` 列出的 namespace，告警和巡檢都略過 |
| 問題恢復了 | 不寄恢復通知 |
| `severity` 不是 `critical` 或 `warning` | Alertmanager 直接丟棄（7.2 的路由） |
| ai-agent 停止，或 SMTP 帳號不能用 | 見附錄 B |

D.3 的告警不受前五項影響。它們由 Alertmanager 依 `alertname`、叢集、namespace 分組，同一組還在觸發時每 24 小時再寄一次。

## D.6 可以調整的設定

| 要改什麼 | 預設值 | 改哪裡 |
|---|---|---|
| 門檻、持續時間、嚴重程度 | 上面各表 | 下載 `vmrule-generic.yaml`，改 `expr`、`for`、`severity`，再 `kubectl apply -f`，取代 7.4 的網址 |
| 巡檢項目 | D.2 | 6.1 的 `queries.toml`，改完重新建立 ConfigMap `ai-agent-config` |
| 巡檢間隔 | 3600 秒，0 代表關閉 | 6.2 的 `PATROL_INTERVAL` |
| 同一件事多久內不重複寄信 | 14400 秒 | 6.2 的 `DEDUPE_SECONDS` |
| 不監控的 namespace | 沒有 | 6.2 的 `EXCLUDE_NAMESPACES` |
| LLM 檢查間隔 | 300 秒，0 代表關閉 | 6.2 的 `LLM_CHECK_INTERVAL` |
| 合併告警的等待時間 | 60 秒 | `BATCH_SECONDS`，在 6.2 的 `ai-agent-settings` 加一行 |
| 巡檢同一個對象多久提出一次 | 86400 秒 | `PATROL_REPEAT_SECONDS`，同上 |
| 信件時間的時區 | 台灣時間 | `TIMEZONE`，同上，見 [mail-time.md](mail-time.md) |
| 沒修好的問題多久重送一次 | 24 小時 | 7.2 的 `repeat_interval` |
| 恢復通知 | 關閉 | 只有 D.3 的告警可以開：7.2 `gmail` receiver 的 `send_resolved`。ai-agent 不處理恢復通知 |

改 ConfigMap 之後要重啟 ai-agent 才會生效，指令在附錄 A 最後。
