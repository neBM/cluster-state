# Backup browser

Backrest is a replaceable web viewer for the existing restic repository. Backup
creation and retention remain owned by the existing restic CronJobs; do not add
Backrest plans, hooks, auto-initialize, auto-unlock or maintenance schedules.
The Kubernetes resources and the separately installed outer gateway fragment
have the stable name `backups-ui`.

## Access and storage

- Origin: `https://backups.brmartin.co.uk`.
- The existing Keycloak client `oauth2-proxy` must emit the client role
  `backups-viewer` in its **access token**. The shared proxy derives the exact
  membership `role:oauth2-proxy:backups-viewer`. Assign this role only to intended
  operators; do not set a backup-specific proxy-global `allowed-role`.
- The fixed middleware owns `allowed_groups`; request queries and identity
  headers are not authority. All UI/API/download paths use that middleware.
  Cookie-less requests receive the shared sign-in page; authenticated sessions
  without the role receive 403. Role changes require a new/refreshed session;
  existing sessions are not promised instantaneous revocation.
- `/repo` is a retained, prebound, read-only NFS mount. `--no-lock` is required for
  browsing/recovery but is not the mutation boundary. Capabilities are dropped
  and application egress is denied, preventing another writable NAS connection.
  Node administrators and the ingress controller remain trusted infrastructure.
- `/config/config.json` and `/restores` use dedicated retained dynamic NAS PVCs.
  Requested capacities (1Gi and 20Gi) are binding metadata, **not NAS quotas**.
- `/data` (SQLite, operations/history/index), `/cache` and `/tmp` are bounded
  Pod-local `emptyDir` volumes. **Pod replacement loses viewer history and may
  require snapshot reindexing.** Backups and completed recovered files persist;
  in-flight work is not automatically resumed. Old history/download references
  are not durable records. Container-only restart retains those emptyDirs.
- Repository credentials are resolved by native restic from
  `RESTIC_PASSWORD_FILE=/run/restic/password`, projected from existing Secret
  `default/restic-backup-secrets`, key `RESTIC_PASSWORD`. Never paste a repository
  password into Backrest's plaintext password field or commit it.

## Initial configuration and local-auth retirement

The non-secret ConfigMap template uses the selected release's native schema.
The init container reads the actual repository GUID using packaged restic,
lock-free and cache-free, and atomically publishes configuration only once.
It never overwrites an existing configuration, initializes a repository or
changes repository ownership. Missing required mounts, credentials, seed or a
fresh-claim bootstrap hash fail closed.

For a fresh configuration PVC, the operator provides an out-of-Git Secret
`default/backups-ui-bootstrap` with key `password-bcrypt`: a native bcrypt hash
for the temporary Backrest user `bootstrap`. Handle the temporary credential
through a secret-safe operator path, not command-line arguments, Git or chat.
Create/patch Secrets without client-side `kubectl apply`, which stores secret
bytes in the last-applied annotation. Keep internal Backrest auth enabled until
the actual role, ingress, direct-backend and download boundaries are qualified.
Then use Backrest's supported settings/config API to disable its local login,
read back that state, repeat authorization/bypass tests and delete the temporary
bootstrap Secret/credential. The optional Secret projection permits subsequent
Pod replacement with existing configuration; a new/empty PVC cannot silently
start without a bootstrap hash. Do not hand-edit live configuration while
Backrest owns it. If durable configuration must be recovered, gracefully stop
its sole writer first and preserve the previous file before authorized repair.

## Browse, download and recover

1. Confirm the existing repository maintenance Job is not active. **Avoid prune
   overlap** with lock-free browsing/recovery; do not pause or change scheduled
   backup/retention jobs as routine completion. The existing daily backup and
   Sunday maintenance remain enabled at their configured local-time schedules.
2. Open the repository and use **Index Snapshots** to refresh existing backups.
   Select a snapshot and browse its tree. No backup plan is needed.
3. Download a selected small file using the native UI/download URL, or restore
   a selection to a unique directory **under `/restores`**. Do not select `/repo`
   or overwrite a user recovery directory. Download links and operation history
   are viewer-state references, not a retained-file catalog.
4. After Pod replacement, reindex, then perform a new browse/download/recovery.
   Completed directories on the restores PVC remain available independent of
   the discarded SQLite operation history. Verify important recovered files
   against their snapshot before relying on them.

Do not invoke forget, prune, unlock or data-check commands from this UI. The
read-only filesystem prevents repository changes even if a destructive control
is exposed; this deployment does not claim Backrest is inherently read-only.

## Delivery and gateway projection

Flux deploys the Kubernetes resources from the application root. Render and
check the actual desired objects using:

```sh
uv --no-config run --locked --script scripts/test_backups_ui_manifest.py
./scripts/test_restic_backup.sh
./scripts/validate_kustomize.sh
kubectl apply --server-side --dry-run=server --field-manager=kustomize-controller -k apps/backups-ui
```

The outer Traefik file provider already watches the directory containing
`/mnt/docker/traefik/traefik/backups-ui.yml`. After reviewed backend delivery,
install **only** `files/outer-traefik-backups.yaml` there. Do not modify the
aggregate dynamic configuration, restart the shared gateway, or reuse an
insecure transport. The HTTPS backend uses explicit application SNI and normal
certificate verification; the higher-priority shared OAuth router continues
to own `/oauth2` routes.

From the reviewed checkout on the gateway host, refuse unexpected target bytes:

```sh
source_file='apps/backups-ui/files/outer-traefik-backups.yaml'
target='/mnt/docker/traefik/traefik/backups-ui.yml'
if test -e "$target" || test -L "$target"; then
  test -f "$target" && test ! -L "$target" && cmp -s "$source_file" "$target" || exit 1
else
  install -m 0644 "$source_file" "$target"
fi
cmp "$source_file" "$target"
```

Verify the exact public route and direct Kubernetes HTTPS/HTTP boundaries,
including real API/download requests and role success/denial; YAML validation
and readiness alone are not authorization evidence. Application Pods have no
service-account token or general egress, and only Traefik plus node-local TCP
probe traffic may reach port 9898. Do not add a temporary broad Pod/CIDR allow.

## Replacement and rollback

One replica with `Recreate` and architecture eligibility `{amd64, arm64}` allows
scheduler-managed placement. No hostname, local-path claim, fsGroup, repository
chmod/chown or ownership-changing mount initialization is required. A controlled
relocation test must gracefully retire the old writer, use an app-only temporary
architecture constraint, remove it afterward and prove the reviewed desired
state, reindexing and a new recovery. Never force-delete an unreachable writer
or cordon the cluster merely to pass the test.

To remove or replace the viewer, first remove the task-owned outer fragment
**only after exact-byte ownership verification**, then remove `backups-ui` from
`apps/kustomization.yaml` through reviewed GitOps. Preserve the repository PV
and all configuration/restores PVCs: their Flux prune annotations are disabled,
PV/StorageClass reclaim policy is `Retain`, and app removal is not data deletion.
Do not alter shared OAuth/Keycloak infrastructure or existing CronJobs. Reusing
retained configuration requires the same file-mounted repository credential
contract; other viewers may consume the existing repository independently.

Rollback/remove the gateway file with an exact ownership guard:

```sh
source_file='apps/backups-ui/files/outer-traefik-backups.yaml'
target='/mnt/docker/traefik/traefik/backups-ui.yml'
test -f "$target" && test ! -L "$target" && cmp -s "$source_file" "$target" || exit 1
rm -- "$target"
test ! -e "$target" && test ! -L "$target"
```

Replacement testing is not permission to delete retained volumes or user
recoveries. Clean only provenance-marked task-created sample files, temporary
probe Pods, scheduling constraints, sessions and forwarders; retain private
acceptance evidence outside this public repository.
