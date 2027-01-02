#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["PyYAML==6.0.3"]
# ///

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, cast

import yaml

ROOT = Path(__file__).resolve().parent.parent
JOB_LABEL = "ci.brmartin.co.uk/job"

ALERT_EXPR = '''
(
  label_replace(
    min by(instance) (
      (
        node_filesystem_avail_bytes{job="kubernetes-service-endpoints",app_kubernetes_io_name="node-exporter",mountpoint="/srv/noisy",fstype="xfs"}
        /
        node_filesystem_size_bytes{job="kubernetes-service-endpoints",app_kubernetes_io_name="node-exporter",mountpoint="/srv/noisy",fstype="xfs"}
      ) * 100
    ),
    "internal_ip", "$1", "instance", "(.*):.*"
  )
  * on(internal_ip) group_left(node)
    max by(internal_ip, node) (kube_node_info{node="hestia"})
)
or
(
  label_replace(
    0 * max by(internal_ip, node) (kube_node_info{node="hestia"}),
    "instance", "$1:9100", "internal_ip", "(.*)"
  )
  unless on(node)
  (
    label_replace(
      min by(instance) (
        (
          node_filesystem_avail_bytes{job="kubernetes-service-endpoints",app_kubernetes_io_name="node-exporter",mountpoint="/srv/noisy",fstype="xfs"}
          /
          node_filesystem_size_bytes{job="kubernetes-service-endpoints",app_kubernetes_io_name="node-exporter",mountpoint="/srv/noisy",fstype="xfs"}
        ) * 100
      ),
      "internal_ip", "$1", "instance", "(.*):.*"
    )
    * on(internal_ip) group_left(node)
      max by(internal_ip, node) (kube_node_info{node="hestia"})
  )
)
'''
ALERT_DESCRIPTION = (
    "The canonical node-exporter service-endpoint series reports "
    "{{ $values.A.Value }}% available on {{ $values.A.Labels.node }} "
    "{{ $values.A.Labels.instance }} for /srv/noisy, or the expected series is "
    "missing and represented as 0%. Use ci-maintenance-worker/hestia-ci-cache-retention "
    "for bounded idle cache/workspace retention; never delete k3s/containerd, Docker, "
    "or PVC state."
)
ALERT_SUMMARY = "Hestia /srv/noisy is below 15% available or its canonical metric is missing"


def normalized(value: Any) -> str:
    return " ".join(value.split()) if type(value) is str else ""


def strict_equal(actual: Any, expected: Any) -> bool:
    if type(actual) is not type(expected):
        return False
    if type(expected) is dict:
        return actual.keys() == expected.keys() and all(
            strict_equal(actual[key], expected_value)
            for key, expected_value in expected.items()
        )
    if type(expected) is list:
        return len(actual) == len(expected) and all(
            strict_equal(a, e) for a, e in zip(actual, expected, strict=True)
        )
    return actual == expected


class Checks:
    def __init__(self) -> None:
        self.errors: list[str] = []

    def equal(self, actual: Any, expected: Any, path: str) -> None:
        if not strict_equal(actual, expected):
            self.errors.append(f"{path}: expected {expected!r}, got {actual!r}")

    def true(self, condition: bool, message: str) -> None:
        if not condition:
            self.errors.append(message)


def validate_alert(document: dict[str, Any], checks: Checks) -> None:
    rules = [
        rule
        for group in document.get("groups", []) if type(group) is dict
        for rule in group.get("rules", []) if type(rule) is dict
        if rule.get("uid") == "hestia-noisy-disk-space-low-api"
    ]
    if len(rules) != 1:
        checks.errors.append(f"expected exactly one hestia-noisy-disk-space-low-api alert, got {len(rules)}")
        return
    rule = rules[0]
    checks.equal(rule.get("title"), "Hestia Noisy Disk Space Low", "alert title")
    checks.equal(rule.get("condition"), "C", "alert condition")
    checks.equal(rule.get("noDataState"), "Alerting", "alert noDataState")
    checks.equal(rule.get("execErrState"), "OK", "alert execErrState")
    checks.equal(rule.get("for"), "5m", "alert for")
    checks.equal(rule.get("labels"), {"severity": "critical"}, "alert labels")
    checks.equal(rule.get("isPaused"), False, "alert isPaused")
    checks.equal(rule.get("annotations"), {"description": ALERT_DESCRIPTION, "summary": ALERT_SUMMARY}, "alert annotations")
    data = rule.get("data")
    valid = type(data) is list and len(data) == 2 and all(type(item) is dict for item in data) and [item.get("refId") for item in data] == ["A", "C"]
    checks.true(valid, "alert data must contain exactly A and C")
    if not valid:
        return
    query, threshold = cast(list[dict[str, Any]], data)
    expression = query.get("model", {}).get("expr")
    checks.equal(normalized(expression), normalized(ALERT_EXPR), "alert PromQL")
    if type(expression) is str:
        checks.equal(expression.count('mountpoint="/srv/noisy"'), 4, "alert canonical mount selector count")
        checks.equal(expression.count('fstype="xfs"'), 4, "alert filesystem type selector count")
        checks.equal(expression.count("min by(instance)"), 2, "alert scrape-series deduplication count")
        checks.equal(expression.count("max by(internal_ip, node)"), 3, "alert node-series deduplication count")
        checks.equal(expression.count("unless on(node)"), 1, "alert missing-series fallback count")
        checks.true('mountpoint="/"' not in expression and "kubernetes-pods" not in expression, "alert must not admit root, pod, or bind-mount series")
    conditions = threshold.get("model", {}).get("conditions")
    checks.equal(conditions, [{"evaluator": {"params": [15], "type": "lt"}}], "alert threshold conditions")
    checks.equal(threshold.get("model", {}).get("expression"), "A", "alert threshold expression")
    checks.equal(threshold.get("model", {}).get("type"), "threshold", "alert threshold type")


def validate_cache_retention_alert(document: dict[str, Any], checks: Checks) -> None:
    rules = [r for g in document.get('groups', []) for r in g.get('rules', [])
             if r.get('uid') == 'hestia-ci-cache-retention-api']
    checks.equal(len(rules), 1, 'cache retention warning rule count')
    retired = [r for g in document.get('groups', []) for r in g.get('rules', [])
               if r.get('uid') == 'hestia-ci-maintenance-recovery-api']
    checks.equal(len(retired), 0, 'retired pause/drain recovery rule count')
    deletes = document.get('deleteRules', [])
    checks.true(type(deletes) is list and any(
        type(d) is dict and d.get('orgId') == 1 and d.get('uid') == 'hestia-ci-maintenance-recovery-api'
        for d in deletes), 'retired maintenance recovery deleteRules entry')
    if len(rules) != 1:
        return
    rule = rules[0]
    checks.equal(rule.get('labels'), {'severity': 'warning'}, 'cache retention notify-only severity')
    checks.equal(rule.get('noDataState'), 'Alerting', 'cache retention missing metrics')
    checks.equal(rule.get('execErrState'), 'Alerting', 'cache retention query errors')
    checks.equal(rule.get('isPaused'), False, 'cache retention warning enabled')
    checks.equal(rule.get('for'), '1m', 'cache retention warning delay')
    data = rule.get('data', [])
    checks.equal([d.get('refId') for d in data], ['A', 'C'], 'cache retention warning data')
    if len(data) != 2:
        return
    expression = normalized(data[0].get('model', {}).get('expr'))
    checks.equal(expression.count('namespace="ci-maintenance-worker"'), 9,
                 'cache retention worker namespace coverage')
    for required in ('kube_job_status_start_time',
                     'max by(namespace, job_name, owner_name) (kube_job_owner',
                     'owner_is_controller="true"', 'job="kubernetes-service-endpoints"',
                     'kube_job_failed', 'kube_job_complete',
                     'unless on(namespace, owner_name)', '>= on(namespace, owner_name)',
                     'owner_name="hestia-ci-cache-retention"'):
        checks.true(required in expression, 'cache retention warning missing ' + required)
    checks.true('kube_job_status_failed' not in expression,
                'cache retention warning must decide from the latest attempt, not retained failure counts')
    checks.true('hestia-ci-maintenance' not in expression and 'kube_cronjob_status_last_successful_time' not in expression,
                'cache retention warning must not reference the retired maintenance state machine')
    checks.equal(data[1].get('model', {}).get('conditions'),
                 [{'evaluator': {'params': [0], 'type': 'gt'}}], 'cache retention warning threshold')


def validate_wiring(root: Path, checks: Checks) -> None:
    wrapper = (root / "scripts/validate_contracts.sh").read_text()
    gitlab_ci = (root / ".gitlab-ci.yml").read_text()
    runner_affinity = (root / "infrastructure/shared-services/gitlab-runner/runner-base/fragments/70-pod-labels-affinity.toml").read_text()
    validator_call = 'uv --no-config run --locked --script "${repo_root}/scripts/validate_hestia_ci_alerts.py"'
    test_call = 'uv --no-config run --locked --script "${repo_root}/scripts/test_validate_hestia_ci_alerts.py"'
    checks.equal(wrapper.count(validator_call), 1, "validate_contracts alert validator call count")
    checks.equal(wrapper.count(test_call), 1, "validate_contracts alert test call count")
    ci_lines = [line.strip() for line in gitlab_ci.splitlines()]
    checks.equal(ci_lines.count("- scripts/validate_hestia_ci_alerts.py"), 2, "GitLab CI alert validator change-rule count")
    checks.equal(ci_lines.count("- scripts/validate_hestia_ci_alerts.py.lock"), 2, "GitLab CI alert validator lock change-rule count")
    checks.equal(ci_lines.count("- scripts/test_validate_hestia_ci_alerts.py"), 2, "GitLab CI alert test change-rule count")
    checks.equal(ci_lines.count("- scripts/test_validate_hestia_ci_alerts.py.lock"), 2, "GitLab CI alert test lock change-rule count")
    checks.equal(runner_affinity.count(f'"{JOB_LABEL}" = "true"'), 2, "runner job label/scheduler-lock count")
    checks.true('topology_key = "kubernetes.io/hostname"' in runner_affinity, "runner jobs must retain hostname scheduler exclusion")


def validate(root: Path) -> list[str]:
    checks = Checks()
    try:
        document = yaml.safe_load((root / "infrastructure/observability-ui/grafana/_grafana_alert_rules.yaml").read_text())
    except (OSError, yaml.YAMLError) as exc:
        checks.errors.append(f"read Grafana alert rules: {exc}")
        return checks.errors
    if type(document) is not dict:
        checks.errors.append("Grafana alert rules must be a mapping")
        return checks.errors
    validate_alert(document, checks)
    validate_cache_retention_alert(document, checks)
    try:
        validate_wiring(root, checks)
    except OSError as exc:
        checks.errors.append(f"read validation wiring: {exc}")
    return checks.errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    args = parser.parse_args()
    errors = validate(args.repo_root.resolve())
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print("Hestia CI alert validation passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
