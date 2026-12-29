# Perses dashboards

The 23 dashboards the [deployment guide](../../docs/deploy/ai-observability-deploy.md) applies to the Perses project `demo`. They are ready to apply as they are:

```bash
percli apply -d perses/dashboards/
```

## Sources and licences

| Files | Source | Licence |
|---|---|---|
| `kubernetes-logs-overview.yaml`, `kubernetes-logs-explorer.yaml` | Written for this project | MIT, see the [LICENSE](../../LICENSE) at the repository root |
| The other 21 files | [perses/community-dashboards](https://github.com/perses/community-dashboards), commit [`b9cc334`](https://github.com/perses/community-dashboards/tree/b9cc334017225d1752e0153539703539d92b3487/examples/dashboards/perses), directories `kubernetes/`, `node-exporter/` and `etcd/` under `examples/dashboards/perses/` | Copyright The Perses Authors. Apache License 2.0, see [LICENSE](LICENSE) in this directory |

## Changes to the community dashboards

Each of the 21 files starts with a comment that names its source file and lists its changes:

- All files: `project` changed from `perses-dev` to `demo`. The fields `createdAt`, `updatedAt` and `version` were removed from `metadata`. The YAML was written out again by a YAML library, so key order and quoting differ from upstream; the content is the same.
- `node-exporter-cluster-use-method.yaml`, `node-exporter-nodes.yaml`: `job="node"` changed to `job="node-exporter"`.
- `scheduler-overview.yaml`: `scheduler_e2e_scheduling_duration_seconds` changed to `scheduler_scheduling_attempt_duration_seconds`, the name Kubernetes 1.35 uses.

`proxy-overview.yaml` shows kube-proxy metrics. It stays empty on a cluster that does not run kube-proxy or does not scrape it.
