# opencode (coding agents) on a generic workstation

`Coding Agents Memory Bank` is created in Hindsight. The opencode wiring is
**not** applied by this repo; it is installed by hand on the shared workstation
(Ivy, opencode v2.6.4) so the operator understands every moving part.

The workstation uses the portless public API URL
`https://hindsight-api.brmartin.co.uk`:

- with Pi-hole: `192.168.1.5:443` → outer Traefik → cluster API;
- with a public resolver fallback: WAN `:443` → outer Traefik → cluster API.

No host resolver pinning is needed. The API is Bearer-only (the UI is the
SSO-gated service); keep the tenant key out of shell history, Git and chat.

## 1. Preflight (on Ivy)

```sh
curl -fsS https://hindsight-api.brmartin.co.uk/health
opencode --version   # v2.x -> installer target is opencode2
```

The installer merges its plugin entry into `~/.config/opencode/opencode.json`
and backs up the previous file as `opencode.json.hindsight-backup`. Take a
named backup first so the pre-install state stays obvious:

```sh
test ! -e ~/.config/opencode/opencode.json.pre-hindsight && \
  cp ~/.config/opencode/opencode.json ~/.config/opencode/opencode.json.pre-hindsight
```

## 2. Tenant key

Fetch it on a machine with kubectl (do not paste it into chat or commit it):

```sh
KUBECONFIG="$HOME/.kube/config" kubectl -n default get secret hindsight-secrets \
  -o jsonpath='{.data.HINDSIGHT_API_TENANT_API_KEY}' | base64 -d; echo
```

## 3. Install the plugin (on Ivy)

```sh
read -rs HINDSIGHT_API_TOKEN && echo
npx --yes @vectorize-io/hindsight-coding-agents install opencode2 \
  --server self-hosted \
  --api-url https://hindsight-api.brmartin.co.uk \
  --api-token "$HINDSIGHT_API_TOKEN"
unset HINDSIGHT_API_TOKEN
```

## 4. Pin the single coding bank and tags

The installer writes server endpoint/token; add the static bank id (no
per-repo `coding-agent::{gitProject}` split) and keep provenance in tags:

```sh
python3 - <<'PY'
import json, os

p = os.path.expanduser("~/.hindsight/coding-agent.json")
with open(p) as f:
    cfg = json.load(f)

cfg.update({
    "serverMode": "self-hosted",
    "apiUrl": "https://hindsight-api.brmartin.co.uk",
    "bankId": "Coding Agents Memory Bank",
    "retainTags": ["project:{gitProject}"],
    "gitIngest": "message",      # commit messages only (plugin default)
    "retainSessions": True,      # session write-back (plugin default)
})

tmp = p + ".tmp"
with open(tmp, "w") as f:
    json.dump(cfg, f, indent=2)
os.chmod(tmp, 0o600)
os.replace(tmp, p)
print("ok", sorted(cfg))
PY
```

Confirm `~/.hindsight/coding-agent.json` is mode `600` (the script sets it) and
`apiToken` is present without printing it:

```sh
python3 -c 'import json,os; d=json.load(open(os.path.expanduser("~/.hindsight/coding-agent.json"))); print({k: (bool(d.get(k)) if k == "apiToken" else d.get(k)) for k in ("serverMode","apiUrl","apiToken","bankId","retainTags","gitIngest","retainSessions")})'
```

## 5. Verify

From a git repo on Ivy:

```sh
cd ~/src/<repo> && opencode
```

- Ask what memory knows about the repo; the session should inject/recall from
  `Coding Agents Memory Bank`.
- After a turn or session idle flush, the bank's documents should grow (check
  the Hindsight UI or `/v1/default/banks/<url-encoded bank>/stats` with the
  Bearer key); documents carry `opencode` and `project:<repo>` provenance.
- Extraction runs on the existing Hindsight OpenRouter key (no new key).

## 6. Off switch

Hard-disable memory without uninstalling (set `false` to re-enable):

```sh
python3 - <<'PY'
import json, os
p = os.path.expanduser("~/.hindsight/coding-agent.json")
d = json.load(open(p))
d["disabled"] = True
with open(p, "w") as f:
    json.dump(d, f, indent=2)
os.chmod(p, 0o600)
PY
```

Remove the wiring entirely:

```sh
npx --yes @vectorize-io/hindsight-coding-agents uninstall opencode2
```
