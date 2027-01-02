# Hindsight (self-hosted memory server)

Self-hosted [Hindsight](https://hindsight.ai) memory service: the data API, the
Control Plane web UI, and a `hindsight` database on the shared MartiniBar
PostgreSQL. Hermes on Hestia is wired to `Personal Assistant Memory Bank`; the
`Coding Agents Memory Bank` is ready for opencode on Ivy (installed by hand on Ivy).

- Public UI: <https://hindsight.brmartin.co.uk> — protected by Keycloak SSO
  through the shared oauth2-proxy (same forwardAuth pattern as `backups-ui`).
  The native Control Plane access-key auth is retired (no
  `HINDSIGHT_CP_ACCESS_KEY` in the Secret).
- Namespace: `default`. Flux: `HelmRelease/hindsight` (chart
  `oci://images.hindsight.ai/charts/hindsight` `1.4.1`), `HelmRepository/hindsight`,
  `IngressRoute/hindsight`.
- Data API (`hindsight-api:8888`, `/v1/*`) is Bearer-auth only (no SSO) and has
  two routes:
  - internal `IngressRoute/hindsight-api` on the in-cluster Traefik (NodePort
    30443 on the nodes) for agents on cluster nodes;
  - public outer Traefik router `k8s-hindsight-api` on standard 443 for generic
    workstations (e.g. Ivy opencode), portless
    `https://hindsight-api.brmartin.co.uk`. Public DNS returns the WAN address;
    Pi-hole answers the LAN address; both land on outer :443, so workstations
    need no resolver pinning.

## Internal API access (agents on cluster nodes)

- Hostname: `hindsight-api.brmartin.co.uk`. It resolves internally through
  Pi-hole on Hestia (`192.168.1.5 hindsight-api.brmartin.co.uk`, a
  host-level local DNS record, not GitOps-managed); public DNS returns the
  WAN address through the wildcard.
- URL for agents running on a cluster node: `https://hindsight-api.brmartin.co.uk:30443`
  (k3s Traefik NodePort; do not use host port 443 — that is the outer gateway).
  Requires `Authorization: Bearer` with `HINDSIGHT_API_TENANT_API_KEY`.
- Hermes on Hestia uses `~/.hermes/hindsight/config.json`: `mode: local_external`,
  `api_url: https://hindsight-api.brmartin.co.uk:30443`,
  `bank_id: Personal Assistant Memory Bank`; key as `HINDSIGHT_API_KEY` in
  `~/.hermes/.env`; `memory.provider: hindsight` in `~/.hermes/config.yaml`.
- Generic workstations (e.g. Ivy) use the portless public URL
  `https://hindsight-api.brmartin.co.uk` (outer Traefik 443 → cluster API),
  which works whether Pi-hole or a public resolver answers. API is Bearer-only;
  the UI SSO gate does not apply to this host.

## Login and secrets

`default/hindsight-secrets` is created out of band (never in Git):

| Key | Purpose |
|---|---|
| `postgres-password` | password of the `hindsight` role on MartiniBar PG |
| `HINDSIGHT_API_LLM_API_KEY` | dedicated OpenRouter key labelled for Hindsight; embeddings and reranker reuse it (documented fallback) |
| `HINDSIGHT_API_DECISION_MODEL_API_KEY` | same dedicated OpenRouter key; consumed by the decision model (`typesafe` provider pointed at OpenRouter's System One alias — `typesafe` has no LLM-key fallback) |
| `HINDSIGHT_API_TENANT_API_KEY` | tenant Bearer token for the API |
| `HINDSIGHT_CP_DATAPLANE_API_KEY` | same value, used by the Control Plane to call the API |

The UI is gated by the `hindsight-auth` middleware chain on
`IngressRoute/hindsight`: forwardAuth to the shared oauth2-proxy
(`https://hindsight.brmartin.co.uk/oauth2/auth`, Keycloak realm `prod`, client
`oauth2-proxy`, cookie domain `.brmartin.co.uk`), with 401s redirected to
`/oauth2/sign_in`. The chain reaches the outer gateway from the cluster via the
selectorless `hindsight-auth` Service/EndpointSlice (`192.168.1.5:443`) and a
verified-TLS ServersTransport (`serverName: hindsight.brmartin.co.uk`). The
public UI router (`k8s-hindsight`) has no middleware; the gate applies to every
path through the in-cluster Traefik (NodePort included). The public API router
(`k8s-hindsight-api`) deliberately has no SSO chain — it stays on Bearer auth.

The chart injects every key of `existingSecret` into both the API and the
control plane via `envFrom`. Acceptable for this slice; split into narrower
Secrets if the service is kept long term.

## Models (server env, not UI)

Chosen for minimum cluster memory (slim image, no local models) and lowest
viable OpenRouter cost. All are set in `helmrelease.yaml` `api.env`; the
Control Plane UI cannot change them (it is bank-scoped). Change = edit values,
commit, let Flux reconcile.

| Role | Slug | Notes |
|---|---|---|
| LLM | `qwen/qwen4-35b-a3b` with `:floor` | $0.02/$0.15 per M at selection (promo; list $0.06/$0.36); 1M ctx; 65,536 max output; JSON-schema structured outputs; best stand-alone quality/cost on Hindsight's leaderboard (86.8% quality, $18/1k cases). `:floor` price-sorts the model's many OpenRouter endpoints and admits flex endpoints; the other roles deliberately omit it (no meaningful endpoint price competition) |
| Decision model | `typesafe/jev-1.16` via `typesafe` provider | OpenRouter's TypeSafe-compatible System One alias (`https://openrouter.ai/api/v1/systemone`; base URL override `https://openrouter.ai/api`); Jev's 32k window vs 26k default request ceiling; ~$0.021/M input. Reflect and mental-model refresh use it, so Qwen4 only writes; traces label provider `typesafe`. A native `openrouter` provider is requested upstream (#7923) |
| Embeddings | `perplexity/pplx-embed-v1-0.6b` | **$0.004/M**; 32K ctx; 1024-dim; sole provider Perplexity through OpenRouter; Hindsight's documented default for its `openrouter` embedding provider |
| Reranker | `mongodb/rerank-3-lite` | **$0.02/M tokens**; 32K ctx; equal-cost alt `cohere/rerank-5-fast`. With the decision model configured, recall reranking is served by the decision model instead (startup log: "Reranker: replaced by the decision model in recall"); this slug remains for paths that still call the reranker |
| Knowledge-bank embedder | `text` | Reuses the memory embedder; keeps the ~3.7 GiB EmbeddingGemma 2 from ever loading (KB is text-only) |

The embedding model and its dimension are a **pinned commitment**: the vector
schema is created from the first call. Changing the slug or dimension means
re-embedding every memory into a fresh index; the server's startup dimension
probe fails closed until the schema matches. Do not change it casually — if a
local embedder is adopted later, plan a full re-embed.

OpenRouter rankings (week ending 2026-12-25) showed `qwen/qwen3-embedding-8b`
(#2 by requests, $0.01/M) as popular, but it emits 4096-dim vectors — above
pgvector's 2000-dim HNSW limit (needs `vchord` or truncation) and ~4x the
storage — so it was rejected for this slice; `baai/bge-m3` ($0.01/M, 1024-dim)
is the fallback if retrieval quality needs a bump.

## Database

Shared MartiniBar PostgreSQL `192.168.1.10:5433`, database/role `hindsight`,
pool max 20 (`HINDSIGHT_API_DB_POOL_MAX_SIZE`). Budgeted in
`scripts/validate_shared_postgres_budget.py` (live capacity 150, Hindsight 20,
total 91 <= safe 122). `vector` is not a trusted extension, so a superuser must
create it in the new database (see `hosts/martinibar/postgres/README.md`).

## Gateway (outer Traefik)

The public :443 gateway is the file-provider Traefik on Hestia
(`/mnt/docker/traefik/traefik`). Install only the reviewed fragment; do not
edit the aggregate `dynamic_conf.yml` or restart the gateway. The router
reuses the shared `to-k8s-traefik` service from `dynamic_conf.yml`; the file
provider reloads on write.

```sh
source_file='apps/hindsight/files/outer-traefik-hindsight.yaml'
target='/mnt/docker/traefik/traefik/hindsight.yml'
if test -e "$target" || test -L "$target"; then
  test -f "$target" && test ! -L "$target" && cmp -s "$source_file" "$target" || exit 1
else
  install -m 0644 "$source_file" "$target"
fi
cmp "$source_file" "$target"
```

Remove it only after exact-byte ownership verification:

```sh
source_file='apps/hindsight/files/outer-traefik-hindsight.yaml'
target='/mnt/docker/traefik/traefik/hindsight.yml'
test -f "$target" && test ! -L "$target" && cmp -s "$source_file" "$target" || exit 1
rm -- "$target"
```

## Resources

API: requests 250m CPU / 512Mi, limits 2 CPU / 1Gi (slim image, no local
models, no model-cache PVC). Control plane: 100m / 256Mi requests, 500m / 512Mi
limits. Both pinned to `kubernetes.io/arch: arm64` (Heracles/Nyx), not Hestia.

## Validation

```sh
./scripts/validate_kustomize.sh apps/hindsight
./scripts/validate_kustomize.sh
uv --no-config run --locked --script scripts/validate_shared_postgres_budget.py
```

## Decommission / rollback

1. Remove `apps/hindsight` from `apps/kustomization.yaml` (and the directory) via
   reviewed GitOps; Flux prunes the HelmRelease, IngressRoute and release
   objects.
2. Remove the outer Traefik fragment with the exact-byte guard above.
3. On MartiniBar PG (only when the data is no longer needed):
   `DROP DATABASE hindsight;` and `DROP ROLE hindsight;` as the `postgres`
   superuser. Delete the `hindsight-secrets` Secret.

## Accepted risks

- Shared PG has **no scheduled backups** (RAID5 only). This slice holds test
  data; schedule logical backups before any agent relies on this store.
- Recall now depends on OpenRouter (embeddings + reranker remote by design;
  user accepted the internet dependency).
- The data API is now reachable on the public outer gateway (`:443`) with
  Bearer-token auth only; the UI stays behind Keycloak SSO. Accepted so a
  generic workstation (Ivy) works across LAN/WAN resolver fallback without
  host-specific DNS pinning.
