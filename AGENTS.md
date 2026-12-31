# Cluster State - Agent Guide

## Overview

Infrastructure-as-Code repository for a Kubernetes (K3s) cluster. All services have been fully migrated to Kubernetes. Nomad has been decommissioned.

## Architecture

- **Kubernetes (K3s)** - Primary workload orchestration (all services)
- **Flux** - GitOps reconciler for cluster state
- **Kustomize** - Manifest composition and validation
- **Cilium** - Kubernetes CNI with network policies
- **Traefik** - Ingress controller (K8s IngressRoutes)
- **External Secrets Operator** - Historical only; there is no active controller/CRD in the current cluster
- **SeaweedFS** - RWX PVCs, filer, volume servers, and S3-compatible object storage
- **External shared PostgreSQL** - MartiniBar (`192.168.1.10:5433`), docker-compose managed (`hosts/martinibar/postgres/`), not reconciled by Flux; holds application databases and SeaweedFS filer metadata
- **local-path / local-path-retain** - Node-local RWO storage for database-heavy services and telemetry
- **Synology NFS static PVs** - Read-only media shares for Iris and Plex

## Documentation

See the `docs/` directory for detailed documentation:
- [docs/README.md](docs/README.md) - Documentation index
- [docs/storage-troubleshooting.md](docs/storage-troubleshooting.md) - Current storage troubleshooting guide
- [docs/seaweedfs-migration.md](docs/seaweedfs-migration.md) - Completed Gluster/Ganesha/MinIO to SeaweedFS migration record
- [docs/seaweedfs-bucket-audit.md](docs/seaweedfs-bucket-audit.md) - SeaweedFS filer `/buckets` audit workflow, current bucket baseline, and cleanup-candidate rules
- [docs/litestream-recovery.md](docs/litestream-recovery.md) - Litestream backup corruption recovery runbook
- [hosts/martinibar/postgres/README.md](hosts/martinibar/postgres/README.md) - Shared PostgreSQL on MartiniBar: compose layout, PG18 cutover runbook, rollback, accepted risks

## Project Structure

```
clusters/
  k3s-homelab/
    flux-system/              # Flux install, GitRepository, Receiver, ordered Kustomizations
apps/                         # Application workloads
infrastructure/               # Storage, platform, shared services, observability
drivers/                      # Custom driver source trees and CI build inputs
hosts/                        # Host-level services outside Kubernetes (MartiniBar docker-compose)
scripts/                      # Validation and operational helpers
```

## Cluster Nodes

| Node | IP | Architecture | Role |
|------|-----|--------------|------|
| Hestia | 192.168.1.5 | amd64 | Control-plane/etcd member, NVIDIA GPU, local-path workloads |
| Heracles | 192.168.1.6 | arm64 | Control-plane/etcd member, SeaweedFS volume server |
| Nyx | 192.168.1.7 | arm64 | Worker node (no etcd vote), SeaweedFS volume server |
| Hades | 192.168.1.8 | arm64 | Control-plane/etcd member, SeaweedFS volume server |

### Storage Paths (on Hestia)

| Path | Description |
|------|-------------|
| `/mnt/csi/` | Legacy CSI backups |
| `/var/lib/docker/volumes/` | Docker volume backups |

### Host Firewall (Hestia only)

Hestia runs Fedora with `firewalld` active; heracles and nyx do not. Cilium-managed interfaces (`cilium_host`, `cilium_net`, `cilium_vxlan`, `lxc+`) must be in firewalld's `trusted` zone so pod→host same-node traffic bypasses the `FedoraServer` filter chain. Pod-network enforcement is handled by `CiliumNetworkPolicy`, not the host firewall.

This is **not** currently managed in cluster desired state. Re-apply with the idempotent script after a host rebuild:

```bash
ssh 192.168.1.5 'bash -s' < scripts/hestia-firewalld-setup.sh
```

Symptom when this drifts: a new Cilium/Hubble component on hestia fails with `no route to host` / `Host is unreachable` on its gRPC port (e.g. `hubble-relay` → `hubble-peer:4244`). Historical fixes also had to open `8472/udp` (VXLAN) and `4240/tcp` (cilium health) — see `specs/003-nomad-to-kubernetes/findings.md`.

## Common Commands

### Flux / Kustomize

```bash
# Render/schema only: follow actual Flux spec.path graph plus inactive candidates
./scripts/validate_kustomize.sh

# Explicit paths check ONLY these renders, without unrelated application suites
./scripts/validate_kustomize.sh infrastructure/storage/nfs-csi apps

# Focused client-only regression checks (no live cluster)
uv --no-config run --locked --script scripts/test_render_schema.py
./scripts/test_restic_backup.sh

# Render the root Flux objects (does NOT render all child workloads)
kubectl kustomize clusters/k3s-homelab > /dev/null

# Bootstrap or refresh Flux system objects
kubectl apply -k clusters/k3s-homelab/flux-system

# Check Flux status
kubectl get gitrepositories,kustomizations,receivers -n flux-system

# Receiver webhook path for GitLab
kubectl get receiver cluster-state -n flux-system -o jsonpath='{.status.webhookPath}'
```

### Kubernetes

For client-only validation dependencies, exact Flux Schema v0.17.0 tool/catalog
pins, scratch installation and architecture support, see [README validation](README.md#validation).
Do not fold application/security/admission suites back into `validate_kustomize.sh`.
An ordinary Restic image update belongs in its source Kustomization, not in a
second version assertion in `test_restic_backup.sh`.

```bash
# KUBECONFIG is already set in the shell environment — kubectl works directly
kubectl get pods

# Common commands
kubectl get pods -n default
kubectl logs <pod-name> -n default
kubectl logs <pod-name> -n default --previous  # Previous container logs
kubectl describe pod <pod-name> -n default
kubectl exec -it <pod-name> -n default -- /bin/sh
kubectl delete pod <pod-name> -n default  # Force restart

# Check all services
kubectl get deployments,statefulsets,cronjobs -n default

# Rollout restart (redeploy without config change)
kubectl rollout restart deployment/<name> -n default
```

### SSH to Nodes

```bash
# Use /usr/bin/ssh to avoid shell aliases
/usr/bin/ssh 192.168.1.5 "command"

# Data operations (run on Hestia to avoid timeouts)
/usr/bin/ssh 192.168.1.5 "rsync -av --progress <src>/ <dst>/"
```

## Observability (Loki)

Logs are collected from all pods and host system journals by Grafana Alloy (DaemonSet) and shipped to Grafana Loki. Query logs via **Grafana Explore** at https://grafana.brmartin.co.uk — select the "Loki" datasource.

### Common LogQL Queries

```bash
# All logs from the default namespace (last 1h) — run via Loki API
LOKI_POD=$(kubectl get pod -l app.kubernetes.io/name=loki -n default -o name | head -1)

# Recent logs from a specific container
kubectl exec -n default $LOKI_POD -- \
  wget -qO- 'http://localhost:3100/loki/api/v1/query_range?query={namespace="default",container="gitlab-webservice"}&limit=20'

# Count log entries by container (last hour)
# Use Grafana Explore with: sum by (container) (count_over_time({namespace="default"}[1h]))

# Search for errors across all pods
# LogQL: {cluster="k3s-homelab"} |= "error"

# Log rate per minute for a specific service
# LogQL: sum(rate({namespace="default",container="traefik"}[1m]))

# Journal logs (systemd units)
# LogQL: {job="journal"} | unit="k3s.service"

# Syslog / auth.log
# LogQL: {job="node/syslog"}
# LogQL: {job="node/auth"}
```

### Label Schema

All logs carry these labels: `namespace`, `pod`, `container`, `node`, `cluster="k3s-homelab"`, `job`

Host logs additionally carry: `unit` (journal), `job="node/syslog"` or `job="node/auth"`

## Naming Conventions

- SeaweedFS PVCs usually keep the migrated `-sw` suffix, e.g. `<service>-config-sw`
- Martinibar volumes: `martinibar_prod_<service>_<type>`

## Storage: PVC vs hostPath

**For new shared persistent app data, use PVCs with the `seaweedfs` StorageClass:**

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: myapp-data
  namespace: default
spec:
  storageClassName: seaweedfs
  accessModes:
    - ReadWriteMany
  resources:
    requests:
      storage: 1Gi
```

**For node-local database or telemetry data, prefer `local-path-retain` unless the service already has a different established storage model:**

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: myapp-db
  namespace: default
spec:
  storageClassName: local-path-retain
  accessModes:
    - ReadWriteOnce
  resources:
    requests:
      storage: 1Gi
```

**Key differences:**
| Aspect | SeaweedFS PVC | local-path-retain PVC |
|--------|----------------|-----------------------|
| Access | RWX | RWO, node-local |
| Best for | Shared app files, uploads, cache | SQLite/Postgres-like local disk needs |
| Data on PVC delete | Retained by StorageClass | Retained by StorageClass |
| Scheduling | Any node with CSI support | Bound to selected node |

## Critical Warnings

- **SQLite on Network Storage**: Use ephemeral disk with litestream for SQLite databases. Network filesystems cause locking issues.
- **SQLite WAL Mode**: Litestream requires WAL mode. Empty WAL files need a write to initialize the header.
- **GitOps discipline**: Do not hand-edit live objects as a durable fix. Commit the manifest change here and let Flux reconcile it.
- **Secret management**: Avoid `kubectl apply` for live Secrets. It stores a copy of the secret in `kubectl.kubernetes.io/last-applied-configuration` metadata. Use `kubectl patch` or explicit recreate flows instead.
- **Flux storage prune policy**: `storage-classes` and `storage-access` use `prune: true`; `storage` and `storage-backups` use `prune: false`. Keep the SeaweedFS runtime non-pruning because it owns the live backend, the data-bearing pods use retained host paths, and accidental manifest deletion is more likely to cause cluster-wide storage outage than direct data loss. If you need more pruning in this area, split the runtime further first rather than flipping it wholesale.
- **Traefik `allowEncodedSlash`**: Both Traefik instances have `encodedCharacters.allowEncodedSlash: true` set on the `websecure` entrypoint. This is required for GitLab's API (project slugs use `%2F` as a namespace separator). The setting is safe here because all routing is host-based — no path-based ACLs exist that `%2F` could bypass. If you ever add a Traefik rule using `Path`/`PathPrefix` to enforce access control, re-evaluate this. Keep the flag when re-rendering or updating the Traefik manifests.

## Debugging Tips

### Mail Stack Operations

**lldap admin UI**: https://ldap.brmartin.co.uk — local admin credentials in `lldap-admin-secret` K8s secret.

**Add a new mail account**:
1. Log into lldap, create user with `mail=user@brmartin.co.uk`
2. Add user to `mail-users` group
3. Set password via: `kubectl exec -n default -l app=lldap -- /app/lldap_set_password --base-url http://localhost:17170 --admin-username admin --admin-password <pw> --username <user> --password <pw>`
4. Create mailbox directory (handled automatically by Dovecot on first login)

**Disable a mail account**: Remove user from `mail-users` group in lldap. Dovecot's passdb group check enforces this — auth fails immediately.

**DKIM key rotation** (if keys need to change):
```bash
kubectl create secret generic dkim-keys -n default \
  --from-file=brmartin.co.uk.dkim.key=<new_key_file> \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl rollout restart deployment/rspamd -n default
```

**Rspamd web UI** (port-forward): `kubectl port-forward -n default svc/rspamd 11334:11334`

**Dovecot common commands**:
```bash
# Test LDAP auth
kubectl exec -n default dovecot-0 -- doveadm auth test user@brmartin.co.uk <password>
# List mailboxes
kubectl exec -n default dovecot-0 -- doveadm mailbox list -u user@brmartin.co.uk
# Message counts
kubectl exec -n default dovecot-0 -- doveadm mailbox status -u user@brmartin.co.uk "messages" INBOX
# Recent errors
kubectl exec -n default dovecot-0 -- doveadm log errors
```

**Migrate a new mailbox** (if mailcow-encrypted source): Use the dovecot-decrypt container pattern — see TASK notes in `specs/012-k8s-mail-server/tasks.md`. Plain Maildir sources should be copied through a pod that mounts the live mail PVC, not through retired host storage paths.

**wildcard TLS renewal**: cert-manager manages `wildcard-brmartin-tls` in the `default` and `kube-system` namespaces. Reloader restarts mail pods when the secret changes.
```bash
kubectl get certificate wildcard-brmartin-tls -n default
kubectl get certificate wildcard-brmartin-tls -n kube-system
kubectl describe certificate wildcard-brmartin-tls -n default
kubectl get secret wildcard-brmartin-tls -n default -o yaml
```

### Litestream Issues
- Check logs: `kubectl logs <pod> -c litestream`
- "database disk image is malformed" during checkpoint = WAL/database mismatch
- Fix: Stop allocation, restore clean database, remove `-wal` and `-shm` files, restart
- **Version compatibility**: Litestream 0.5.x uses LTX format, 0.3.x uses generations format. These are NOT compatible. Ensure restore and replicate use the same version.

### Litestream Backup Corruption Recovery
Current litestream consumers write to the SeaweedFS S3 gateway. Secret mappings and manual rotation/repair steps live in [docs/seaweedfs-s3-identities.md](docs/seaweedfs-s3-identities.md), and the current bucket recovery procedure lives in [docs/litestream-recovery.md](docs/litestream-recovery.md).

### Current Storage Architecture

```
SeaweedFS volume servers (Heracles, Nyx) ─┐
                                          ├─> SeaweedFS filer -> CSI driver -> RWX PVCs
SeaweedFS master quorum (all nodes) ──────┘
                                          └─> SeaweedFS S3/COSI -> object consumers
```

**Key points:**
- `seaweedfs` is the RWX StorageClass for shared app data.
- `local-path-retain` is used for node-local RWO data such as Loki, VictoriaMetrics, and Postfix spool.
- Static Synology NFS PVs are used for read-only media shares.
- Restic backs up restore-critical SeaweedFS PVCs through explicit read-only PVC mounts (`restic-critical-pvc-backup`) and runs repository prune/check separately (`restic-repo-maintenance`). The legacy whole-root `/buckets` CronJob/PV/PVC has been removed; do not recreate scheduled filer-root scans.
- GlusterFS and NFS-Ganesha were retired from live hosts on May 30, 2026; archived history is in `docs/archived/`.

### SeaweedFS PVC Issues

**PVC stuck in Pending:**
```bash
kubectl describe pvc <pvc-name> -n <namespace>
kubectl get pods -n default -l app=seaweedfs -o wide
kubectl logs -n default deploy/seaweedfs-csi-controller -c csi-seaweedfs
```

**Mounted pod reports `Transport endpoint is not connected`:**
```bash
kubectl get pod <pod-name> -n <namespace> -o wide
kubectl delete pod <pod-name> -n <namespace>
```

SeaweedFS CSI uses FUSE mounts. Existing pods do not always recover after a CSI node or mount daemon rollout; recreated pods remount cleanly.

### Retired Gluster/Ganesha Verification

Use this guard before assuming any retired storage component is active again:

```bash
scripts/retire-gluster-ganesha.sh --node hestia
scripts/retire-gluster-ganesha.sh --node heracles
scripts/retire-gluster-ganesha.sh --node nyx
```

The script verifies that `glusterfs-nfs` is absent and no Gluster/Ganesha units, processes, mounts, hostPath references, or storage listener ports are active.

### NVIDIA GPU / Device Plugin
Hestia has an NVIDIA GTX 1070 with time-slicing configured (2 virtual GPUs). Ollama and Plex both request GPU resources.

**GPU not visible to K8s (0 capacity):**
The NVIDIA device plugin can silently stop advertising GPUs while its pod remains Running/Ready. Symptoms: pods requesting `nvidia.com/gpu` stuck in Pending with `Insufficient nvidia.com/gpu`.

```bash
# Verify GPU works at host level
/usr/bin/ssh 192.168.1.5 "nvidia-smi"

# Check K8s GPU capacity (should show 2)
kubectl describe node hestia | grep nvidia.com/gpu

# Fix: restart the device plugin pod
kubectl delete pod -n kube-system -l app=nvidia-device-plugin-daemonset
```

## Observability Stack

### VictoriaMetrics (Metrics Collection)
- **URL**: https://victoriametrics.brmartin.co.uk
- **Purpose**: Drop-in Prometheus replacement, collects and stores metrics from Kubernetes nodes, pods, and services
- **Storage**: emptyDir with hourly backup to SeaweedFS S3
- **Retention**: 30 days
- **Scraping**: Auto-discovers targets via Kubernetes API and `prometheus.io/*` annotations
- **Supplementary**: node-exporter (DaemonSet) and kube-state-metrics for host and K8s object metrics

**Common queries** (PromQL-compatible):
```promql
# CPU usage by node
100 - (avg(rate(node_cpu_seconds_total{mode="idle"}[5m])) by (instance) * 100)

# Memory usage by node
100 * (1 - (node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes))

# Pod restarts
increase(kube_pod_container_status_restarts_total[1h])
```

### Grafana (Visualization)
- **URL**: https://grafana.brmartin.co.uk
- **Auth**: Keycloak SSO (prod realm)
- **Data Source**: VictoriaMetrics (auto-configured, Prometheus-compatible)
- **Storage**: local-path PVC for dashboards and SQLite DB

**Useful dashboards** (import by ID):
- Kubernetes Cluster Overview: 6417
- Kubernetes Pods: 6336
- Node Exporter Full: 1860
- Traefik: 4475

### Meshery (Service Mesh Management)
- **URL**: https://meshery.brmartin.co.uk
- **Purpose**: Manages and visualizes Cilium service mesh
- **Features**: Service topology, performance testing, configuration management

### Adding Prometheus Metrics to Services

To expose metrics from your service to Prometheus, add these annotations to your Kubernetes Service:

```yaml
apiVersion: v1
kind: Service
metadata:
  name: myapp
  annotations:
    prometheus.io/scrape: "true"
    prometheus.io/port: "8080"
    prometheus.io/path: /metrics
```

## CI/CD

### ACT Toolchain Image

The `ben/act` project in GitLab provides a multiarch CI toolchain image (`registry.brmartin.co.uk/ben/act:latest`) with:
- Node.js 20, Python 3, uv, Java 21, Maven, Gradle, Android SDK, Go, `kubectl`, `kustomize`, and security tooling
- Used for driver builds, manifest validation, and general CI tasks

### In-Cluster Registry Bypass

CI jobs push/pull images to the GitLab registry without going through Traefik:

1. **CoreDNS rewrite** (manual, in `coredns-custom` ConfigMap in `kube-system`): rewrites `registry.brmartin.co.uk` to the `gitlab-registry-internal` K8s service
2. **Internal service** (`apps/gitlab/service-default-gitlab-registry-internal.yaml`): listens on port 443 (plain HTTP), forwards to registry pod on 5000. Port 443 because GitLab's `CI_REGISTRY` variable includes `:443`
3. **registries.conf** (`infrastructure/shared-services/gitlab-runner/configmap-default-gitlab-runner-registries-conf.yaml`): mounted into CI job pods at `/etc/containers/registries.conf`, marks the registry as `insecure` so buildah uses HTTP instead of TLS

### Cluster-State Pipeline

This repo has its own `.gitlab-ci.yml` with three stages:
- **compile**: build custom driver binaries when their source changes
- **package**: publish driver images
- **validate**: render the Flux/Kustomize entrypoints on merge requests and `main`

Flux is the deployer for cluster state. Merging to `main` and delivering the GitLab webhook is the deployment path.

### GitLab CLI

`glab` is installed and authenticated. Prefer it over the REST API with `PRIVATE-TOKEN` — the token may not have visibility into all projects.

```bash
# List all projects
glab api projects --paginate | jq '.[].path_with_namespace'

# Retry a failed job
glab api --method POST projects/<id>/jobs/<job-id>/retry

# Get pipeline status
glab api "projects/<id>/pipelines?ref=main&status=success&per_page=1"
```

## Links

- GitLab: https://git.brmartin.co.uk
- SeaweedFS Master UI: https://seaweedfs.brmartin.co.uk
- SeaweedFS Filer UI: https://seaweedfs-filer.brmartin.co.uk
- Keycloak (SSO): https://sso.brmartin.co.uk
- VictoriaMetrics: https://victoriametrics.brmartin.co.uk
- Grafana: https://grafana.brmartin.co.uk
- Headlamp: https://headlamp.brmartin.co.uk
- Meshery: https://meshery.brmartin.co.uk

## Services (K8s)

| Service | Type | Notes |
|---------|------|-------|
| searxng | Deployment | Search engine |
| nginx-sites | Deployment | Static sites (brmartin.co.uk, martinilink.co.uk) |
| vaultwarden | Deployment | Password manager |
| seerr | Deployment | Media requests, Seerr runtime, Litestream backup; `overseerr.brmartin.co.uk` redirects here during bookmark migration |
| ollama | Deployment | LLM inference, GPU on Hestia |
| seaweedfs-s3 | Deployment | S3-compatible object storage endpoint |
| keycloak | Deployment | SSO/OAuth |

| nextcloud | Deployment | File sync |
| matrix | Multiple | 6 components (synapse, mas, whatsapp-bridge, nginx, element, cinny) |
| gitlab | Multiple | CNG multi-container (webservice, workhorse, sidekiq, gitaly, redis, registry), SSH via NodePort 30022, external PostgreSQL |
| restic-critical-pvc-backup | CronJob | Scoped restore-critical SeaweedFS PVC backup (daily 3am); legacy whole-root `restic-backup` removed |
| gitlab-runner | Deployment | CI runners (amd64 + arm64) |
| open-webui | Deployment | LLM chat UI, with valkey + postgres sidecars |
| plextraktsync | CronJob | Plex/Trakt sync (every 2 hours) |
| plex | StatefulSet | Media server, NVIDIA GPU, sqlite3 .backup CronJob to SeaweedFS S3 |

| lldap | Deployment | Lightweight LDAP — user/group store for mail stack; admin UI at ldap.brmartin.co.uk (local admin credentials); Keycloak federates users READ_ONLY |
| mail | Multiple | Postfix (SMTP), Dovecot (IMAP/POP3/LMTP), Rspamd (spam+DKIM), SoGO (webmail), mail-redis; mailboxes on SeaweedFS PVCs, Postfix spool on `local-path-retain`; DKIM keys in `dkim-keys` Secret; TLS via cert-manager-managed `wildcard-brmartin-tls` Secret; mail ports via hostPort on Hestia |
| tautulli | Deployment | Plex monitoring/statistics |
| loki | Deployment | Log aggregation backend (SeaweedFS-backed S3 storage, 30-day retention) |
| alloy | DaemonSet | Log collection — tails pod logs + journal + syslog on all 3 nodes, ships to Loki |
| athenaeum | Multiple | Knowledge wiki (backend, frontend, redis), Keycloak SSO, Ollama for fact extraction |
| headlamp | Deployment | K8s web dashboard, Keycloak OIDC, kube-system namespace |
| jayne-martin-counselling | Deployment | Static counselling website |
| iris | Deployment | Self-hosted media server (Movies & TV) |
| victoriametrics | Deployment | Metrics collection (Prometheus replacement), SeaweedFS S3 backup |
| node-exporter | DaemonSet | Host metrics collection |
| kube-state-metrics | Deployment | Kubernetes object metrics |
| hubble-ui | Deployment | Cilium network flow visualization, kube-system namespace |
| goldilocks | Deployment | VPA recommendations dashboard, kube-system namespace |

## Active Technologies
- YAML (plain Kubernetes manifests), Kustomize, Flux v2
- Kubernetes (K3s 1.34+), Cilium CNI, Traefik Ingress
- SeaweedFS CSI, filer, volume servers, COSI driver, and S3 gateway
- local-path and local-path-retain StorageClasses
- Synology NFS static PVs for media
- Grafana Loki 3.x (monolithic, SeaweedFS-backed S3 storage, 30-day retention)
- Grafana Alloy 1.x DaemonSet (pod logs + systemd journal + syslog/auth collection)
- GitLab CNG container images (registry.gitlab.com/gitlab-org/build/cng)
- External PostgreSQL (192.168.1.10:5433) for GitLab

## GitLab Upgrades

GitLab CNG image tags and the schema-migrations trigger live in `apps/gitlab/kustomization.yaml`.

- GitLab upgrades are two-step in GitOps: bump `migrationVersion` first and wait for the versioned migrations `Job` to complete, then bump `appVersion` to roll the GitLab deployments.
- The GitLab component images are re-tagged from `appVersion` at Kustomize build time.
- The migrations `Job` image and versioned name are driven by `migrationVersion`, so a migration bump creates a fresh one-shot job instead of trying to mutate a completed `Job`.
- If migrations are run against the current live app version, restart `gitlab-webservice` and `gitlab-sidekiq` after the job completes so Rails reloads post-migrate schema changes.
- External PostgreSQL (192.168.1.10:5433) for lldap and SoGO (mail stack)

## Recent Changes
- 012-k8s-mail-server: Migrated mailcow to standalone K8s mail stack (Postfix+Dovecot+Rspamd+SoGO+lldap); mailcow Docker Compose decommissioned; Keycloak LDAP federation configured; Dovecot group-enforcement via two-passdb chain (mail-users group in lldap)
- 011-loki-migration: Replaced 3-node Elasticsearch + Kibana + Elastic Agent with Grafana Loki (monolithic, SeaweedFS-backed) + Grafana Alloy DaemonSet; freed ~100GB NVMe and ~11GB RAM
- 011-traefik-encoded-slash: Enabled `allowEncodedSlash` on both Traefik instances so GitLab API slugs (`namespace%2Fproject`) work correctly with `glab`
- 010-observability-stack: Added VictoriaMetrics, Grafana, and Meshery for cluster observability
- 009-es-multi-node-cluster: Migrated Elasticsearch from single-node on GlusterFS to 3-node cluster (2 data + 1 tiebreaker) on local NVMe storage
- 008-gitlab-multi-container: Migrated GitLab from Omnibus to CNG multi-container architecture (webservice, workhorse, sidekiq, gitaly, redis, registry)
- 007-jayne-martin-k8s-migration: Migrated Jayne Martin Counselling to Kubernetes, decommissioned Nomad
- 006-elk-k8s-migration: Migrated ELK stack from Nomad to Kubernetes
- 005-k8s-volume-provisioning: Added NFS Subdir External Provisioner for automatic PVC directory creation
- 004-nomad-to-k8s-migration: Migrated most services from Nomad to Kubernetes (K3s)
