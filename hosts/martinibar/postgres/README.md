# Shared PostgreSQL on MartiniBar

Shared PostgreSQL instance used by nearly every cluster service and by the
SeaweedFS filer metadata store (`seaweedfs_filer`). Runs as a single Docker
container on the Synology NAS — **not** in Kubernetes and **not** reconciled by
Flux. This directory is the source of truth for how it is deployed.

## Facts

- Host: MartiniBar (Synology DS1512+), `bmartin@192.168.1.10`, Docker 20.10.3 /
  docker-compose 1.28.5 (run compose with `sudo`).
- Endpoint: `192.168.1.10:5433` → container `5432` (`network_mode: bridge`,
  default `docker0` bridge, gateway `172.17.0.1`).
- Image: `pgvector/pgvector:pg18`, digest-pinned in `docker-compose.yml`
  (official `postgres:18` + `pgvector 1.0.0`). All other extensions in use are
  stock contrib shipped by the official image: `pg_trgm`, `pgcrypto`,
  `btree_gist`, `btree_gin`, `uuid-ossp`, `pg_stat_statements`.
- Data directory: `/volume1/docker/postgres18-20261220T175446Z`
  (convention: `postgres<major>-<UTC-timestamp>`; previous major kept as
  `/volume1/docker/postgres17-20260524T142527Z` for rollback). The PG18
  official image refuses a mount at `/var/lib/postgresql/data` and stores data
  at `/var/lib/postgresql/18/docker`, so compose mounts the directory at
  `/var/lib/postgresql` and the cluster's PGDATA is
  `/volume1/docker/postgres18-20261220T175446Z/18/docker`.
- Compose files on the NAS live in `/volume1/docker/postgres/`
  (`docker-compose.yml` copied from this directory + git-ignored `.env`).
- Consumers: gitlab, matrix (synapse/mas/bridges/syncv3), keycloak, lldap,
  nextcloud, seerr, temporal, glitchtip, openwebui, feedback, vaultwarden,
  sogo, iris, hindsight, pgadmin, n8n, athenaeum, maybe, volts — and SeaweedFS
  filer metadata (`seaweedfs-filer-postgres` secret). PostgreSQL down = cluster
  storage down.
- `max_connections` is **150** (the stock `postgresql.conf` still carries the
  default 100). It and the other non-default server settings are passed as
  `-c` flags in `docker-compose.yml` and mirrored live in
  `postgresql.auto.conf` (`ALTER SYSTEM`). The cluster connection budget
  (`scripts/validate_shared_postgres_budget.py`) assumes 150.

## Server configuration

`docker-compose.yml` passes the non-default server settings as `postgres -c`
arguments. Command-line options override `postgresql.conf` and
`postgresql.auto.conf`, so a container recreate from the compose file keeps
them even if `postgresql.auto.conf` is not carried over. The live instance also
holds the same values in `postgresql.auto.conf` (set with `ALTER SYSTEM` on
2026-12-31); after the next planned recreate, `ALTER SYSTEM RESET` the
duplicated keys so the compose file is the only source of truth.

| setting | value | why |
|---|---|---|
| `max_connections` | 150 | cluster connection budget (validator assumes 150) |
| `track_io_timing`, `track_wal_io_timing` | on | IO timing for `pg_stat_io` / `pg_stat_statements` |
| `log_min_duration_statement` | 1s | slow-statement logging — added after the 2026-12-30 6.1 s pause-write stall |
| `log_lock_waits` | on | logs lock waits longer than `deadlock_timeout` (1 s) |
| `shared_buffers` | 512MB | was 128 MB; instance holds ~3.6 GB of databases (gitlab 921 MB, synapse 1.2 GB) so buffer misses were frequent. **Takes effect on next restart** (currently `pending_restart`) |
| `checkpoint_timeout` | 15min | fewer checkpoints and full-page-write bursts on the slow RAID5 |
| `wal_compression` | zstd | compress WAL / full-page images to cut bytes through the array |
| `effective_cache_size` | 2GB | host has 3 GB RAM; the previous 4 GB overstated cache |
| `effective_io_concurrency` | 2 | spinning HDD array, not SSD |
| `work_mem` | 16MB | reduce sort/hash spills to disk |
| `maintenance_work_mem` | 128MB | faster vacuum and index builds |
| `max_wal_size` | 2GB | paired with the longer `checkpoint_timeout` |

Background: the MartiniBar `md2` RAID5 includes one SMR drive whose
multi-second tail stalls the array. These settings reduce how often and how
hard the database hits that array; they do not remove the SMR stall itself.

## Why compose, and why `network_mode: bridge`

Previous deployment was an undocumented `docker run` whose only record was
`docker inspect`. Compose puts the launch arguments in version control.

`network_mode: bridge` is load-bearing: the temporal `pg_hba.conf` rule is
`hostssl temporal,temporal_visibility temporal 172.17.0.1/32 scram-sha-256
clientcert=verify-ca`, which matches the `docker0` bridge gateway that LAN
clients' traffic is NATed to. A compose-created project network would get a
different gateway (172.18.x) and break temporal TLS auth. If the network is
ever changed, update that `pg_hba.conf` line to the new gateway.

## Accepted risks (known, not forgotten)

- **No scheduled backups.** Data is protected only by the Synology RAID5.
  Logical dumps are taken ad hoc during upgrades only. The previous major's
  data directory is retained after an upgrade as a rollback anchor.
- Single host, single container, no streaming replica or HA. The NAS is a
  2012 device; the array is SMR spinning metal that stalls under sustained
  load.
- The interrupt window affects every consumer at once (downtime accepted).

## PG 17 → 18 cutover (one-off, downtime accepted)

Run from the NAS (`ssh bmartin@192.168.1.10`). Commands assume
`OLD=/volume1/docker/postgres17-20260524T142527Z`,
`NEW=/volume1/docker/postgres18-20261220T175446Z`.

### 1. Pre-flight

```bash
# Pull the digest-pinned PG18 image
sudo docker pull pgvector/pgvector:pg18@sha256:63e9cea029fb69c2afb405eadc3e39e40d0619028d7745d203c04fd3352d3f2d

# Capture the current superuser password (needed for the new .env, initdb only)
sudo docker inspect postgres --format '{{json .Config.Env}}'

# Stage compose dir and secret env file
sudo mkdir -p /volume1/docker/postgres
sudo cp /path/to/checkout/hosts/martinibar/postgres/docker-compose.yml /volume1/docker/postgres/
sudo tee /volume1/docker/postgres/.env >/dev/null <<'EOF'
POSTGRES_PASSWORD=<existing postgres superuser password>
EOF
sudo chmod 600 /volume1/docker/postgres/.env
```

### 2. Quiesce writers

Suspend the Flux Kustomizations that own PostgreSQL-using workloads, then
scale those workloads down so nothing writes during the dump:

```bash
# On a cluster node
flux suspend kustomization apps storage temporal temporal-schema-setup temporal-schema-upgrade -n flux-system
kubectl scale deployment,statefulset --all --replicas=0 -n default
kubectl scale deployment,statefulset --all --replicas=0 -n temporal
```

### 3. Dump the old instance

```bash
# Inside the container `local all all trust` applies — no password needed.
# This is also the only full backup; keep it until the upgrade is verified.
sudo docker exec postgres pg_dumpall -U postgres | gzip > /volume1/docker/postgres-upgrade-20261220.sql.gz
```

### 4. Swap to PG18

```bash
sudo docker stop postgres
sudo docker rename postgres postgres-pg17    # keep intact for rollback
# docker-compose 1.28.5 will not create a missing bind source; PG18 initdb
# writes into $NEW/18/docker (the compose mount is /var/lib/postgresql).
sudo mkdir -p "$NEW"
cd /volume1/docker/postgres && sudo docker-compose up -d   # initdb into $NEW/18/docker
```

Wait for `healthy`, then carry over the hand-edited configuration and TLS
material from the old PGDATA (`-p` preserves uid 999 = postgres):

```bash
PGDATA_NEW="$NEW/18/docker"
cd /volume1/docker/postgres && sudo docker-compose stop
sudo cp -p "$OLD"/pg_hba.conf "$OLD"/postgresql.auto.conf "$OLD"/temporal-tls.conf \
  "$OLD"/temporal-postgres-ca.crt "$OLD"/temporal-postgres-server.crt \
  "$OLD"/temporal-postgres-server.key "$PGDATA_NEW"/
sudo tee -a "$PGDATA_NEW"/postgresql.conf >/dev/null <<'EOF'

shared_preload_libraries = 'pg_stat_statements'
include_if_exists = 'temporal-tls.conf'
EOF
cd /volume1/docker/postgres && sudo docker-compose start
```

(`pg_hba.conf`, `postgresql.auto.conf` (`track_io_timing`,
`track_wal_io_timing`), `temporal-tls.conf` (`ssl = on` + cert/key paths) and
the three TLS files were the customisations on the old cluster; verify with
`diff` against `*.pre-add-temporal-*` backups from the old dir if in doubt.)

### 5. Restore and verify

```bash
gunzip -c /volume1/docker/postgres-upgrade-20261220.sql.gz \
  | sudo docker exec -i postgres psql -U postgres -d postgres -v ON_ERROR_STOP=0
```

Expect harmless `already exists` noise for `postgres` role/database and
`public` schema. Extensions are created by the restore at the versions shipped
in the new image (`vector` becomes 1.0.0).

Verify before resuming anything:

```bash
sudo docker exec postgres psql -U postgres -tAc "select version();"          # 18.x
sudo docker exec postgres psql -U postgres -tAc "select count(*) from pg_database;"  # 24
sudo docker exec postgres psql -U postgres -tAc "select * from pg_hba_file_rules where address is not null;"  # temporal line present
sudo docker exec postgres psql -U postgres -d openwebui -tAc "select extname, extversion from pg_extension where extname='vector';"  # 1.0.0
sudo docker exec postgres psql -U postgres -d gitlabhq_production -tAc "select extname, extversion from pg_extension where extname='pg_trgm';"
```

### 6. Resume and check consumers

```bash
# On a cluster node
flux resume kustomization apps storage temporal temporal-schema-setup temporal-schema-upgrade -n flux-system
flux reconcile kustomization apps --with-source -n flux-system
flux reconcile kustomization storage --with-source -n flux-system
flux reconcile kustomization temporal --with-source -n flux-system
```

Check: GitLab UI/API, Synapse login, Nextcloud, Keycloak OIDC, Seerr,
SeaweedFS filer/S3 (`kubectl get pvc -A` + bucket access), temporal workers.

### Rollback

```bash
cd /volume1/docker/postgres && sudo docker-compose down   # removes new container, keeps $NEW dir
sudo docker rename postgres-pg17 postgres
sudo docker start postgres
# then resume the suspended Flux Kustomizations as above
```

### Cleanup

After a soak period, remove the `postgres-pg17` container, the
`postgres17-20260524T142527Z` data directory and the upgrade dump when you no
longer need the rollback anchor.

### Optional: lower-downtime variant

If a short window is ever preferred over the simple path: restore the dump
into a candidate PG18 container on a temporary port while the old instance
keeps serving, verify it, then swap ports/containers during a brief
maintenance window. Not required — downtime is acceptable for this cluster.

## Routine operations

```bash
cd /volume1/docker/postgres
sudo docker-compose ps
sudo docker-compose logs --tail=50 postgres
sudo docker exec -it postgres psql -U postgres
sudo docker-compose restart          # safe: SIGTERM = smart shutdown
```

New application databases are provisioned manually on the instance (role +
database per service, password stored in a Kubernetes Secret in
`cluster-state/apps`), e.g.:

```sql
CREATE ROLE <app> LOGIN PASSWORD '<generated>';
CREATE DATABASE <app> OWNER <app>;
```

Drupal 12 requires PostgreSQL >= 18 and installs `pg_trgm` (trusted
extension, so the database owner can `CREATE EXTENSION` it) at install time.

`vector` (pgvector 1.0.0) is **not** trusted. For a database that needs it
(e.g. `hindsight`), the `postgres` superuser must create it in that database:

```sql
CREATE ROLE hindsight LOGIN PASSWORD '<generated>';
CREATE DATABASE hindsight OWNER hindsight;
\c hindsight
CREATE EXTENSION vector;
```
