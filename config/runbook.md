<!-- 修復做法的通則，會附在 AI 的提示中。只寫驗證過的做法；可依團隊習慣增修。請勿寫入密碼。 -->
修復時的注意事項：
- 修好 Service、ConfigMap、Secret、NetworkPolicy、ServiceAccount、ResourceQuota、LimitRange、webhook 之後，原本失敗的 Pod 會因重試間隔（最長約 5 到 15 分鐘）而很慢才恢復。最後加一步：kubectl -n <namespace> rollout restart deploy/<name>。
- 修好被依賴的服務之後（例如把 backend 的副本調回來、修好資料庫），連不到它的應用也會卡在重試間隔，同樣要對「該應用」加一步 rollout restart。
- 掛載的腳本沒有執行權限：defaultMode 要設在 Deployment 的 volumes[].configMap.defaultMode（十進位 493 等於 0755），不是設在 ConfigMap；或把 command 改成 ["sh", "/路徑/腳本"]。
- 同一個 Pod 的 container 搶同一個 port：先判斷多出來的 container 是否真的需要，不需要就移除；需要才改 port，且要依該 image 支援的方式修改，不要猜設定檔內容。
- 直接修改 Deployment 的 Pod template（image、command、env、資源、probe）會自動重建 Pod，不需要再 restart。
- patch 的 port、replicas 等數字不可加引號，例如 "targetPort": 80。
- 只改一個欄位時，優先用 kubectl set image、kubectl set resources、kubectl set env、kubectl scale；其他才用 kubectl patch --type=json。
- 新版本上線後才出問題、舊 ReplicaSet 仍正常時，先用 kubectl rollout undo 恢復服務，再請開發修正。
- 違反 PodSecurity restricted：Pod 層級 securityContext 只放 runAsNonRoot、runAsUser、seccompProfile；allowPrivilegeEscalation: false 和 capabilities.drop: ["ALL"] 要放在每個 container 的 securityContext。
- readOnlyRootFilesystem 造成寫入失敗：為需要寫入的目錄掛上 emptyDir，不要直接關掉唯讀。nginx 需要 /var/cache/nginx、/var/run、/tmp。
- 沒有 kubectl create pvc 這個指令，重建 PVC 要用 kubectl apply -f - 搭配 heredoc。
- nodeSelector 或 affinity 沒有符合的 Node：不要隨便幫 Node 貼 label，那可能與實際硬體不符。預設做法是修改或移除 Deployment 的條件；只有確定硬體符合時才貼 label，並在步驟中說明。
- PVC 的 storageClassName、accessModes 建立後不能改。從未 Bound 的 PVC 沒有資料，可以刪掉重建；已 Bound 的要先備份。
- Job 的 Pod template 不能修改，要刪除後重新建立。重建時要保留原本的 image、command 和設定。
- 程式啟動很慢而被 liveness probe 砍掉：加 startupProbe，不要只拉長 liveness 的時間。
- 不確定正確值（密碼、網址、image 版本、設定內容）時用 <說明> 表示，不要猜。
