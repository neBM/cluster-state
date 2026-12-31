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
VALIDATOR = ROOT / "scripts/validate_hestia_ci_store_gc_alert.py"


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
        "scripts/validate_hestia_ci_store_gc_alert.py",
        "scripts/test_validate_hestia_ci_store_gc_alert.py",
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


def test_podman_runtime_paths(module: ModuleType) -> None:
    resources = module.render(ROOT, "infrastructure/shared-services")
    cronjobs = [
        resource
        for resource in resources
        if resource.get("kind") == "CronJob"
        and resource.get("metadata", {}).get("name") == "hestia-ci-store-gc"
    ]
    if len(cronjobs) != 1:
        raise AssertionError(f"expected one production GC CronJob, got {len(cronjobs)}")
    pod_spec = module.pod_spec(cronjobs[0])
    containers = pod_spec.get("containers")
    if type(containers) is not list or len(containers) != 1 or type(containers[0]) is not dict:
        raise AssertionError("production GC must contain exactly one container")
    container = containers[0]
    arguments = container.get("args")
    script = arguments[0] if type(arguments) is list and len(arguments) == 1 and type(arguments[0]) is str else ""

    failures = []
    tmpdir_options = [line.strip() for line in script.splitlines() if line.strip().startswith("--tmpdir=")]
    if tmpdir_options != ["--tmpdir=/tmp/libpod", "--tmpdir=/tmp/libpod-vfs"]:
        failures.append(f"overlay/VFS Podman tmpdirs are not isolated: {tmpdir_options!r}")

    root_options = [line.strip() for line in script.splitlines() if line.strip().startswith("--root=")]
    expected_root_options = [f"--root={module.GC_MOUNT_PATH}"] * 2
    if root_options != expected_root_options:
        failures.append(f"Podman graph root expected {expected_root_options!r}, got {root_options!r}")

    runroot_options = [line.strip() for line in script.splitlines() if line.strip().startswith("--runroot=")]
    expected_runroot_options = [f"--runroot={module.GC_RUNROOT_PATH}", f"--runroot={module.GC_RUNROOT_PATH}/vfs"]
    if runroot_options != expected_runroot_options:
        failures.append(f"Podman runroot expected {expected_runroot_options!r}, got {runroot_options!r}")

    environment = container.get("env")
    tmpdir_environment = (
        [entry for entry in environment if type(entry) is dict and entry.get("name") == "TMPDIR"]
        if type(environment) is list
        else []
    )
    expected_tmpdir_environment = [{"name": "TMPDIR", "value": "/tmp"}]
    if not module.strict_equal(tmpdir_environment, expected_tmpdir_environment):
        failures.append(f"TMPDIR environment expected {expected_tmpdir_environment!r}, got {tmpdir_environment!r}")

    volume_mounts = container.get("volumeMounts")
    graph_root_mounts = (
        [mount for mount in volume_mounts if type(mount) is dict and mount.get("name") == "podman-storage"]
        if type(volume_mounts) is list
        else []
    )
    expected_graph_root_mounts = [{"mountPath": module.GC_MOUNT_PATH, "name": "podman-storage"}]
    if not module.strict_equal(graph_root_mounts, expected_graph_root_mounts):
        failures.append(f"graph-root mounts expected {expected_graph_root_mounts!r}, got {graph_root_mounts!r}")

    db_runtime_mounts = (
        [
            mount
            for mount in volume_mounts
            if type(mount) is dict and mount.get("name") in {"podman-runroot", "libpod-tmp"}
        ]
        if type(volume_mounts) is list
        else []
    )
    expected_db_runtime_mounts = [
        {"mountPath": module.GC_RUNROOT_PATH, "name": "podman-runroot"},
        {"mountPath": module.GC_LIBPOD_TMP_PATH, "name": "libpod-tmp"},
    ]
    if not module.strict_equal(db_runtime_mounts, expected_db_runtime_mounts):
        failures.append(f"Podman DB runtime mounts expected {expected_db_runtime_mounts!r}, got {db_runtime_mounts!r}")

    runtime_mounts = (
        [
            mount
            for mount in volume_mounts
            if type(mount) is dict and mount.get("name") in {"run-lock", "dev-shm"}
        ]
        if type(volume_mounts) is list
        else []
    )
    expected_runtime_mounts = [
        {"mountPath": "/run/lock", "name": "run-lock"},
        {"mountPath": "/dev/shm", "name": "dev-shm"},
    ]
    if not module.strict_equal(runtime_mounts, expected_runtime_mounts):
        failures.append(f"runtime mounts expected {expected_runtime_mounts!r}, got {runtime_mounts!r}")

    volumes = pod_spec.get("volumes")
    db_runtime_volumes = (
        [
            volume
            for volume in volumes
            if type(volume) is dict and volume.get("name") in {"podman-runroot", "libpod-tmp"}
        ]
        if type(volumes) is list
        else []
    )
    expected_db_runtime_volumes = [
        {"emptyDir": {}, "name": "podman-runroot"},
        {"emptyDir": {}, "name": "libpod-tmp"},
    ]
    if not module.strict_equal(db_runtime_volumes, expected_db_runtime_volumes):
        failures.append(f"Podman DB runtime volumes expected {expected_db_runtime_volumes!r}, got {db_runtime_volumes!r}")

    runtime_volumes = (
        [
            volume
            for volume in volumes
            if type(volume) is dict and volume.get("name") in {"run-lock", "dev-shm"}
        ]
        if type(volumes) is list
        else []
    )
    expected_runtime_volumes = [
        {"emptyDir": {"medium": "Memory"}, "name": "run-lock"},
        {"emptyDir": {"medium": "Memory", "sizeLimit": "64Mi"}, "name": "dev-shm"},
    ]
    if not module.strict_equal(runtime_volumes, expected_runtime_volumes):
        failures.append(f"runtime volumes expected {expected_runtime_volumes!r}, got {runtime_volumes!r}")

    if failures:
        raise AssertionError("production Podman runtime-path contract is incomplete:\n- " + "\n- ".join(failures))
    print("PASS production Podman runtime-path contract")


def pod(uid: str, name: str, phase: str, node: str, labels: dict[str, str]) -> dict[str, object]:
    return {
        "metadata": {"uid": uid, "name": name, "namespace": "ci", "labels": labels},
        "spec": {"nodeName": node},
        "status": {"phase": phase},
    }


def test_runtime_gate(module: ModuleType) -> None:
    self_labels = {module.JOB_LABEL: "true", module.MAINTENANCE_LABEL: "true"}
    self_pod = pod("maintenance-uid", "hestia-ci-store-gc-test", "Running", "hestia", self_labels)
    stale_id = "a" * 64
    stale_external = [{"Id": stale_id, "Created": int(time.time()) - 8 * 24 * 60 * 60}]
    recent_external = [{"Id": "b" * 64, "Created": int(time.time())}]

    with tempfile.TemporaryDirectory(prefix="hestia-gc-runtime-") as temporary:
        root = Path(temporary)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        calls = root / "podman.calls"
        token = root / "token"
        ca = root / "ca.crt"
        token.write_text("fixture-token")
        ca.write_text("fixture-ca")
        (bin_dir / "curl").write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "output=\n"
            "while [ \"$#\" -gt 0 ]; do\n"
            "  if [ \"$1\" = --output ]; then output=$2; shift 2; else shift; fi\n"
            "done\n"
            "cp \"$PODS_FIXTURE\" \"$output\"\n"
            "if [ -n \"${PODS_NEXT_FIXTURE:-}\" ]; then cp \"$PODS_NEXT_FIXTURE\" \"$PODS_FIXTURE\"; fi\n"
        )
        (bin_dir / "sleep").write_text("#!/usr/bin/env bash\nexit 0\n")
        (bin_dir / "podman").write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "if [[ \" $* \" == *\" ps -a --external \"* ]]; then\n"
            "  printf 'READ %s\\n' \"$*\" >>\"$PODMAN_CALLS\"\n"
            "  if [[ \" $* \" == *\" --storage-driver=vfs \"* ]]; then\n"
            "    cat \"$VFS_EXTERNAL_FIXTURE\"\n"
            "  else\n"
            "    cat \"$EXTERNAL_FIXTURE\"\n"
            "  fi\n"
            "else\n"
            "  printf 'MUTATE %s\\n' \"$*\" >>\"$PODMAN_CALLS\"\n"
            "fi\n"
        )
        for executable in bin_dir.iterdir():
            executable.chmod(0o755)

        # Reuse FakeAPI and the real shared API gate; only input I/O is fake.
        driver = root / 'gc-fixture.py'
        driver.write_text(textwrap.dedent('''
            import importlib.util, io, json, os, sys
            from pathlib import Path
            from unittest.mock import patch
            sys.path.insert(0, str(Path(FIXTURES).parent))
            spec = importlib.util.spec_from_file_location('fixtures', FIXTURES)
            f = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(f)
            t = f.AdmissionTests()
            t.setUp()
            scheduled = os.environ.get('SCHEDULED_GC')
            if scheduled:
                t.scheduled_gc()
            else:
                t.add_gc()
            gc = t.api.snapshot[-1]
            gc['metadata'].update(uid='maintenance-uid', name='hestia-ci-store-gc-test')
            me = f.a.pod_identity(gc)
            if scheduled:
                t.clock = t.slot + 1
                if scheduled != 'missing':
                    t.gl.pages['running'] = {'1': ([{'id': 8, 'status': 'running'}], {'X-Next-Page': ''})}
                    def drain(_):
                        assert t.gl.puts == [{'paused': True}]
                        t.gl.pages.clear()
                        t.clock += 2
                    f.a.coordinate(t.store, t.gl, t.me, now=lambda: t.clock, sleep=drain)
            def response(request, **kwargs):
                path = Path(os.environ['PODS_FIXTURE'])
                payload = json.loads(path.read_bytes())
                namespace = request.full_url.split('/')[6]
                for pod in payload['items']:
                    pod['metadata']['namespace'] = ('ci-maintenance-worker' if pod['metadata']['uid'] == 'maintenance-uid' else 'ci')
                payload['items'] = [p for p in payload['items'] if p['metadata']['namespace'] == namespace]
                if namespace == 'ci-maintenance-worker' and os.environ.get('PODS_NEXT_FIXTURE'):
                    path.write_bytes(Path(os.environ['PODS_NEXT_FIXTURE']).read_bytes())
                return io.StringIO(json.dumps(payload))
            original = f.r.wait_for_gate
            with patch.object(f.r.ssl, 'create_default_context'), patch.object(Path, 'read_text', return_value='fixture-token'), patch.object(f.r.urllib.request, 'urlopen', response), patch.object(f.r, 'wait_for_gate', lambda fetch, uid: original(fetch, uid, sleep=lambda _: None)):
                f.a.gc_claim(t.store, me, f.r.api_gate, now=lambda: t.clock)
            assert t.state()['gc_holder']['identity'] == me
            if scheduled:
                assert t.state()['operation']['claimed'] is True
                assert t.state()['operation']['worker'] == me
            with Path(os.environ['PODMAN_CALLS']).open('a') as stream:
                print('CLAIM', file=stream)
            print('Kubernetes API gate passed')
        ''').replace('FIXTURES', repr(str(ROOT / 'scripts/test_hestia_ci_admission.py'))))
        resources = module.render(ROOT, "infrastructure/shared-services")
        cronjob, = [r for r in resources if r.get('kind') == 'CronJob'
                    and r.get('metadata', {}).get('name') == 'hestia-ci-store-gc']
        production_script, = module.pod_spec(cronjob)['containers'][0]['args']
        script = production_script.replace("/tmp/", str(root) + "/").replace('python3 -B /policy/maintenance-admission.py gc-claim', f'{sys.executable} -B {driver}')
        base_env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "KUBERNETES_SERVICE_HOST": "127.0.0.1",
            "KUBERNETES_SERVICE_PORT_HTTPS": "443",
            "NODE_NAME": "hestia",
            "POD_UID": "maintenance-uid",
            "POD_NAME": "hestia-ci-store-gc-test",
            "POD_NAMESPACE": "ci-maintenance-worker",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PODMAN_CALLS": str(calls),
        }
        cases = (
            ('scheduled-backlog-admitted', {'metadata': {'continue': ''}, 'items': [self_pod]},
             stale_external, True, 'Kubernetes API gate passed', 3),
            ('scheduled-missing', {'metadata': {'continue': ''}, 'items': [self_pod]},
             [], False, 'GC admission missing', 0),
            ('scheduled-pending-ci', {'metadata': {'continue': ''}, 'items': [self_pod,
             pod('accepted', 'accepted-ci', 'Pending', '', {module.JOB_LABEL: 'true'})]},
             [], False, 'active CI Pod', 0),
            (
                "self-pending-then-running",
                {"metadata": {"continue": ""}, "items": [pod("maintenance-uid", "hestia-ci-store-gc-test", "Pending", "hestia", self_labels)]},
                [], True, "Kubernetes API gate passed", 2,
            ),
            (
                "self-pending-timeout",
                {"metadata": {"continue": ""}, "items": [pod("maintenance-uid", "hestia-ci-store-gc-test", "Pending", "hestia", self_labels)]},
                [], False, "maintenance Pod did not become Running", 0,
            ),
            (
                "self-pending-active-job",
                {"metadata": {"continue": ""}, "items": [pod("maintenance-uid", "hestia-ci-store-gc-test", "Pending", "hestia", self_labels), pod("job-1", "runner-a", "Running", "hestia", {module.JOB_LABEL: "true"})]},
                [], False, "active GitLab job pod(s) block cleanup", 0,
            ),
            (
                "self-terminating",
                {"metadata": {"continue": ""}, "items": [self_pod | {"metadata": {"uid": "maintenance-uid", "name": "hestia-ci-store-gc-test", "labels": self_labels, "deletionTimestamp": "2026-01-01T00:00:00Z"}}]},
                [], False, "maintenance Pod identity is inconsistent", 0,
            ),
            (
                "active-running",
                {"metadata": {"continue": ""}, "items": [self_pod, pod("job-1", "runner-a-project-1-concurrent-0-x", "Running", "hestia", {module.JOB_LABEL: "true"})]},
                [],
                False,
                "active GitLab job pod(s) block cleanup",
                0,
            ),
            (
                "active-pending-unscheduled",
                {"metadata": {"continue": ""}, "items": [self_pod, pod("job-2", "runner-b-project-2-concurrent-0-x", "Pending", "", {module.JOB_LABEL: "true"})]},
                [],
                False,
                "active GitLab job pod(s) block cleanup",
                0,
            ),
            (
                "incomplete-list",
                {"metadata": {"continue": "next"}, "items": [self_pod]},
                [],
                False,
                "pod list is incomplete",
                0,
            ),
            (
                "self-absent",
                {"metadata": {"continue": ""}, "items": []},
                [],
                False,
                "maintenance Pod is absent",
                0,
            ),
            (
                "self-wrong-node",
                {"metadata": {"continue": ""}, "items": [pod("maintenance-uid", "hestia-ci-store-gc-test", "Running", "nyx", self_labels)]},
                [],
                False,
                "maintenance Pod identity is inconsistent",
                0,
            ),
            (
                "no-active-job",
                {"metadata": {"continue": ""}, "items": [self_pod, pod("old", "runner-old-project-1-concurrent-0-x", "Succeeded", "hestia", {module.JOB_LABEL: "true"})]},
                [],
                True,
                "Kubernetes API gate passed",
                2,
            ),
            (
                "stale-external",
                {"metadata": {"continue": ""}, "items": [self_pod]},
                stale_external,
                True,
                "Kubernetes API gate passed",
                3,
            ),
            (
                "recent-external-rejected",
                {"metadata": {"continue": ""}, "items": [self_pod]},
                recent_external,
                False,
                "recent external container",
                1,
            ),
        )
        invalid_cases = (
            ('recent', recent_external, 'recent external container'),
            ('shape', {}, 'invalid shape'),
            ('item', [None], 'invalid item'),
            ('id', [{'Id': '--all', 'Created': 1}], 'identity is invalid'),
            ('created', [{'Id': stale_id, 'Created': True}], 'identity is invalid'),
        )
        cases += tuple(
            (f'{driver}-external-{name}', {'metadata': {'continue': ''}, 'items': [self_pod]},
             external, False, expected, 1 if driver == 'overlay' else 3)
            for driver in ('overlay', 'vfs') for name, external, expected in invalid_cases
        )
        for name, pods, external, should_succeed, expected, expected_mutations in cases:
            pods_fixture = root / f"{name}-pods.json"
            external_fixture = root / f"{name}-external.json"
            pods_fixture.write_text(json.dumps(pods))
            external_fixture.write_text(json.dumps([] if name.startswith('vfs-') else external))
            vfs_external_fixture = root / f"{name}-vfs-external.json"
            vfs_external_fixture.write_text(json.dumps(external))
            calls.unlink(missing_ok=True)
            env = base_env | {"PODS_FIXTURE": str(pods_fixture), "EXTERNAL_FIXTURE": str(external_fixture),
                              "VFS_EXTERNAL_FIXTURE": str(vfs_external_fixture)}
            if name.startswith('scheduled-'):
                env['SCHEDULED_GC'] = 'missing' if name == 'scheduled-missing' else 'admitted'
            if name == "self-pending-then-running":
                next_fixture = root / "running-pods.json"
                next_fixture.write_text(json.dumps({"metadata": {"continue": ""}, "items": [self_pod]}))
                env["PODS_NEXT_FIXTURE"] = str(next_fixture)
            result = subprocess.run(
                ["/bin/bash", "-ceu", "--", script],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            combined = result.stdout + result.stderr
            call_lines = calls.read_text().splitlines() if calls.is_file() else []
            mutations = [line for line in call_lines if line.startswith("MUTATE ")]
            if should_succeed:
                expected_mutations *= 2
                expected_calls = ['CLAIM']
                for storage_driver in ('overlay', 'vfs'):
                    options = [f'--tmpdir={root}/libpod' + ('-vfs' if storage_driver == 'vfs' else ''),
                               f'--root={module.GC_MOUNT_PATH}',
                               f'--runroot={module.GC_RUNROOT_PATH}' + ('/vfs' if storage_driver == 'vfs' else ''),
                               f'--storage-driver={storage_driver}']
                    if storage_driver == 'vfs':
                        options.append('--transient-store')
                    prefix = ' '.join(options)
                    expected_calls.extend([
                        f'MUTATE {prefix} container prune --force --filter until=168h',
                        f'READ {prefix} ps -a --external --filter until=168h --format json',
                    ])
                    if external:
                        expected_calls.append(f'MUTATE {prefix} rm --force {stale_id}')
                    expected_calls.append(f'MUTATE {prefix} image prune --all --force --filter until=168h')
                    if f'CI store GC driver={storage_driver}' not in combined:
                        raise AssertionError(f'{name}: missing {storage_driver} log marker')
                if [shlex.split(line) for line in call_lines] != [shlex.split(line) for line in expected_calls]:
                    raise AssertionError(f'{name}: driver commands/admission order differ: {call_lines}')
            elif mutations:
                if not call_lines or call_lines[0] != 'CLAIM':
                    raise AssertionError(f'{name}: mutation preceded shared admission: {call_lines}')
                if any(' rm --force ' in line or 'image prune' in line for line in mutations
                       if f'--storage-driver={"vfs" if name.startswith("vfs-") else "overlay"}' in line):
                    raise AssertionError(f'{name}: unsafe cleanup after refused external discovery: {call_lines}')
            if should_succeed != (result.returncode == 0):
                raise AssertionError(f"{name}: unexpected exit {result.returncode}:\n{combined}")
            if len(mutations) != expected_mutations:
                raise AssertionError(f"{name}: expected {expected_mutations} mutations, got {call_lines}")
            expected = {'active GitLab job pod(s) block cleanup': 'active CI Pod',
                        'maintenance Pod identity is inconsistent': 'inconsistent maintenance Pod identity',
                        'pod list is incomplete': 'incomplete namespace Pod list',
                        'maintenance Pod is absent': 'wrong worker Pod identity'}.get(expected, expected)
            if expected not in combined:
                raise AssertionError(f"{name}: expected {expected!r}, got:\n{combined}")
            if name == "stale-external":
                if not any(f"rm --force {stale_id}" in line for line in mutations):
                    raise AssertionError(f"{name}: supported stale-container removal missing: {mutations}")
                if not any("image prune --all --force --filter until=168h" in line for line in mutations):
                    raise AssertionError(f"{name}: age-bounded image prune missing: {mutations}")
            print(f"PASS runtime gate {name}")


def test_maintenance_warning(module: ModuleType) -> None:
    document = module.yaml.safe_load((ROOT / 'infrastructure/observability-ui/grafana/_grafana_alert_rules.yaml').read_text())
    checks = module.Checks()
    module.validate_maintenance_alert(document, checks)
    if checks.errors:
        raise AssertionError(checks.errors)
    rule = next(r for g in document['groups'] for r in g['rules'] if r['uid'] == 'hestia-ci-maintenance-recovery-api')
    for field, value in (('labels', {'severity': 'critical'}), ('noDataState', 'OK')):
        old = rule[field]
        rule[field] = value
        checks = module.Checks()
        module.validate_maintenance_alert(document, checks)
        if not checks.errors:
            raise AssertionError('maintenance unsafe warning mutation accepted')
        rule[field] = old
    print('PASS maintenance warning contract and mutations')
    query = rule['data'][0]['model']
    original = query['expr']
    for mutated, label in (
        (original.replace('ci|ci-maintenance|ci-maintenance-worker', 'ci|ci-maintenance'),
         'maintenance worker namespace omission accepted'),
        (original.replace('kube_job_failed', 'kube_job_status_failed'),
         'maintenance latch regression (retained failure count) accepted'),
        (original.replace('unless on(namespace, owner_name)', 'unless on(namespace)'),
         'maintenance per-owner suppression widening accepted'),
    ):
        query['expr'] = mutated
        checks = module.Checks()
        module.validate_maintenance_alert(document, checks)
        if not checks.errors:
            raise AssertionError(label)
    query['expr'] = original


def main() -> int:
    module = load_validator()
    test_maintenance_warning(module)
    test_podman_runtime_paths(module)
    clean = run(ROOT)
    if clean.returncode:
        raise AssertionError(f"canonical desired state rejected:\n{clean.stdout}{clean.stderr}")
    print("PASS canonical desired state")

    with tempfile.TemporaryDirectory(prefix="hestia-validator-") as temporary:
        parent = Path(temporary)
        gc = "infrastructure/shared-services/gitlab-runner/ci/cronjob-ci-hestia-ci-store-gc.yaml"
        control = 'infrastructure/shared-services/gitlab-runner/ci/cronjob-ci-hestia-ci-store-gc-admission.yaml'
        role = "infrastructure/shared-services/gitlab-runner/ci/role-ci-hestia-ci-store-gc.yaml"
        alert = "infrastructure/observability-ui/grafana/_grafana_alert_rules.yaml"
        wrapper = "scripts/validate_contracts.sh"
        mutations = (
            ('gc-control-late-schedule', control, 'schedule: 16 4 * * *', 'schedule: 17 4 * * *', 'GC control pins and schedule'),
            ('gc-control-wrong-sa', control, 'serviceAccountName: hestia-ci-maintenance-admission', 'serviceAccountName: hestia-ci-store-gc', 'GC control pins and schedule'),
            ('gc-control-expanded-deadline', control, 'activeDeadlineSeconds: 1380', 'activeDeadlineSeconds: 1800', 'GC control pins and schedule'),
            ('gc-control-escalation', control, 'allowPrivilegeEscalation: false', 'allowPrivilegeEscalation: true', 'GC control pins and schedule'),
            ("gc-aliased-graph-root-mount", gc, f"            - mountPath: {module.GC_MOUNT_PATH}\n              name: podman-storage\n", "            - mountPath: /var/lib/containers/storage\n              name: podman-storage\n", "GC volumeMounts"),
            ("gc-aliased-graph-root-option", gc, f"                  --root={module.GC_MOUNT_PATH}\n                  --runroot={module.GC_RUNROOT_PATH}\n", f"                  --root=/var/lib/containers/storage\n                  --runroot={module.GC_RUNROOT_PATH}\n", "GC script"),
            ("gc-wrong-runroot-option", gc, f"                  --runroot={module.GC_RUNROOT_PATH}\n", "                  --runroot=/run/containers/storage\n", "GC script"),
            ("gc-wrong-target", gc, f"              path: {module.GC_HOST_PATH}\n              type: Directory\n            name: podman-storage\n", "              path: /var/lib/ci-containers-nocow\n              type: Directory\n            name: podman-storage\n", "GC volumes"),
            ("gc-cache-scope", gc, f"              path: {module.GC_HOST_PATH}\n              type: Directory\n            name: podman-storage\n", "              path: /var/lib/ci-cache-nocow\n              type: Directory\n            name: podman-storage\n", "GC volumes"),
            ("gc-hostpath-widening", gc, f"              path: {module.GC_HOST_PATH}\n              type: Directory\n            name: podman-storage\n", f"              path: {module.GC_HOST_PATH}\n              type: Directory\n            name: podman-storage\n          - hostPath:\n              path: /var/lib/ci-cache-nocow\n              type: Directory\n            name: extra-host-storage\n", "GC volumes"),
            ("gc-missing-podman-tmpdir", gc, "                  --tmpdir=/tmp/libpod\n", "", "GC script"),
            ("gc-wrong-podman-tmpdir", gc, "                  --tmpdir=/tmp/libpod\n", "                  --tmpdir=/run/libpod\n", "GC script"),
            ("gc-duplicate-podman-tmpdir", gc, "                  --tmpdir=/tmp/libpod\n", "                  --tmpdir=/tmp/libpod\n                  --tmpdir=/tmp/libpod\n", "GC script"),
            ('gc-overlay-only', gc, 'for storage_driver in overlay vfs; do', 'for storage_driver in overlay; do', 'GC script'),
            ('gc-vfs-wrong-driver', gc, '--storage-driver=vfs', '--storage-driver=overlay', 'GC script'),
            ('gc-vfs-persistent-metadata', gc, '                    --transient-store\n', '', 'GC script'),
            ('gc-vfs-shared-runroot', gc, '--runroot=/run/ci-containers-prune/vfs', '--runroot=/run/ci-containers-prune', 'GC script'),
            ('gc-vfs-shared-tmpdir', gc, '--tmpdir=/tmp/libpod-vfs', '--tmpdir=/tmp/libpod', 'GC script'),
            ('gc-container-no-age', gc, 'container prune --force --filter until=168h', 'container prune --force', 'GC script'),
            ('gc-image-no-age', gc, 'image prune --all --force --filter until=168h', 'image prune --all --force', 'GC script'),
            ("gc-missing-tmpdir-environment", gc, "            - name: TMPDIR\n              value: /tmp\n", "", "GC container environment"),
            ("gc-wrong-tmpdir-environment", gc, "            - name: TMPDIR\n              value: /tmp\n", "            - name: TMPDIR\n              value: /var/tmp\n", "GC container environment"),
            ("gc-duplicate-tmpdir-environment", gc, "            - name: TMPDIR\n              value: /tmp\n", "            - name: TMPDIR\n              value: /tmp\n            - name: TMPDIR\n              value: /tmp\n", "GC container environment"),
            ("gc-missing-podman-runroot-mount", gc, f"            - mountPath: {module.GC_RUNROOT_PATH}\n              name: podman-runroot\n", "", "GC volumeMounts"),
            ("gc-wrong-podman-runroot-mount", gc, f"            - mountPath: {module.GC_RUNROOT_PATH}\n              name: podman-runroot\n", "            - mountPath: /run/ci-containers-prune-wrong\n              name: podman-runroot\n", "GC volumeMounts"),
            ("gc-duplicate-podman-runroot-mount", gc, f"            - mountPath: {module.GC_RUNROOT_PATH}\n              name: podman-runroot\n", f"            - mountPath: {module.GC_RUNROOT_PATH}\n              name: podman-runroot\n            - mountPath: {module.GC_RUNROOT_PATH}\n              name: podman-runroot\n", "GC volumeMounts"),
            ("gc-missing-libpod-tmp-mount", gc, f"            - mountPath: {module.GC_LIBPOD_TMP_PATH}\n              name: libpod-tmp\n", "", "GC volumeMounts"),
            ("gc-wrong-libpod-tmp-mount", gc, f"            - mountPath: {module.GC_LIBPOD_TMP_PATH}\n              name: libpod-tmp\n", "            - mountPath: /run/libpod-wrong\n              name: libpod-tmp\n", "GC volumeMounts"),
            ("gc-duplicate-libpod-tmp-mount", gc, f"            - mountPath: {module.GC_LIBPOD_TMP_PATH}\n              name: libpod-tmp\n", f"            - mountPath: {module.GC_LIBPOD_TMP_PATH}\n              name: libpod-tmp\n            - mountPath: {module.GC_LIBPOD_TMP_PATH}\n              name: libpod-tmp\n", "GC volumeMounts"),
            ("gc-missing-podman-runroot-volume", gc, "          - emptyDir: {}\n            name: podman-runroot\n", "", "GC volumes"),
            ("gc-wrong-podman-runroot-volume", gc, "          - emptyDir: {}\n            name: podman-runroot\n", "          - emptyDir: {medium: Memory}\n            name: podman-runroot\n", "GC volumes"),
            ("gc-duplicate-podman-runroot-volume", gc, "          - emptyDir: {}\n            name: podman-runroot\n", "          - emptyDir: {}\n            name: podman-runroot\n          - emptyDir: {}\n            name: podman-runroot\n", "GC volumes"),
            ("gc-missing-libpod-tmp-volume", gc, "          - emptyDir: {}\n            name: libpod-tmp\n", "", "GC volumes"),
            ("gc-wrong-libpod-tmp-volume", gc, "          - emptyDir: {}\n            name: libpod-tmp\n", "          - emptyDir: {medium: Memory}\n            name: libpod-tmp\n", "GC volumes"),
            ("gc-duplicate-libpod-tmp-volume", gc, "          - emptyDir: {}\n            name: libpod-tmp\n", "          - emptyDir: {}\n            name: libpod-tmp\n          - emptyDir: {}\n            name: libpod-tmp\n", "GC volumes"),
            ("gc-missing-run-lock-mount", gc, "            - mountPath: /run/lock\n              name: run-lock\n", "", "GC volumeMounts"),
            ("gc-broad-run-lock-mount", gc, "            - mountPath: /run/lock\n              name: run-lock\n", "            - mountPath: /run\n              name: run-lock\n", "GC volumeMounts"),
            ("gc-duplicate-run-lock-mount", gc, "            - mountPath: /run/lock\n              name: run-lock\n", "            - mountPath: /run/lock\n              name: run-lock\n            - mountPath: /run/lock\n              name: run-lock\n", "GC volumeMounts"),
            ("gc-missing-run-lock-volume", gc, "          - emptyDir: {medium: Memory}\n            name: run-lock\n", "", "GC volumes"),
            ("gc-wrong-run-lock-volume", gc, "          - emptyDir: {medium: Memory}\n            name: run-lock\n", "          - emptyDir: {}\n            name: run-lock\n", "GC volumes"),
            ("gc-duplicate-run-lock-volume", gc, "          - emptyDir: {medium: Memory}\n            name: run-lock\n", "          - emptyDir: {medium: Memory}\n            name: run-lock\n          - emptyDir: {medium: Memory}\n            name: run-lock\n", "GC volumes"),
            ("gc-missing-dev-shm-mount", gc, "            - mountPath: /dev/shm\n              name: dev-shm\n", "", "GC volumeMounts"),
            ("gc-wrong-dev-shm-mount", gc, "            - mountPath: /dev/shm\n              name: dev-shm\n", "            - mountPath: /dev/shm-wrong\n              name: dev-shm\n", "GC volumeMounts"),
            ("gc-duplicate-dev-shm-mount", gc, "            - mountPath: /dev/shm\n              name: dev-shm\n", "            - mountPath: /dev/shm\n              name: dev-shm\n            - mountPath: /dev/shm\n              name: dev-shm\n", "GC volumeMounts"),
            ("gc-missing-dev-shm-volume", gc, "          - emptyDir: {medium: Memory, sizeLimit: 64Mi}\n            name: dev-shm\n", "", "GC volumes"),
            ("gc-wrong-dev-shm-medium", gc, "          - emptyDir: {medium: Memory, sizeLimit: 64Mi}\n            name: dev-shm\n", "          - emptyDir: {sizeLimit: 64Mi}\n            name: dev-shm\n", "GC volumes"),
            ("gc-wrong-dev-shm-size", gc, "          - emptyDir: {medium: Memory, sizeLimit: 64Mi}\n            name: dev-shm\n", "          - emptyDir: {medium: Memory, sizeLimit: 128Mi}\n            name: dev-shm\n", "GC volumes"),
            ("gc-duplicate-dev-shm-volume", gc, "          - emptyDir: {medium: Memory, sizeLimit: 64Mi}\n            name: dev-shm\n", "          - emptyDir: {medium: Memory, sizeLimit: 64Mi}\n            name: dev-shm\n          - emptyDir: {medium: Memory, sizeLimit: 64Mi}\n            name: dev-shm\n", "GC volumes"),
            ("gc-not-age-bounded", gc, "--filter until=168h --format json", "--filter until=24h --format json", "GC script"),
            ("gc-overlap", gc, "concurrencyPolicy: Forbid", "concurrencyPolicy: Allow", "CronJob concurrencyPolicy"),
            ("gc-no-scheduler-lock", gc, 'matchLabels:\n                    ci.brmartin.co.uk/job: "true"\n                namespaces: [ci, ci-maintenance-worker]\n                topologyKey:', 'matchLabels:\n                    ci.brmartin.co.uk/job: "false"\n                namespaces: [ci, ci-maintenance-worker]\n                topologyKey:', "GC scheduler exclusion"),
            ("gc-mutable-image", gc, module.GC_IMAGE, "quay.io/podman/stable:v5.8.2", "GC image"),
            ("gc-raw-delete", gc, "              for storage_driver in overlay vfs; do", "              rm -rf /var/lib/containers/storage\n              for storage_driver in overlay vfs; do", "GC must not raw-delete storage"),
            ("gc-no-active-gate", gc, "python3 -B /policy/maintenance-admission.py gc-claim", "true", "GC script"),
            ("gc-no-external-cleanup", gc, "ps -a --external", "ps -a", "GC script"),
            ("gc-broad-rbac", role, "verbs:\n  - list", "verbs:\n  - list\n  - get", "GC Role rules"),
            ("gc-unprivileged", gc, "privileged: true", "privileged: false", "GC securityContext"),
            ("gc-test-unlocked", wrapper, 'uv --no-config run --locked --script "${repo_root}/scripts/test_validate_hestia_ci_store_gc_alert.py"', 'python3 "${repo_root}/scripts/test_validate_hestia_ci_store_gc_alert.py"', "validate_contracts GC/alert test call count"),
            ("alert-wrong-mount", alert, 'expr: |-\n                    (\n                      label_replace(\n                        min by(instance) (\n                          (\n                            node_filesystem_avail_bytes{job="kubernetes-service-endpoints",app_kubernetes_io_name="node-exporter",mountpoint="/srv/noisy",fstype="xfs"}', 'expr: |-\n                    (\n                      label_replace(\n                        min by(instance) (\n                          (\n                            node_filesystem_avail_bytes{job="kubernetes-service-endpoints",app_kubernetes_io_name="node-exporter",mountpoint="/srv/noisy-bind",fstype="xfs"}', "alert PromQL"),
            ("alert-wrong-job", alert, 'expr: |-\n                    (\n                      label_replace(\n                        min by(instance) (\n                          (\n                            node_filesystem_avail_bytes{job="kubernetes-service-endpoints"', 'expr: |-\n                    (\n                      label_replace(\n                        min by(instance) (\n                          (\n                            node_filesystem_avail_bytes{job="kubernetes-pods"', "alert PromQL"),
            ("alert-wrong-node", alert, 'max by(internal_ip, node) (kube_node_info{node="hestia"})\n                    )\n                    or', 'max by(internal_ip, node) (kube_node_info{node="nyx"})\n                    )\n                    or', "alert PromQL"),
            ("alert-wrong-threshold", alert, "- 15", "- 10", "alert threshold conditions"),
            ("alert-not-fail-closed", alert, "          noDataState: Alerting\n          execErrState: OK\n          for: 5m\n          annotations:\n            description: The canonical node-exporter", "          noDataState: OK\n          execErrState: OK\n          for: 5m\n          annotations:\n            description: The canonical node-exporter", "alert noDataState"),
            ("alert-wrong-duration", alert, "          noDataState: Alerting\n          execErrState: OK\n          for: 5m\n          annotations:\n            description: The canonical node-exporter", "          noDataState: Alerting\n          execErrState: OK\n          for: 10m\n          annotations:\n            description: The canonical node-exporter", "alert for"),
        )
        for case in mutations:
            mutation(parent, *case)

    test_runtime_gate(module)
    print("Hestia CI store GC and /srv/noisy mutation tests passed")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1)
