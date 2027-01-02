#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "PyYAML==6.0.3",
# ]
# ///

from __future__ import annotations

import importlib.util
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import textwrap
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
VALIDATOR = ROOT / "scripts/validate_hestia_ci_alerts.py"


def load_validator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("hestia_validator", VALIDATOR)
    if spec is None or spec.loader is None:
        raise AssertionError("validator module cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["uv", "--no-config", "run", "--locked", "--script", str(VALIDATOR), "--repo-root", str(root)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def fixture(parent: Path, name: str) -> Path:
    root = parent / name
    shutil.copytree(ROOT / "infrastructure", root / "infrastructure")
    (root / "scripts").mkdir(parents=True)
    for relative in (
        "scripts/validate_contracts.sh",
        "scripts/validate_hestia_ci_alerts.py",
        "scripts/test_validate_hestia_ci_alerts.py",
        ".gitlab-ci.yml",
    ):
        source = ROOT / relative
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    return root


def replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    if text.count(old) != 1:
        raise AssertionError(f"{path}: expected exactly one mutation target {old!r}, got {text.count(old)}")
    path.write_text(text.replace(old, new, 1))


def mutation(
    parent: Path,
    name: str,
    relative: str,
    old: str,
    new: str,
    expected: str,
) -> None:
    root = fixture(parent, name)
    path = root / relative
    if name == "alert-wrong-threshold":
        text = path.read_text()
        marker = "        - uid: hestia-noisy-disk-space-low-api"
        before, separator, after = text.partition(marker)
        if not separator or after.count(old) != 1:
            raise AssertionError(f"{path}: expected one post-alert mutation target {old!r}, got {after.count(old)}")
        path.write_text(before + separator + after.replace(old, new, 1))
    else:
        replace_once(path, old, new)
    result = run(root)
    combined = result.stdout + result.stderr
    if result.returncode == 0:
        raise AssertionError(f"{name}: mutation was accepted")
    if expected not in combined:
        raise AssertionError(f"{name}: expected {expected!r}, got:\n{combined}")
    print(f"PASS mutation {name}")


def test_cache_retention_warning(module: ModuleType) -> None:
    document = module.yaml.safe_load((ROOT / 'infrastructure/observability-ui/grafana/_grafana_alert_rules.yaml').read_text())
    checks = module.Checks()
    module.validate_cache_retention_alert(document, checks)
    if checks.errors:
        raise AssertionError(checks.errors)
    rule = next(r for g in document['groups'] for r in g['rules'] if r['uid'] == 'hestia-ci-cache-retention-api')
    for field, value in (('labels', {'severity': 'critical'}), ('noDataState', 'OK')):
        old = rule[field]
        rule[field] = value
        checks = module.Checks()
        module.validate_cache_retention_alert(document, checks)
        if not checks.errors:
            raise AssertionError('cache retention unsafe warning mutation accepted')
        rule[field] = old
    deletes = document['deleteRules']
    removed = deletes.pop()
    checks = module.Checks()
    module.validate_cache_retention_alert(document, checks)
    if not checks.errors:
        raise AssertionError('missing retired maintenance deleteRules entry accepted')
    deletes.append(removed)
    print('PASS cache retention warning contract and mutations')
    query = rule['data'][0]['model']
    original = query['expr']
    for mutated, label in (
        (original.replace('namespace="ci-maintenance-worker"', 'namespace="ci-maintenance"', 1),
         'cache retention worker namespace omission accepted'),
        (original.replace('kube_job_failed', 'kube_job_status_failed'),
         'cache retention latch regression (retained failure count) accepted'),
        (original.replace('unless on(namespace, owner_name)', 'unless on(namespace)'),
         'cache retention per-owner suppression widening accepted'),
    ):
        query['expr'] = mutated
        checks = module.Checks()
        module.validate_cache_retention_alert(document, checks)
        if not checks.errors:
            raise AssertionError(label)
    query['expr'] = original


def main() -> int:
    module = load_validator()
    test_cache_retention_warning(module)
    clean = run(ROOT)
    if clean.returncode:
        raise AssertionError(f"canonical desired state rejected:\n{clean.stdout}{clean.stderr}")
    print("PASS canonical desired state")

    with tempfile.TemporaryDirectory(prefix="hestia-alert-validator-") as temporary:
        parent = Path(temporary)
        alert = "infrastructure/observability-ui/grafana/_grafana_alert_rules.yaml"
        wrapper = "scripts/validate_contracts.sh"
        mutations = (
            ("alert-wrong-mount", alert, 'expr: |-\n                    (\n                      label_replace(\n                        min by(instance) (\n                          (\n                            node_filesystem_avail_bytes{job="kubernetes-service-endpoints",app_kubernetes_io_name="node-exporter",mountpoint="/srv/noisy",fstype="xfs"}', 'expr: |-\n                    (\n                      label_replace(\n                        min by(instance) (\n                          (\n                            node_filesystem_avail_bytes{job="kubernetes-service-endpoints",app_kubernetes_io_name="node-exporter",mountpoint="/srv/noisy-bind",fstype="xfs"}', "alert PromQL"),
            ("alert-wrong-job", alert, 'expr: |-\n                    (\n                      label_replace(\n                        min by(instance) (\n                          (\n                            node_filesystem_avail_bytes{job="kubernetes-service-endpoints"', 'expr: |-\n                    (\n                      label_replace(\n                        min by(instance) (\n                          (\n                            node_filesystem_avail_bytes{job="kubernetes-pods"', "alert PromQL"),
            ("alert-wrong-node", alert, 'max by(internal_ip, node) (kube_node_info{node="hestia"})\n                    )\n                    or', 'max by(internal_ip, node) (kube_node_info{node="nyx"})\n                    )\n                    or', "alert PromQL"),
            ("alert-wrong-threshold", alert, "- 15", "- 10", "alert threshold conditions"),
            ("alert-not-fail-closed", alert, "          noDataState: Alerting\n          execErrState: OK\n          for: 5m\n          annotations:\n            description: The canonical node-exporter", "          noDataState: OK\n          execErrState: OK\n          for: 5m\n          annotations:\n            description: The canonical node-exporter", "alert noDataState"),
            ("alert-wrong-duration", alert, "          noDataState: Alerting\n          execErrState: OK\n          for: 5m\n          annotations:\n            description: The canonical node-exporter", "          noDataState: Alerting\n          execErrState: OK\n          for: 10m\n          annotations:\n            description: The canonical node-exporter", "alert for"),
            ("validator-not-wired", wrapper, 'uv --no-config run --locked --script "${repo_root}/scripts/validate_hestia_ci_alerts.py"', 'uv --no-config run --script "${repo_root}/scripts/validate_hestia_ci_alerts.py"', "validate_contracts alert validator call count"),
            ("alert-test-not-wired", wrapper, 'uv --no-config run --locked --script "${repo_root}/scripts/test_validate_hestia_ci_alerts.py"', 'python3 "${repo_root}/scripts/test_validate_hestia_ci_alerts.py"', "validate_contracts alert test call count"),
        )
        for case in mutations:
            mutation(parent, *case)

    print("Hestia CI alert mutation tests passed")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1)
