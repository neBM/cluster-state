#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["PyYAML==6.0.3"]
# ///
"""Assert the rendered backup viewer's storage and authority boundaries."""
from __future__ import annotations

import copy
import json
import re
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "ghcr.io/garethgeorge/backrest@sha256:b852979754281026230cc69fb11428e6d57c9a97784ab4a444ffc7934c53a215"


def render_backups_ui() -> list[dict]:
    assert (ROOT / "apps/backups-ui/kustomization.yaml").is_file(), "backups-ui application entrypoint is missing"
    result = subprocess.run(["kubectl", "kustomize", "apps/backups-ui"], cwd=ROOT, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if isinstance(doc, dict)]


def one(docs: list[dict], kind: str, name: str, namespace: str = "default") -> dict:
    matches = [d for d in docs if d.get("kind") == kind and d.get("metadata", {}).get("name") == name and d.get("metadata", {}).get("namespace", "") == namespace]
    assert len(matches) == 1, f"expected exactly one {kind}/{namespace}/{name}, got {len(matches)}"
    return matches[0]


def check_runtime(docs: list[dict]) -> None:
    deployment = one(docs, "Deployment", "backups-ui")
    assert type(deployment["spec"]["replicas"]) is int and deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["strategy"] == {"type": "Recreate"}
    pod = deployment["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert not pod.get("hostNetwork") and not pod.get("hostPID") and not pod.get("hostIPC")
    assert "nodeName" not in pod and "nodeSelector" not in pod
    assert "fsGroup" not in pod.get("securityContext", {})
    terms = pod["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
    assert terms == [{"matchExpressions": [{"key": "kubernetes.io/arch", "operator": "In", "values": ["amd64", "arm64"]}]}]
    assert len(pod["containers"]) == 1
    app = pod["containers"][0]
    assert app["image"] == IMAGE
    sc = app["securityContext"]
    assert sc["capabilities"] == {"drop": ["ALL"]}
    assert sc["allowPrivilegeEscalation"] is False and sc["privileged"] is False and sc["readOnlyRootFilesystem"] is True
    assert type(sc["runAsUser"]) is int and sc["runAsUser"] == 0
    assert sc["seccompProfile"] == {"type": "RuntimeDefault"}
    mounts = {m["mountPath"]: m for m in app["volumeMounts"]}
    assert set(mounts) == {"/repo", "/config", "/restores", "/data", "/cache", "/tmp", "/run/restic"}
    assert mounts["/repo"]["readOnly"] is True
    assert all("mountPropagation" not in m for m in app["volumeMounts"])
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert all("hostPath" not in v for v in volumes.values())
    assert volumes["repository"]["persistentVolumeClaim"] == {"claimName": "backups-ui-repository", "readOnly": True}
    for path, capacity in [("/data", "2Gi"), ("/cache", "2Gi"), ("/tmp", "1Gi")]:
        assert volumes[mounts[path]["name"]].get("emptyDir") == {"sizeLimit": capacity}
    assert volumes["password"]["secret"]["secretName"] == "restic-backup-secrets"
    assert volumes["password"]["secret"]["items"] == [{"key": "RESTIC_PASSWORD", "path": "password"}]
    assert mounts["/run/restic"]["readOnly"] is True
    env = {v["name"]: v.get("value") for v in app["env"]}
    assert env["BACKREST_DATA"] == "/data" and env["BACKREST_CONFIG"] == "/config/config.json"
    assert env["BACKREST_RESTIC_COMMAND"] == "/bin/restic"
    assert "RESTIC_PASSWORD" not in env
    pv = one(docs, "PersistentVolume", "backups-ui-repository", "")
    assert pv["spec"]["persistentVolumeReclaimPolicy"] == "Retain"
    assert pv["spec"]["nfs"] == {"server": "192.168.1.10", "path": "/volume1/csi/backups/restic", "readOnly": True}
    assert pv["spec"]["claimRef"] == {"namespace": "default", "name": "backups-ui-repository"}
    claim = one(docs, "PersistentVolumeClaim", "backups-ui-repository")
    assert claim["spec"]["volumeName"] == "backups-ui-repository" and claim["spec"]["storageClassName"] == ""
    for name in ["backups-ui-repository", "backups-ui-config", "backups-ui-restores"]:
        pvc = one(docs, "PersistentVolumeClaim", name)
        assert pvc["metadata"]["annotations"]["kustomize.toolkit.fluxcd.io/prune"] == "disabled"
        if name != "backups-ui-repository":
            assert pvc["spec"]["storageClassName"] == "windsor-nfs-rwx"
    seed = json.loads(one(docs, "ConfigMap", "backups-ui-seed")["data"]["config.json"])
    assert seed["plans"] == [] and len(seed["repos"]) == 1
    repo = seed["repos"][0]
    assert repo["uri"] == "/repo" and repo["password"] == ""
    assert repo["env"] == ["RESTIC_PASSWORD_FILE=/run/restic/password"] and repo["flags"] == ["--no-lock"]
    assert repo["autoUnlock"] is False and repo["autoInitialize"] is False and repo["hooks"] == []
    for policy in ["prunePolicy", "checkPolicy", "forgetPolicy"]:
        assert repo[policy]["schedule"] == {"disabled": True}
    assert seed["auth"]["disabled"] is False
    assert not any(d.get("kind") in ["CronJob", "Secret", "Role", "RoleBinding"] for d in docs)


def check_serving(docs: list[dict], outer: dict | None = None) -> None:
    fa = one(docs, "Middleware", "backups-ui-role")["spec"]["forwardAuth"]
    assert fa["address"] == "https://backups.brmartin.co.uk/oauth2/auth?allowed_groups=role%3Aoauth2-proxy%3Abackups-viewer"
    assert fa["trustForwardHeader"] is False and fa["authRequestHeaders"] == ["Cookie"]
    assert fa["tls"]["insecureSkipVerify"] is False
    chain = one(docs, "Middleware", "backups-ui")["spec"]["chain"]["middlewares"]
    assert chain == [{"name": "backups-ui-login"}, {"name": "backups-ui-role"}]
    errors = one(docs, "Middleware", "backups-ui-login")["spec"]["errors"]
    assert errors["status"] == ["401"] and "statusRewrites" not in errors
    assert errors["query"] == "/oauth2/sign_in?rd={url}"
    assert errors["service"] == {"name": "backups-ui-auth", "port": 443, "scheme": "https", "serversTransport": "backups-ui-auth", "passHostHeader": True}
    transport = one(docs, "ServersTransport", "backups-ui-auth")["spec"]
    assert transport["serverName"] == "backups.brmartin.co.uk" and transport["insecureSkipVerify"] is False
    auth = one(docs, "Service", "backups-ui-auth")["spec"]
    assert auth["type"] == "ClusterIP" and not auth.get("selector")
    endpoints = one(docs, "EndpointSlice", "backups-ui-auth")
    assert endpoints["endpoints"] == [{"addresses": ["192.168.1.5"], "conditions": {"ready": True}}]
    assert one(docs, "Service", "backups-ui")["spec"]["type"] == "ClusterIP"
    ingress = one(docs, "Ingress", "backups-ui")
    assert ingress["metadata"]["annotations"]["traefik.ingress.kubernetes.io/router.middlewares"] == "default-backups-ui@kubernetescrd"
    assert ingress["metadata"]["annotations"]["traefik.ingress.kubernetes.io/router.entrypoints"] == "websecure"
    assert ingress["spec"]["rules"] == [{"host": "backups.brmartin.co.uk", "http": {"paths": [{"path": "/", "pathType": "Prefix", "backend": {"service": {"name": "backups-ui", "port": {"number": 9898}}}}]}}]
    policy = one(docs, "CiliumNetworkPolicy", "backups-ui")["spec"]
    assert policy["endpointSelector"] == {"matchLabels": {"app": "backups-ui"}}
    assert policy["enableDefaultDeny"]["ingress"] is True and policy["enableDefaultDeny"]["egress"] is True
    assert policy["egress"] == [] and not policy.get("egressDeny")
    assert policy["ingress"] == [
        {"fromEndpoints": [{"matchLabels": {"k8s:io.kubernetes.pod.namespace": "traefik", "k8s:app.kubernetes.io/name": "traefik", "k8s:app.kubernetes.io/instance": "traefik-traefik"}}], "toPorts": [{"ports": [{"port": "9898", "protocol": "TCP"}]}]},
        {"fromEntities": ["host"], "toPorts": [{"ports": [{"port": "9898", "protocol": "TCP"}]}]},
    ]
    if outer is None:
        path = ROOT / "apps/backups-ui/files/outer-traefik-backups.yaml"
        assert path.is_file(), "isolated outer gateway fragment is missing"
        outer = yaml.safe_load(path.read_text())
    http = outer["http"]
    assert set(http["routers"]) == set(http["services"]) == set(http["serversTransports"]) == {"backups-ui"}
    assert http["routers"]["backups-ui"] == {"rule": "Host(`backups.brmartin.co.uk`)", "entryPoints": ["websecure"], "priority": 100, "service": "backups-ui", "tls": {}}
    assert http["services"]["backups-ui"]["loadBalancer"] == {"servers": [{"url": "https://host.docker.internal:30443/"}], "serversTransport": "backups-ui@file", "passHostHeader": True}
    assert http["serversTransports"]["backups-ui"] == {"serverName": "backups.brmartin.co.uk", "insecureSkipVerify": False}


class BackupsUIContract(unittest.TestCase):
    def test_flux_and_ci_integration(self):
        result = subprocess.run(["kubectl", "kustomize", "apps"], cwd=ROOT, text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        docs = [d for d in yaml.safe_load_all(result.stdout) if isinstance(d, dict)]
        one(docs, "Deployment", "backups-ui")
        invocation = 'uv --no-config run --locked --script "${repo_root}/scripts/test_backups_ui_manifest.py"'
        self.assertIn(invocation, (ROOT / "scripts/validate_kustomize.sh").read_text().splitlines())
        ci = yaml.safe_load((ROOT / ".gitlab-ci.yml").read_text())
        job = ci["validate:manifests"]
        self.assertIn("./scripts/test_restic_backup.sh", job["script"])
        self.assertIn("./scripts/validate_kustomize.sh", job["script"])
        rules = {r["if"]: r["changes"] for r in job["rules"]}
        for expression in ['$CI_PIPELINE_SOURCE == "merge_request_event"', '$CI_COMMIT_BRANCH == "main"']:
            self.assertIn("apps/**/*", rules[expression])
            self.assertIn("scripts/test_backups_ui_manifest.py", rules[expression])
            self.assertIn("scripts/test_backups_ui_manifest.py.lock", rules[expression])

    def test_serving_boundary_contract(self):
        check_serving(render_backups_ui())

    def test_serving_rejects_missing_role_attachment(self):
        docs = copy.deepcopy(render_backups_ui())
        one(docs, "Ingress", "backups-ui")["metadata"]["annotations"].pop("traefik.ingress.kubernetes.io/router.middlewares")
        with self.assertRaises((AssertionError, KeyError)):
            check_serving(docs)

    def test_serving_rejects_login_on_role_denial(self):
        docs = copy.deepcopy(render_backups_ui())
        one(docs, "Middleware", "backups-ui-login")["spec"]["errors"]["status"] = ["401", "403"]
        with self.assertRaises(AssertionError):
            check_serving(docs)

    def test_serving_rejects_alternate_storage_egress(self):
        docs = copy.deepcopy(render_backups_ui())
        one(docs, "CiliumNetworkPolicy", "backups-ui")["spec"]["egress"] = [{"toCIDR": ["192.168.1.0/24"]}]
        with self.assertRaises(AssertionError):
            check_serving(docs)

    def test_serving_rejects_unverified_gateway_tls(self):
        docs = render_backups_ui()
        outer = yaml.safe_load((ROOT / "apps/backups-ui/files/outer-traefik-backups.yaml").read_text())
        outer["http"]["serversTransports"]["backups-ui"]["insecureSkipVerify"] = True
        with self.assertRaises(AssertionError):
            check_serving(docs, outer)

    def test_runtime_storage_contract(self):
        check_runtime(render_backups_ui())

    def test_runtime_rejects_writable_repository(self):
        docs = copy.deepcopy(render_backups_ui())
        app = one(docs, "Deployment", "backups-ui")["spec"]["template"]["spec"]["containers"][0]
        next(m for m in app["volumeMounts"] if m["mountPath"] == "/repo")["readOnly"] = False
        with self.assertRaises(AssertionError):
            check_runtime(docs)

    def test_runtime_rejects_network_sqlite(self):
        docs = copy.deepcopy(render_backups_ui())
        pod = one(docs, "Deployment", "backups-ui")["spec"]["template"]["spec"]
        volume = next(v for v in pod["volumes"] if v["name"] == "data")
        volume.pop("emptyDir")
        volume["persistentVolumeClaim"] = {"claimName": "backups-ui-config"}
        with self.assertRaises(AssertionError):
            check_runtime(docs)

    def test_runtime_rejects_hostname_pin(self):
        docs = copy.deepcopy(render_backups_ui())
        one(docs, "Deployment", "backups-ui")["spec"]["template"]["spec"]["nodeName"] = "hestia"
        with self.assertRaises(AssertionError):
            check_runtime(docs)

    def test_runtime_rejects_boolean_replica_alias(self):
        docs = copy.deepcopy(render_backups_ui())
        one(docs, "Deployment", "backups-ui")["spec"]["replicas"] = True
        with self.assertRaises(AssertionError):
            check_runtime(docs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
