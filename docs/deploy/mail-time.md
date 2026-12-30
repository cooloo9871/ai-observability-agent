# 信件裡的時間

ai-agent 寄出的信，所有時間都是台灣時間，格式是 `2026-12-29 11:58:36`，信的最後一行會註明「信中的時間都是台灣時間（UTC+8）。」。告警信、巡檢信、AI 分析失敗時附原始資料的信都一樣。

v0.1.17 和更早的版本，信裡的時間是 UTC（例如 `2026-12-29T03:58:36Z`）。

## 設定

不用設定，預設就是 `Asia/Taipei`。要換成別的時區時，在 `ai-agent-settings`（用 `kubectl apply -k .` 安裝的話是 `config/settings.env`）加一行，再重啟 ai-agent：

```
TIMEZONE=Asia/Tokyo
```

- 值是 IANA 時區名稱，例如 `Asia/Taipei`、`Asia/Tokyo`、`Europe/Berlin`。寫錯時 ai-agent 會停在啟動階段，log 是 `TIMEZONE 設定不正確`。
- 有日光節約時間的時區，會依每個時間當天的規則換算。
- 映像檔已經內含時區資料，Pod 的 `TZ` 環境變數和節點的時區都不影響結果。
- 只有 ai-agent 讀這個設定。`k8s-state-collector` 和 `kernel-log` 送出的資料維持 UTC，不用改。

## 換算是程式做的，不是 AI

AI 換算時間會算錯，所以每一個換算都由程式完成：

| 時間的來源 | 原本的樣子 | 處理方式 |
|---|---|---|
| 告警的開始時間（Alertmanager 的 `startsAt`） | `2026-12-29T03:59:00.000Z` | 交給 AI 之前換成 `2026-12-29 11:59:00.000` |
| K8s 物件（`creationTimestamp`、`startedAt`、`finishedAt`、`lastTransitionTime`）和 Events | `2026-12-29T03:58:36Z` | 同上 |
| VictoriaLogs 每筆 log 的時間（`_time`） | `2026-12-29T03:58:36.123456789Z` | 同上，保留到毫秒 |
| log 其他欄位和內文裡標了時區的時間（audit log 的 `requestReceivedTimestamp`、`2026-12-29 03:58:36 UTC`、`2026-12-29T12:58:36+09:00`） | 各種寫法 | 同上。已經帶其他時區的，依它自己的時區換算一次，不會再多加 8 小時 |
| 值是 Unix 時間的指標（名稱結尾是 `_created`、`_time`、`_timestamp`，例如 `kube_pod_created`） | `1.79852e+09` | 在數字後面附上換算好的時間 |
| AI 用工具查到的結果（`query_logs`、`get_k8s`、`get_events`、`query_metrics`） | 同上面各項 | 回給 AI 之前用同一套規則換算 |
| 給 AI 的「現在時間」 | UTC | 直接給台灣時間 |
| AI 寫的標題、問題、原因、步驟說明 | 可能還是寫 UTC | 寄出前由程式再檢查一次，見下一節 |

排序、合併相同的 log、判斷 container 是不是剛退出過、去重，這些內部邏輯仍然使用原始的 UTC 時間，換算只發生在文字要交給 AI 或寫進信件的時候。

## AI 寫回來的時間

AI 看到的資料都是台灣時間，照抄就是對的。它仍然寫出 UTC 時，程式會換掉：

- `2026-12-29T03:58:36Z`、`2026-12-29 03:58:36 UTC`、`03:58:36（UTC）`、`UTC 03:58` 都會換成台灣時間，`Z` 和 `UTC` 字樣會拿掉。
- 只有時分秒的寫法也會換，例如「`2026-12-29T03:58:36Z` 到 `03:58:37Z`」變成「`2026-12-29 11:58:36` 到 `11:58:37`」。範圍只有一端標了 `Z` 時，另一端一起換。
- 只有時分秒、換算後跨到另一天時，會把日期寫出來。前面有完整日期就依它推算（「`2026-12-28T15:59:58Z` 到 `16:00:03Z`」變成「`2026-12-28 23:59:58` 到 `2026-12-29 00:00:03`」）；前面沒有日期時，當成最近一次出現這個時分秒的時刻。
- AI 把已經是台灣時間的時間多加一個 `Z`（資料裡是 `11:58:36`，它寫成 `11:58:36Z`）：程式會拿 AI 看過的資料來比對，認出這種情況就只拿掉 `Z`，不會再加 8 小時。

## 指令和查詢語法裡的時間不換算

給你複製的指令（解決方法、確認已修復，以及句子裡夾帶的 `--since-time=...`、`_time:[...]`、反引號裡的內容）指的必須是同一個時刻，所以不換算，只做兩件事：

- 沒寫時區的時間補上 `+08:00`，例如 `--since-time=2026-12-29T11:58:36` 變成 `--since-time=2026-12-29T11:58:36+08:00`。不補的話，`kubectl` 會拒絕這個參數，VictoriaLogs 會當成它自己主機的時區（通常是 UTC），查到的範圍差 8 小時。
- 把台灣時間誤標成 `Z` 的，改成 `+08:00`（判斷方式同上一節）。

本來就寫 `Z` 或其他時區的參數原樣保留。所以信裡的指令可能出現 `...T03:58:36Z` 或 `...T11:58:36+08:00`，兩種都可以直接執行，指的是同一個時刻。

AI 呼叫工具查 log 時，查詢裡的 `_time:` 篩選也用同一個規則處理：它照著台灣時間寫 `_time:[2026-12-29T11:50:00, 2026-12-29T12:00:00]`，實際送給 VictoriaLogs 的是 `_time:[2026-12-29T11:50:00+08:00, 2026-12-29T12:00:00+08:00]`。「往前查幾分鐘」仍然從現在往回算，不受時區影響。

## 不會被動到的東西

- 長得像時間的名稱，例如 Pod `backup-2026-12-29t03-58-36z`、`report-20261229T035836Z`。
- 沒有標時區的時間。程式自己印在 log 內文裡的 `2026-12-29 03:58:36,120 ERROR ...` 無法得知是哪個時區，會原樣保留；每一行 log 最前面的時間（VictoriaLogs 記錄的時間）一定是台灣時間，以它為準。AI 也被告知這一點。
- Alertmanager 直接寄的信（`AIAgent*` 這幾條平台自己的告警）不經過 ai-agent，內容和以前一樣。
- ai-agent 自己的 log（`kubectl logs deploy/ai-agent`）裡的「分析結論」是換算後的內容；其餘 log 沒有變。

## 已知限制

- 只有時分秒、前面沒有任何日期、而且事情發生在超過一天以前：日期會推算成最近的那一天。信裡同一段話有完整日期時不受影響。
- AI 用文字描述的時間（「凌晨四點左右」「8 小時前」）不會被檢查。
- 月份和日期分開寫的 UTC 時間（「12/29 的 17:58Z」）只會換時分秒，跨日時會另外寫出完整日期，不會去改前面的「12/29」。

## 升級

只要換 ai-agent 的映像檔。ConfigMap `ai-agent-config`（`queries.toml`、`knowledge.md`、`runbook.md`）、告警規則、`ai-agent-settings`、Secret 都不用動，`k8s-state-collector` 和 `node-problem-detector` 也不必更新。

```bash
kubectl -n monitoring set image deploy/ai-agent ai-agent=ghcr.io/cooloo9871/ai-observability-agent:<新版本>
kubectl -n monitoring rollout status deploy/ai-agent --timeout=180s
```

工作目錄裡 `ai-agent.yaml` 的映像檔版本也改成同一個版本，之後重新套用才不會退回舊版。用 `kubectl apply -k .` 安裝的話，`git pull` 之後執行 `kubectl apply -k .` 即可。

升級後收到的第一封信就是台灣時間。想確認目前的設定：

```bash
kubectl -n monitoring exec deploy/ai-agent -- python -c "import sys; sys.path.insert(0, '/app'); import tz; print(tz.label(), tz.now_text())"
```

## 更正：ai-agent 重啟後不會馬上再寄一次信

v0.1.17 的 release 說明寫「ai-agent 重啟後，還沒解決的問題會再寄一次信」，這句話不正確。實際的行為是：

- ai-agent 重啟後，**已經寄過、還沒解決的告警不會馬上再寄信**。去重紀錄確實在重啟時清空，但 Alertmanager 已經把這些告警送出去過，它的 `repeat_interval` 是 24 小時（`alerting/vmalertmanagerconfig.yaml`），要等下一次重送，ai-agent 才會再收到並寄信。所以最久要等將近 24 小時。
- 重啟 1 分鐘後的那次巡檢也不會補寄：巡檢會略過正在告警中的對象。只有「巡檢發現、但沒有任何告警規則涵蓋」的異常，會在這次巡檢再寄一封。
- 重啟期間才開始觸發的告警不受影響：Alertmanager 送不出去會重試，ai-agent 起來後就會收到。

所以升級或重啟 ai-agent 之後沒有馬上收到信是正常的，不代表問題已經解決。
