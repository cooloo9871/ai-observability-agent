# AI Observability Agent

An AI on-call engineer for Kubernetes, running on top of VictoriaMetrics and VictoriaLogs. When an alert fires, it looks up the related metrics, logs and Kubernetes state, asks an LLM for the root cause, and sends you one email with the problem, the cause and the fix. It also patrols every cluster once an hour. One installation can watch several clusters, and every email names the cluster it is about.

```
VMAlert ─▶ Alertmanager ─▶ ai-agent ◀── hourly patrol
                              │ 1. Group related alerts and collect data
                              │ 2. Let the LLM investigate with read-only tools
                              ▼
                  One email per problem: what, why, how to fix
```

- **Generic**: no service names are hard-coded. New workloads are covered as soon as they are deployed.
- **Multi-cluster**: the agent reads everything from VictoriaMetrics and VictoriaLogs. A small collector in each cluster sends Kubernetes objects and Events there, so the agent needs no credentials for other clusters.
- **Read-only**: the collector's RBAC grants only `get` and `list`, without access to Secrets or ConfigMaps. Nothing ever changes the cluster.
- **One email per problem**: alerts with the same root cause are merged. Non-critical alerts that need no action, and alerts for Pods that have already been deleted, are only logged.
- **Leftover alert rules**: when a service was removed on purpose but its alert rule stayed behind, the email names the `VMRule` and gives the commands to back it up and delete it. A service that is only broken, scaled to 0 or being upgraded never gets that advice. See [Leftover alert rules](docs/deploy/leftover-alert-rules.md) (Traditional Chinese).
- **Checked commands**: suggested `kubectl patch` commands are validated against the cluster's OpenAPI schema before the email is sent.
- **Masked data**: the collector removes the values of environment variables before they leave the cluster. Passwords, tokens, private keys and email addresses are masked before anything is sent to the LLM or by email. Masking is pattern-based and cannot catch every format.
- **Fails safely**: if the LLM is down, alert emails contain the collected data instead. If the agent itself is down, Alertmanager emails you directly.

> **Language:** the emails are written in Traditional Chinese, with Kubernetes terms in English. To change this, edit `SYSTEM` in `agent/analyze.py` and the headings in `agent/notify.py`, then build your own image.

## Installation

Run every command from a machine with `kubectl` access and cluster-admin rights. Everything is installed in the `monitoring` namespace.

The steps below add the agent to a cluster that already runs VictoriaMetrics and VictoriaLogs. To build the whole platform on an empty cluster, including the Operator, storage, exporters, alerting and Perses dashboards, follow the [deployment guide](docs/deploy/ai-observability-deploy.md) (Traditional Chinese).

### Step 1. Check the prerequisites

| Component | Purpose |
|---|---|
| [VictoriaMetrics Operator](https://docs.victoriametrics.com/operator/) | Manages the resources below |
| VMSingle, VMAgent | Store and scrape metrics |
| VLSingle, VLAgent | Store and collect container logs |
| VMAlertmanager | Routes alerts |
| kube-state-metrics, node-exporter | Provide Kubernetes and Node metrics |
| An OpenAI-compatible LLM API | Must support **tool calling** |
| A Gmail account | Sends the emails, using an [app password](https://myaccount.google.com/apppasswords) |

Check that the components exist:

```bash
kubectl -n monitoring get vmsingle,vmagent,vlsingle,vlagent,vmalertmanager -o name
kubectl -n monitoring get svc -o name | grep -E 'vmsingle|vlsingle|vmalertmanager'
```

The manifests expect these Service names:

| Service | Change it here if yours is different |
|---|---|
| `vmsingle-vmsingle:8428` | `VM_URL` in `config/settings.env`, plus `alerting/vmalert.yaml` and `alerting/vmalert-logs.yaml` |
| `vlsingle-vlsingle:9428` | `VL_URL` in `config/settings.env`, plus `alerting/vmalert-logs.yaml` |
| `vmalert-vmalert:8080` | `VMALERT_URL` in `config/settings.env` |
| `vmalertmanager-vmalertmanager:9093` | `alerting/vmalert.yaml` and `alerting/vmalert-logs.yaml` |

### Step 2. Check the Alertmanager settings

Alertmanager must load every `VMAlertmanagerConfig` and accept alerts from all namespaces:

```bash
kubectl -n monitoring get vmalertmanager -o yaml | grep -E 'selectAllByDefault|disableNamespaceMatcher'
```

Both must be `true`. Without `disableNamespaceMatcher`, alerts from any namespace other than `monitoring` are silently dropped. Add them to your `VMAlertmanager` if they are missing:

```yaml
apiVersion: operator.victoriametrics.com/v1beta1
kind: VMAlertmanager
metadata:
  name: vmalertmanager
  namespace: monitoring
spec:
  replicaCount: 1
  selectAllByDefault: true
  disableNamespaceMatcher: true
```

`VMAgent` also needs `selectAllByDefault: true`, so that it scrapes the agent. Otherwise you will receive a false `AIAgentDown` email.

### Step 3. Download the project

```bash
git clone https://github.com/cooloo9871/ai-observability-agent.git
cd ai-observability-agent
```

### Step 4. Create the Secrets

The values are read from a prompt, so they do not end up in your shell history.

```bash
# LLM API key (enter any text if your LLM does not need one)
read -rsp 'LLM API key: ' K && echo
kubectl -n monitoring create secret generic ai-agent-llm --from-literal=api-key="$K"; unset K

# Gmail app password: 16 characters, without spaces
read -rsp 'Gmail app password: ' P && echo
kubectl -n monitoring create secret generic alertmanager-gmail-auth --from-literal=password="$P"; unset P
```

Skip the second command if `alertmanager-gmail-auth` already exists.

### Step 5. Connect your LLM

```bash
cp config/settings.env.example config/settings.env
vi config/settings.env
```

| Setting | Value |
|---|---|
| `CLUSTER_NAME` | Name of this cluster. Must equal `externalLabels.cluster` of its `VMAgent` |
| `LLM_URL` | Base URL of the API. The agent appends `/chat/completions`. |
| `LLM_MODEL` | Model name, exactly as the API lists it |
| `SMTP_HOST`, `SMTP_PORT` | SMTP server (STARTTLS). Keep the defaults for Gmail |
| `SMTP_USER` | Gmail account that owns the app password |
| `SMTP_TLS_SKIP_VERIFY` | Keep `false`. See [On-premises SMTP server](#on-premises-smtp-server) |
| `MAIL_TO` | Recipients, separated by commas |

Typical `LLM_URL` values:

| LLM server | `LLM_URL` |
|---|---|
| Open WebUI | `https://your-openwebui.example.com/api` |
| vLLM | `http://your-vllm.example.com:8000/v1` |
| Ollama | `http://your-ollama.example.com:11434/v1` |

To see the current cluster name:

```bash
kubectl -n monitoring get vmagent -o jsonpath='{.items[*].spec.externalLabels.cluster}{"\n"}'
```

If it is empty, add `externalLabels: { cluster: my-cluster }` to the `spec` of your `VMAgent`.

The LLM URL must be reachable from inside the cluster, so `localhost` will not work. `config/settings.env` is ignored by Git.

### Step 6. Deploy the agent

```bash
kubectl apply -k .
kubectl -n monitoring rollout status deploy/ai-agent
kubectl -n monitoring rollout status deploy/k8s-state-collector
```

### Step 7. Check every connection

Wait one minute for the first Kubernetes state to arrive, then run the check that is built into the image. It sends no mail and changes nothing:

```bash
kubectl -n monitoring exec deploy/ai-agent -- python /app/check_connections.py
```

Continue only when all five lines say `OK`:

```
OK    VictoriaMetrics: 130 pods
OK    VictoriaLogs: receiving Kubernetes logs
OK    Kubernetes state: receiving state from my-cluster
OK    LLM: your-model supports tool calling
OK    SMTP: login succeeded
```

### Step 8. Connect the alerts to the agent

> **Warning:** this replaces any existing `VMAlert` named `vmalert` and any `VMAlertmanagerConfig` named `alert-gmail-config`. Back them up first:
>
> ```bash
> kubectl -n monitoring get vmalert,vmalertmanagerconfig -o yaml > alerting-backup.local.yaml
> ```
>
> If another `VMAlertmanagerConfig` already emails the same alerts, remove that route. Otherwise you will receive two emails per alert.

Set your address, then apply the rules and the routing:

```bash
sed -i 's/your.email@gmail.com/you@gmail.com/g' alerting/vmalertmanagerconfig.yaml   # use your own address
kubectl apply -f alerting/
kubectl -n monitoring get vmalert,vmrule,vmalertmanagerconfig
```

Every resource should become `operational`. This step creates:

| File | Content |
|---|---|
| `vmrule-generic.yaml` | Alerts for Pods, workloads, Nodes, storage, scrape targets and error logs |
| `vmrule-logs.yaml` | Counts error logs per container |
| `vmalert.yaml` | Runs the metric rules |
| `vmalert-logs.yaml` | Runs the log rules against VictoriaLogs |
| `vmalertmanagerconfig.yaml` | Sends all alerts to the agent, and only the platform's own alerts (`AIAgent*`) directly to Gmail. See [Self-monitoring](#self-monitoring) |

### Step 9. Test it end to end

Deploy four broken workloads. You should receive an analysis email after about 5 minutes:

```bash
kubectl apply -f tests/faulty-apps.yaml
kubectl -n monitoring logs deploy/ai-agent -f
```

Clean up afterwards:

```bash
kubectl delete -f tests/faulty-apps.yaml
```

The installation is complete.

## Optional: detect Node problems

Kubernetes does not see problems inside the operating system of a Node, such as a kernel error or a file system that became read-only. [Node Problem Detector](https://github.com/kubernetes/node-problem-detector) reads the kernel log of every Node and reports them. It reports only the line that matched, so a second container, `kernel-log`, prints the whole kernel log (`dmesg`). Your log collector stores it like any other container log, and the AI reads the lines around the error instead of asking you to log in to the Node:

```
kernel log ─▶ Node Problem Detector ─▶ Node conditions, Events ─▶ k8s-state-collector ─▶ VictoriaLogs ─▶ ai-agent
                                    └▶ metrics ─▶ VMAgent ─▶ VictoriaMetrics ─▶ alerts
kernel log ─▶ kernel-log container ─▶ stdout ─▶ VLAgent ─▶ VictoriaLogs ─▶ ai-agent
```

Install it as a DaemonSet in `monitoring`. Both containers are privileged, because they read `/dev/kmsg`, so the namespace must not enforce the `baseline` or `restricted` Pod Security Standard:

```bash
kubectl apply -f node-problem-detector/
kubectl -n monitoring rollout status ds/node-problem-detector
kubectl get node -o custom-columns='NODE:.metadata.name,CONDITIONS:.status.conditions[*].type'
```

Every Node should now list `KernelDeadlock` and `ReadonlyFilesystem`. The rules are already part of `alerting/vmrule-generic.yaml`:

| Alert | Fires when |
|---|---|
| `NodeProblem` | A Node condition other than `Ready` and the pressure conditions is `True`, for example `ReadonlyFilesystem` |
| `NodeKernelError` | The kernel logged an error once, for example `KernelOops`, `Ext4Error` or `TaskHung` |
| `NodePressure` | The kubelet reports `MemoryPressure`, `DiskPressure` or `PIDPressure`. This one works without Node Problem Detector |

A condition such as `ReadonlyFilesystem` stays `True` after the problem is fixed. Wait 5 minutes, then delete the detector Pod on that Node to check again:

```bash
kubectl -n monitoring delete pod -l app.kubernetes.io/name=node-problem-detector --field-selector spec.nodeName=<node>
```

To read the kernel log of a Node yourself:

```bash
kubectl -n monitoring get pod -l app.kubernetes.io/name=node-problem-detector -o wide   # find the Pod on that Node
kubectl -n monitoring logs <pod> -c kernel-log --tail=50
```

To test it, write a fake kernel error on one Node. A `NodeKernelError` email should arrive after about 3 minutes:

```bash
kubectl apply -f tests/node-kernel-error.yaml
kubectl delete -f tests/node-kernel-error.yaml
```

In another cluster, apply the same directory there. Its `VMAgent` sends the metrics to the central VictoriaMetrics.

## Add another cluster

Only the collectors run in the other cluster. The agent, the LLM and the mail settings stay in the central one.

```
cluster-b                                  central cluster
  VMAgent ─────────── metrics ───────────▶ VictoriaMetrics ─┐
  VLAgent ─────────── logs ──────────────▶ VictoriaLogs ────┼─▶ ai-agent ─▶ email
  k8s-state-collector ─ objects, Events ─▶ VictoriaLogs ────┘
```

**1. Give every cluster a unique name**, and use the same name in all three places. Do this in the central cluster too.

| Data | Setting |
|---|---|
| Metrics | `VMAgent`: `spec.externalLabels.cluster: cluster-b` |
| Logs | `VLAgent`: `spec.extraArgs`, see below |
| Kubernetes state | `CLUSTER_NAME` in `remote-cluster/kustomization.yaml` |

```yaml
# VLAgent
spec:
  extraArgs:
    kubernetesCollector.extraFields: '{"cluster":"cluster-b"}'
```

Check that the argument reached the Pods. This must print the cluster name:

```bash
kubectl -n monitoring get pod -l app.kubernetes.io/name=vlagent -o yaml | grep extraFields
```

**2. Point `VMAgent` and `VLAgent` at the central VictoriaMetrics and VictoriaLogs.** These endpoints have no authentication by default, so expose them only on a private network or behind a proxy such as `vmauth`.

**3. Install the collector.** Set both values in `remote-cluster/kustomization.yaml`, switch `kubectl` to the other cluster, then run:

```bash
kubectl create namespace monitoring --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -k remote-cluster/
kubectl -n monitoring logs deploy/k8s-state-collector
```

**4. Check from the central cluster.** Repeat step 7 of the installation. `Kubernetes state` must list every cluster.

The alert rules run only in the central cluster. Your own rules must keep the label, for example `sum by (cluster, namespace)`. Otherwise the email says the cluster is unknown.

### Rename a cluster

Change the name in all three places from step 1 (in the central cluster: `externalLabels.cluster` of its `VMAgent` and `CLUSTER_NAME` in `config/settings.env`), apply them, and restart the collector and the agent. Nothing else is needed.

The platform recognises the cluster under its new name, because the UID of its `kube-system` namespace and the UIDs of its Pods do not change:

- The old name is not reported as a lost cluster (`ClusterMetricsMissing`, `K8sStateStale`), is not patrolled and does not fail the connection check. This needs kube-state-metrics and the collector in that cluster; without them the old name alerts as before.
- A problem already mailed under the old name is not mailed again under the new one. This holds for another cluster only: renaming the central cluster restarts the agent, which forgets what it has mailed, so problems that are still open are mailed once more.
- If only some of the places were changed, `AIAgentClusterNameConflict` tells you after 10 minutes which setting has which name. It cannot see a `VLAgent` that still sends the old name; an email about those logs then says that the cluster was renamed.
- A cluster that really disappears still alerts as before. If it disappears within an hour of the rename, the email carries the old name.

Old metrics, logs and dashboards stay under the old name. `LogErrorSpike` starts a new baseline for clusters that label their logs, so it stays silent for the first 30 minutes after the rename.

Set `KUBECTL_CONTEXT=true` in `config/settings.env` to add `--context <cluster>` to every command in the emails. Your kubeconfig contexts must have the same names as the clusters.

## Self-monitoring

When the platform itself breaks, Alertmanager emails you directly. These alerts never pass through the agent, so they still arrive when the agent or the LLM is broken:

| Alert | Fires when | Meaning |
|---|---|---|
| `AIAgentDown` | The agent has not been scraped for 5 minutes | No alert email is sent until it recovers |
| `AIAgentLLMDown` | The LLM check has failed for 10 minutes | Emails contain raw data only. The email states the reason, for example `HTTP 400: Model not found` |
| `AIAgentAnalysisFailing` | 2 or more analyses failed within 2 days. It clears 12 hours after the last failure | The LLM answers the check, but real analyses fail |
| `AIAgentMailFailing` | The agent gave up sending an email, after 3 attempts | An alert reached nobody |
| `AIAgentQueueStuck` | Alerts have been waiting for analysis for 30 minutes without a break | Emails are delayed. The agent is overloaded or stuck |
| `AIAgentClusterNameConflict` | For 10 minutes, one cluster has used different names for its metrics, its Kubernetes state or the agent, or two clusters have sent metrics under one name | The cluster name is set wrongly. The email names the setting and both names |

The LLM check is one small request every 5 minutes that asks the model to call a tool. It catches an unreachable server, a wrong API key, a model name that no longer exists, and a model that cannot call tools. It runs in its own thread, waits while an analysis is running, and times out after 20 seconds, so it does not slow down alert analysis. Set `LLM_CHECK_INTERVAL=0` in `config/settings.env` to turn it off; `AIAgentLLMDown` then never fires.

A single failed analysis or one failed LLM check does not send an email. A restart of the agent does not either.

> **Warning:** these emails use the same SMTP account and the same Secret (`alertmanager-gmail-auth`) as the agent. If the app password is revoked or the account is locked, the agent cannot send email and Alertmanager cannot tell you about it. Nothing arrives at all. To cover this case, add a second receiver that does not depend on that account, for example a chat webhook or another SMTP account, to the `AIAgent.+` route in `alerting/vmalertmanagerconfig.yaml`.

## Troubleshooting

| Symptom | What to check |
|---|---|
| Pod stays in `ContainerCreating` | A Secret from step 4 is missing |
| Pod restarts and logs `缺少設定` ("missing settings") | The listed values are empty in `config/settings.env` or in a Secret |
| `FAIL LLM` with HTTP 401 | The API key is wrong. Update the Secret, then run `kubectl -n monitoring rollout restart deploy/ai-agent` |
| `FAIL LLM` with HTTP 404 | `LLM_URL` is wrong. Do not include `/chat/completions` |
| `FAIL Kubernetes state` | The collector is not running in that cluster or cannot reach VictoriaLogs. `cluster name mismatch` means its `CLUSTER_NAME` differs from the metrics label; the message gives both names |
| `FAIL SMTP` | Use an app password, not the Gmail login password |
| `FAIL SMTP` with `CERTIFICATE_VERIFY_FAILED` | The server uses a private certificate, or `SMTP_HOST` is not a name in the certificate. See [On-premises SMTP server](#on-premises-smtp-server) |
| Alerts fire but no email arrives | Check the settings in step 2, then the agent log. `不需處理，不寄信` means the AI decided no action was needed |
| `AIAgentDown` email although the agent is running | VMAgent is not scraping the agent. See step 2 |
| `AIAgentLLMDown` email | The reason is in the email. Fix `LLM_URL`, `LLM_MODEL` or the Secret `ai-agent-llm`, then run the check from step 7 |
| No `AIAgent*` email although the agent is broken | `alerting/vmalertmanagerconfig.yaml` still contains `your.email@gmail.com`, or the SMTP account no longer works. Check with `kubectl -n monitoring get vmalertmanagerconfig alert-gmail-config -o yaml` |

## Configuration

| Goal | Change |
|---|---|
| Ignore some namespaces | `EXCLUDE_NAMESPACES` in `config/settings.env`, for example `test-*,dev` |
| Change or disable the patrol | `PATROL_INTERVAL`, in seconds. `0` disables it |
| Change how long repeats are suppressed | `DEDUPE_SECONDS`, 4 hours by default |
| Change the time zone of the emails | `TIMEZONE`, an IANA name, `Asia/Taipei` by default. See [Times in the emails](docs/deploy/mail-time.md) (Traditional Chinese) |
| Change or disable the LLM check | `LLM_CHECK_INTERVAL`, in seconds, 300 by default. `0` disables it. See [Self-monitoring](#self-monitoring) |
| Use another SMTP server | `SMTP_HOST` and `SMTP_PORT` (STARTTLS). Also update `smarthost` in `alerting/vmalertmanagerconfig.yaml`. For a private certificate, see [On-premises SMTP server](#on-premises-smtp-server) |
| Tell the AI what is normal in your environment | `config/knowledge.md` |
| Teach the AI how your team fixes things | `config/runbook.md` |
| Add metric or log queries | `config/queries.toml` |

Apply changes with `kubectl apply -k .`. The Pod restarts automatically and no new image is needed. Do not put passwords in these files.

## On-premises SMTP server

Mail is sent from two places: the agent, and Alertmanager for the platform's own alerts (`AIAgent*`). Configure both.

Set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER` and `MAIL_TO` in `config/settings.env`, and `smarthost`, `from`, `to` and `auth_username` in `alerting/vmalertmanagerconfig.yaml`. The server must support STARTTLS and login. Implicit TLS (usually port 465) is not supported.

If its certificate is self-signed or issued by a private CA, choose one option.

**Option 1: trust your CA (recommended).** Add the CA certificate, in PEM format, to the existing Secret:

```bash
kubectl -n monitoring patch secret alertmanager-gmail-auth \
  -p "{\"data\":{\"ca.crt\":\"$(base64 -w0 ca.crt)\"}}"
```

The agent uses `ca.crt` automatically. `SMTP_HOST` must be a name or IP address listed in the server certificate. For Alertmanager, uncomment the first `tls_config` in `alerting/vmalertmanagerconfig.yaml`.

**Option 2: skip verification.** Set `SMTP_TLS_SKIP_VERIFY=true` in `config/settings.env`, and uncomment the second `tls_config` in `alerting/vmalertmanagerconfig.yaml`. The connection is still encrypted, but anyone who can intercept it can read the SMTP password. If both options are set, the agent skips verification.

Apply and check:

```bash
kubectl apply -k .
kubectl apply -f alerting/vmalertmanagerconfig.yaml
kubectl -n monitoring rollout restart deploy/ai-agent
kubectl -n monitoring rollout status deploy/ai-agent
kubectl -n monitoring exec deploy/ai-agent -- python /app/check_connections.py
```

The last line shows `login succeeded (using ca.crt)` or `login succeeded (certificate not verified)`. This checks the agent only, not Alertmanager.

## Upgrade

```bash
git stash            # keep your local edits
git pull
git stash pop
kubectl apply -k .
kubectl apply -f alerting/
```

From v0.1.18 or older: the email now says which `VMRule` an alert comes from, and recognises [alert rules left behind by a removed service](docs/deploy/leftover-alert-rules.md). This needs the new image for the agent and for the collector in the central cluster, the new `config/queries.toml`, and one new read-only permission for the collector in `collector/alert-rules-rbac.yaml` (`get` and `list` on `vmrules`, `vmservicescrapes` and `vmpodscrapes`). `kubectl apply -k .` updates all of them. If you created the collector from the deployment guide, also run `kubectl apply -f collector/alert-rules-rbac.yaml`; if you built the ConfigMap `ai-agent-config` by hand, build it again from the new `queries.toml`. Without the permission everything works as before and the email says that the source of the rule is unknown. Collectors in other clusters need no upgrade. Who removed a service is read from the kube-apiserver audit log when it is stored in VictoriaLogs.

From v0.1.17 or older: every time in an email is now Taiwan time (`2026-12-29 11:58:36`) instead of UTC, and the last line of the email says so. Only the agent image changes: no setting, ConfigMap or rule needs an update, and collectors can stay on the old version. Set `TIMEZONE` only if you want another zone. Details are in [Times in the emails](docs/deploy/mail-time.md).

Correction to the v0.1.17 release notes: after the agent restarts, alerts that were already reported and are still firing are **not** emailed again right away. Alertmanager has already delivered them and resends them only after `repeat_interval`, 24 hours by default, and the patrol skips anything that is alerting. Expect the next email for such a problem at the next resend.

From v0.1.16 or older: errors that a program logs outside the message field (for example a database log wrapped in JSON) reach the AI only with the new agent image and the new `config/queries.toml`. `kubectl apply -k .` updates both. If you built the ConfigMap `ai-agent-config` by hand, build it again from the new `queries.toml` and `runbook.md`, and keep your own `knowledge.md`.

From v0.1.16 or older: [renaming a cluster](#rename-a-cluster) without false alerts needs the new agent image and the new `alerting/` rules in the central cluster. Collectors in other clusters need no upgrade, and data stored by older versions is recognised.

From v0.1.14 or older: the connection check moved into the image. `python /app/check_connections.py` works once the agent runs the new image, so run `kubectl apply -k .` first.

From v0.1.13 or older: `AIAgentLLMDown` needs the new agent image. The other [self-monitoring](#self-monitoring) alerts work as soon as `alerting/` is applied. Before applying, make sure `alerting/vmalertmanagerconfig.yaml` contains your address and not `your.email@gmail.com`, otherwise these emails go nowhere.

From v0.1.10 with Node Problem Detector installed: it moved from `kube-system` to `monitoring`. Remove the old one, then apply `node-problem-detector/` again:

```bash
kubectl -n kube-system delete daemonset,serviceaccount,vmpodscrape node-problem-detector --ignore-not-found
kubectl apply -f node-problem-detector/
```

From v0.1.6 or older: add `CLUSTER_NAME=<name>` to `config/settings.env` before applying, and remove the permissions the agent no longer needs:

```bash
kubectl delete clusterrolebinding,clusterrole ai-agent-readonly
```

## Uninstall

```bash
kubectl delete -f alerting/        # also removes the VMAlert named vmalert
kubectl delete -k .
kubectl -n monitoring delete secret ai-agent-llm
kubectl delete -f node-problem-detector/ --ignore-not-found
```

Then restore your previous alerting from the backup made in step 8, if you had any.

## Known limitations

- The AI can be wrong. Review every suggested command before running it.
- Times are converted to the email's time zone by code. A time that a program prints inside its own log message without a zone cannot be converted and is shown as logged; the time at the start of each log line is always converted.
- Workloads deliberately scaled to 0 are not treated as a problem. Add an `absent(up{...})` rule for critical services.
- Deduplication is kept in memory, so run only one replica. A restart clears it, but alerts that were already reported are emailed again only when Alertmanager resends them (`repeat_interval`, 24 hours).
- A problem that is not fixed is reported again about once a day.
- While the agent is down, only the `AIAgentDown` email is sent. Alertmanager resends alerts that are still firing after it recovers.
- The platform's own alerts (`AIAgent*`) use the same SMTP account as the agent. If that account stops working, no email arrives at all. See [Self-monitoring](#self-monitoring).
- `AIAgentLLMDown` checks the LLM with a tiny request. A failure that only happens with a real, large analysis is reported by `AIAgentAnalysisFailing`, after the second failure.
- Leftover alert rules are recognised conservatively: only rules loaded from a `VMRule`, only when every part of the service is gone for 5 minutes, and "removed on purpose" only with a matching entry in the kube-apiserver audit log. Otherwise the email lists both options or does not suggest removing the rule at all. Nothing is ever deleted automatically.
- Kubernetes state is up to one minute old. ConfigMap contents are never collected, so the AI can only name the ConfigMap to check.
- Commands are validated against the API schema of the central cluster, which can differ slightly from another Kubernetes version.
- The kernel log is collected from the moment `kernel-log` starts, plus the 10 minutes before. Debug messages are skipped. A Node whose kernel logs a lot, for example with firewall logging, adds that volume to VictoriaLogs.
- `NodeKernelError` ignores `OOMKilling`, because the kernel logs it for every container that exceeds its memory limit. `PodOOMKilled` reports those.
- `PVCAlmostFull` needs a storage driver that reports volume usage. `local-path` does not.

## Development

| Path | Content |
|---|---|
| `agent/` | The agent and the connection check, using only the Python standard library. All of it is in the image |
| `config/` | Queries, environment notes, repair runbook and settings |
| `deploy/` | Agent Deployment, Service and NetworkPolicy |
| `collector/` | Kubernetes state collector and its RBAC; `alert-rules-rbac.yaml` is the optional read access to alert rules and scrape configs |
| `remote-cluster/` | Installs only the collector in another cluster |
| `alerting/` | Alert rules and routing |
| `scripts/` | Query validation |
| `tests/` | Unit tests, faulty workloads and end-to-end scenarios |
| `platform/` | kube-state-metrics and the recording rules for the dashboards, applied by the deployment guide |
| `perses/dashboards/` | Perses dashboards: 2 log dashboards and 21 [community dashboards](perses/dashboards/README.md) (Apache-2.0) |
| `docs/deploy/` | Deployment guide for the whole platform (Traditional Chinese), how times in the emails are converted, how leftover alert rules are recognised, and the architecture diagram |

```bash
python3 -m unittest discover -s tests
sh tests/rules/run.sh      # checks the rule syntax and tests the rules and queries that count increases; needs PyYAML and podman or docker
sh tests/image.sh          # builds the image and runs the connection check in it as the Deployment does; needs podman or docker
```

`tests/e2e` creates 49 kinds of Kubernetes faults, lets the agent analyze the real alerts, runs the suggested commands in an isolated Pod and checks whether the workload recovers. **Never run it in production.** The `eval` step needs a Deployment named `ai-agent-eval`: a copy of `ai-agent` whose command is `sleep infinity`.

```bash
python3 tests/e2e/run.py up       # wait about 13 minutes for the alerts
python3 tests/e2e/run.py eval
python3 tests/e2e/run.py fix
python3 tests/e2e/run.py report
python3 tests/e2e/run.py down
```

Images are published to `ghcr.io/cooloo9871/ai-observability-agent` for amd64 and arm64. Pushing a `v*` tag runs the tests and publishes that version.

To release, make one commit that points the manifests and the deployment guide at the new version, tag that commit, and push both together. The guide pins the image and the files it downloads to the same version, and the unit tests fail if they differ:

```bash
OLD=$(sed -n 's/.*ai-observability-agent:\(.*\)/\1/p' deploy/deployment.yaml)    # the current version
NEW=x.y.z                                                                      # the version to release
sed -i "s/$(echo "$OLD" | sed 's/\./\\./g')/$NEW/g" deploy/deployment.yaml collector/collector.yaml \
  node-problem-detector/node-problem-detector.yaml docs/deploy/ai-observability-deploy.md
python3 -m unittest discover -s tests
git commit -am "Release v$NEW" && git tag "v$NEW" && git push origin main "v$NEW"
```

The image appears a few minutes after the push. Until then the new tag cannot be pulled.

## License

[MIT](LICENSE)
