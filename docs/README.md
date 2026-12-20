# Cluster Documentation

This directory contains documentation for the K8s (K3s) cluster infrastructure.

## Documents

### Node boot and kernel policy

- **[raspberry-pi-kernel-policy.md](raspberry-pi-kernel-policy.md)** - Accepted official kernel exception, package/staging ownership, independent watchdog recovery and boot-critical image authentication.

### Observability

- **[process-metrics.md](process-metrics.md)** - Alloy's native host/process collection, bounded groups, queries, and rollout acceptance.

- **[elasticsearch-pipelines.md](elasticsearch-pipelines.md)** - Historical Elasticsearch ingest pipeline notes.

### Applications

- **[temporal-operations.md](temporal-operations.md)** - Temporal 1.31.2 schema ordering, immutable shard/runtime identity, manual Secret contract, restore fencing, and non-secret verification.
- **[seerr-cutover.md](seerr-cutover.md)** - Historical Seerr cutover record for the legacy Overseerr hostname redirect.
- **[seerr-postgres-migration.md](seerr-postgres-migration.md)** - Historical Seerr SQLite-to-PostgreSQL migration runbook, including the maintenance-window pgloader flow and the live fixes discovered during cutover.

### Host services

- **[hosts/martinibar/postgres/README.md](../hosts/martinibar/postgres/README.md)** - Shared PostgreSQL on MartiniBar: compose layout, PG18 cutover runbook, rollback, and accepted risks.

### Storage

- **[storage-troubleshooting.md](storage-troubleshooting.md)** - Current storage troubleshooting for SeaweedFS, local-path volumes, Synology NFS static PVs, and disk pressure.
- **[hestia-raid0-removal-runbook.md](hestia-raid0-removal-runbook.md)** - Maintenance runbook for removing Hestia's mixed-device btrfs RAID0 root and isolating etcd from CI/container runtime churn.
- **[seaweedfs-s3-identities.md](seaweedfs-s3-identities.md)** - Current SeaweedFS S3 identities, secret mappings, and manual credential rotation/repair procedure.
- **[seaweedfs-cosi.md](seaweedfs-cosi.md)** - COSI-first SeaweedFS S3 control-plane runbook.
- **[seaweedfs-bucket-audit.md](seaweedfs-bucket-audit.md)** - Durable runbook for auditing `/buckets`, including `pvc-*` CSI paths, named S3 buckets, and cleanup candidates.
- **[seaweedfs-released-pv-audit.md](seaweedfs-released-pv-audit.md)** - Audit baseline for released SeaweedFS PVs, cleanup candidates, and retained archive volumes.
- **[litestream-recovery.md](litestream-recovery.md)** - Historical SeaweedFS-era Litestream recovery record from the pre-PostgreSQL Seerr runtime.
- **[seaweedfs-migration.md](seaweedfs-migration.md)** - Completed migration record from GlusterFS/NFS-Ganesha/MinIO to SeaweedFS.

### Archived Storage

- **[archived/glusterfs-architecture.md](archived/glusterfs-architecture.md)** - Historical GlusterFS architecture.
- **[archived/nfs-ganesha-migration.md](archived/nfs-ganesha-migration.md)** - Historical NFS-Ganesha migration and build notes.
- **[archived/gluster-ganesha-storage-troubleshooting.md](archived/gluster-ganesha-storage-troubleshooting.md)** - Historical Gluster/Ganesha troubleshooting runbook.

## Quick Reference

### Key Components

| Component | Purpose | Config Location |
|-----------|---------|-----------------|
| K3s | Kubernetes distribution | `clusters/k3s-homelab/` |
| SeaweedFS | RWX PVCs, S3 gateway, filer, volume servers | `infrastructure/storage/seaweedfs/` |
| local-path / local-path-retain | Node-local RWO volumes for databases and telemetry | `infrastructure/storage/storage-classes/` |
| Synology NFS static PVs | Read-only media shares for Iris and Plex | `apps/iris/`, `apps/media-centre/` |
| Shared PostgreSQL (MartiniBar) | Application databases + SeaweedFS filer metadata | `hosts/martinibar/postgres/` |
| Grafana Alloy | Pod, journal, syslog, and auth log collection | `infrastructure/observability-core/alloy/` |
| Grafana Loki | Log storage and query backend | `infrastructure/observability-core/loki/` |

### Node IPs

| Node | IP | Roles |
|------|-----|-------|
| Hestia | 192.168.1.5 | K3s control-plane/etcd, NVIDIA GPU, local-path workloads |
| Heracles | 192.168.1.6 | K3s control-plane/etcd, SeaweedFS volume server |
| Nyx | 192.168.1.7 | K3s control-plane/etcd, SeaweedFS volume server |

### Common Commands

```bash
# K8s commands
kubectl get pods -n default
kubectl logs <pod-name> -n default

# Storage health
kubectl get pods -n default -l app=seaweedfs -o wide
kubectl get storageclass,pv,pvc -A
kubectl get events -A --field-selector reason=FreeDiskSpaceFailed --sort-by=.lastTimestamp
kubectl get nodes -o wide

# Render cluster state
./scripts/validate_kustomize.sh
kubectl kustomize clusters/k3s-homelab > /dev/null
```

## History

### January 2026: NFS-Ganesha Migration

GlusterFS DHT fileid instability under kernel NFS re-export caused repeated stale handles. The cluster migrated to NFS-Ganesha V9.4 with FSAL_GLUSTER as an interim stabilization layer.

### April-May 2026: SeaweedFS Migration and Gluster Retirement

The cluster migrated persistent workload storage and object storage to SeaweedFS, removed `glusterfs-nfs`, retired MinIO, and removed host-level GlusterFS/NFS-Ganesha services and brick data from all nodes on May 30, 2026.
