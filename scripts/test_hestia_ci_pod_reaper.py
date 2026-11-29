#!/usr/bin/env python3
"""Focused fixtures for the CI pod reaper: it must NEVER delete a live pod, and
must reap only terminal/unknown pods that stopped more than the grace ago."""
import importlib.util
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / "infrastructure/shared-services/gitlab-runner/ci"
_spec = importlib.util.spec_from_file_location("pod_reaper", CI / "pod-reaper.py")
assert _spec is not None and _spec.loader is not None
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)

NOW = 2_000_000_000
GRACE = 900


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def pod(phase, created_ago=10_000, finished_ago=None) -> dict:
    status: dict = {"phase": phase}
    if finished_ago is not None:
        status["containerStatuses"] = [
            {"name": "build", "state": {"terminated": {"finishedAt": iso(NOW - finished_ago)}}}
        ]
    meta: dict = {"name": "p", "creationTimestamp": iso(NOW - created_ago)}
    return {"metadata": meta, "status": status}


class ReaperTests(unittest.TestCase):
    def test_never_touches_pending_or_running(self):
        for phase in ("Pending", "Running"):
            with self.subTest(phase=phase):
                # even with an ancient creation time, a live pod is never reaped
                self.assertFalse(m.is_orphan(pod(phase, created_ago=99_999), NOW, GRACE))

    def test_terminal_within_grace_is_kept(self):
        # runner may still be collecting artifacts right after the job ends
        self.assertFalse(m.is_orphan(pod("Succeeded", created_ago=5000, finished_ago=300), NOW, GRACE))
        self.assertFalse(m.is_orphan(pod("Failed", created_ago=5000, finished_ago=0), NOW, GRACE))

    def test_terminal_past_grace_is_reaped(self):
        self.assertTrue(m.is_orphan(pod("Succeeded", finished_ago=1000), NOW, GRACE))
        self.assertTrue(m.is_orphan(pod("Failed", finished_ago=1000), NOW, GRACE))

    def test_long_job_recent_finish_is_kept(self):
        # 3h-long job that finished 2 minutes ago: grace is measured from FINISH,
        # so it is kept -- this is the "don't delete real long jobs" guarantee.
        self.assertFalse(m.is_orphan(pod("Succeeded", created_ago=10_800, finished_ago=120), NOW, GRACE))

    def test_unknown_phase_without_status_uses_creation(self):
        self.assertTrue(m.is_orphan(pod("Unknown", created_ago=18_000), NOW, GRACE))
        self.assertFalse(m.is_orphan(pod("Unknown", created_ago=600), NOW, GRACE))

    def test_already_terminating_is_skipped(self):
        p = pod("Failed", finished_ago=5000)
        p["metadata"]["deletionTimestamp"] = "2026-11-29T00:00:00Z"
        self.assertFalse(m.is_orphan(p, NOW, GRACE))

    def test_unknown_phase_string_is_conservatively_kept(self):
        self.assertFalse(m.is_orphan(pod("Weird", finished_ago=5000), NOW, GRACE))

    def test_stopped_at_uses_latest_terminated_container(self):
        p = pod("Failed")
        p["status"]["containerStatuses"] = [
            {"state": {"terminated": {"finishedAt": iso(NOW - 2000)}}},
            {"state": {"terminated": {"finishedAt": iso(NOW - 100)}}},
        ]
        self.assertEqual(m.stopped_at(p), NOW - 100)

    def test_nanosecond_timestamp_parses(self):
        p = {"metadata": {"name": "p", "creationTimestamp": "2026-11-29T17:26:41.344827318Z"},
             "status": {"phase": "Failed",
                        "containerStatuses": [{"state": {"terminated": {"finishedAt": "2026-11-29T17:30:54.414548913Z"}}}]}}
        self.assertIsNotNone(m.stopped_at(p))

    def test_manifest_wiring(self):
        cj = (CI / "cronjob-ci-hestia-ci-pod-reaper.yaml").read_text()
        self.assertIn("name: hestia-ci-pod-reaper", cj)
        self.assertIn("*/3 * * * *", cj)
        self.assertIn("pod-reaper.py", cj)
        self.assertIn("serviceAccountName: hestia-ci-pod-reaper", cj)
        self.assertIn("@sha256:", cj)                       # image pinned by digest
        self.assertIn("REAP_GRACE_SECONDS", cj)
        # must NOT carry the anti-affinity job label (would consume a CI slot)
        self.assertNotIn('ci.brmartin.co.uk/job: "true"', cj)

    def test_rbac_grants_only_pod_delete_in_ci(self):
        rbac = (CI / "rbac-ci-hestia-ci-pod-reaper.yaml").read_text()
        self.assertIn("name: hestia-ci-pod-reaper", rbac)
        self.assertIn("namespace: ci\n", rbac)
        self.assertIn("resources: [pods]", rbac)
        self.assertIn("verbs: [get, list, delete]", rbac)


if __name__ == "__main__":
    unittest.main()
