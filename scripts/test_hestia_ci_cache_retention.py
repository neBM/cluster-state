#!/usr/bin/env python3
"""Focused stdlib retention/admission fixtures; never perform host cleanup."""
import contextlib
import copy
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import textwrap
import tracemalloc
from types import SimpleNamespace
import unittest
import urllib.parse
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / 'infrastructure/shared-services/gitlab-runner/ci'
spec = importlib.util.spec_from_file_location('retention', CI / 'cache-retention.py')
assert spec is not None and spec.loader is not None
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)
admission_spec = importlib.util.spec_from_file_location('admission', CI / 'maintenance-admission.py')
assert admission_spec is not None and admission_spec.loader is not None
a = importlib.util.module_from_spec(admission_spec)
admission_spec.loader.exec_module(a)


class FakeAPI:
    def __init__(self, state, snapshot, jobs):
        self.cm = {'kind': 'ConfigMap', 'metadata': {'name': 'hestia-ci-maintenance-state',
                   'namespace': 'ci-maintenance', 'uid': 'state-uid', 'resourceVersion': '1'},
                   'data': {'state.json': json.dumps(state)}}
        self.snapshot, self.jobs, self.fail_save = snapshot, jobs, False

    def request(self, method, path, body=None):
        if path == a.STATE:
            if method == 'PUT':
                if self.fail_save:
                    raise OSError('fixture state unavailable')
                if body['metadata']['resourceVersion'] != self.cm['metadata']['resourceVersion']:
                    raise a.Conflict('fixture CAS')
                self.cm = copy.deepcopy(body)
                self.cm['metadata']['resourceVersion'] = str(int(self.cm['metadata']['resourceVersion']) + 1)
            return copy.deepcopy(self.cm), {}
        if any(path.startswith(p) for p in (a.PODS, a.CONTROL_PODS, a.WORKER_PODS)):
            namespace = path.split('/')[4]
            return {'metadata': {}, 'items': copy.deepcopy([p for p in self.snapshot if p['metadata']['namespace'] == namespace])}, {}
        if '/jobs/' in path:
            return copy.deepcopy(self.jobs[path.rsplit('/', 1)[1]]), {}
        raise AssertionError((method, path))


class FakeGitLab:
    def __init__(self, paused=False):
        self.paused, self.puts, self.unknown = paused, [], False
        self.pages, self.queries = {}, []

    def request(self, method, path, body=None):
        if method == 'PUT':
            assert path == '/runners/2' and set(body) == {'paused'} and type(body['paused']) is bool
            self.puts.append(copy.deepcopy(body))
            self.paused = body['paused']
            if self.unknown:
                raise TimeoutError('fixture effect unknown')
            return {'id': 2, 'paused': self.paused}, {}
        if path == '/runners/2':
            return {'id': 2, 'paused': self.paused}, {}
        parsed = urllib.parse.urlsplit(path)
        query = urllib.parse.parse_qs(parsed.query)
        assert method == 'GET' and parsed.path == '/runners/2/jobs'
        assert set(query) == {'status', 'per_page', 'page'} and query['per_page'] == ['100']
        status, page = query['status'][0], query['page'][0]
        self.queries.append((status, page))
        return copy.deepcopy(self.pages.get(status, {'1': ([], {'X-Next-Page': ''})})[page])


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.slot = 1793872020  # Replaced below with an exact UTC minute47.
        self.slot = self.slot // 3600 * 3600 + 47 * 60
        self.clock = self.slot + 10
        self.policy = 'f' * 64
        self.coordinator = self.pod('coord', 'hestia-ci-maintenance-admission')
        self.worker = self.pod('worker', 'hestia-ci-cache-retention')
        self.recovery = self.pod('recovery', 'hestia-ci-maintenance-recovery')
        snapshot = [self.coordinator, self.worker, self.recovery]
        stamp = a.dt.datetime.fromtimestamp(self.slot, a.dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        jobs = {p['metadata']['name'] + '-job': {'metadata': {
            'namespace': p['metadata']['namespace'], 'name': p['metadata']['name'] + '-job',
            'uid': p['metadata']['name'] + '-job-uid',
            'annotations': {'batch.kubernetes.io/cronjob-scheduled-timestamp': stamp},
            'ownerReferences': [{'kind': 'CronJob', 'name': p['metadata']['labels']['app'],
                                 'controller': True, 'uid': 'cron-uid'}]},
            'spec': {'template': {'spec': copy.deepcopy(p['spec'])}}} for p in snapshot}
        state = {'schema': 1, 'runner': 2, 'uid': 'state-uid', 'policy': self.policy,
                 'heartbeat': self.clock, 'phase': 'IDLE', 'operation': None, 'gc_holder': None}
        self.api = FakeAPI(state, snapshot, jobs)
        self.store = a.Store(self.api, self.policy)
        self.gl = FakeGitLab()
        self.me, self.who, self.rec = map(a.pod_identity, snapshot)

    def pod(self, name, app):
        labels = {'app': app}
        if name == 'worker':
            labels.update({'ci.brmartin.co.uk/job': 'true', 'ci.brmartin.co.uk/maintenance': 'true'})
        return {'metadata': {'namespace': 'ci-maintenance-worker' if name == 'worker' else 'ci-maintenance', 'uid': name + '-uid', 'name': name, 'labels': labels,
                'ownerReferences': [{'kind': 'Job', 'name': name + '-job', 'uid': name + '-job-uid', 'controller': True}]},
                'spec': {'containers': [{'name': 'main'}], 'nodeName': 'hestia',
                         'serviceAccountName': 'hestia-ci-maintenance-worker' if name == 'worker' else app,
                         'volumes': [{'name': 'policy', 'configMap': {'name': 'hestia-ci-cache-retention-fixture'}}]},
                'status': {'phase': 'Running', 'containerStatuses': [{'name': 'main', 'state': {'running': {}}}]}}

    def finish(self, name, phase='Succeeded'):
        pod = next(p for p in self.api.snapshot if p['metadata']['name'] == name)
        pod['status'] = {'phase': phase, 'containerStatuses': [{'name': 'main', 'state': {'terminated': {'exitCode': 0}}}]}

    def coordinate(self):
        a.coordinate(self.store, self.gl, self.me, now=lambda: self.clock,
                     sleep=lambda _: setattr(self, 'clock', self.clock + 1200))

    def recover(self):
        a.recover(self.store, self.gl, self.rec, now=lambda: self.clock)

    def state(self):
        return self.store.read()[1]

    def save(self, state):
        cm, _ = self.store.read()
        self.store.save(cm, state)

    def test_foreign_ci_cannot_claim_or_retire_worker(self):
        forged = copy.deepcopy(self.worker)
        forged['metadata']['namespace'] = 'ci'
        with self.assertRaises(a.Refuse):
            a.scheduled(self.api, forged, 'hestia-ci-cache-retention')
        with self.assertRaises(a.Refuse):
            a.WorkerFence(self.store, a.pod_identity(forged))
        self.assertFalse(a.terminal([forged], self.who))
        self.api.snapshot[1] = forged
        with self.assertRaises(a.Refuse):
            self.coordinate()
        self.assertIsNone(self.state()['operation']['worker'])

    def add_gc(self):
        gc = copy.deepcopy(self.worker)
        gc['metadata'].update(name='gc', uid='gc-uid', labels={
            'app': 'hestia-ci-store-gc', 'ci.brmartin.co.uk/job': 'true',
            'ci.brmartin.co.uk/maintenance': 'true'}, ownerReferences=[{
                'kind': 'Job', 'name': 'gc-job', 'uid': 'gc-job-uid', 'controller': True}])
        gc['spec']['serviceAccountName'] = 'hestia-ci-store-gc'
        self.api.snapshot.append(gc)
        self.api.jobs['gc-job'] = {'metadata': {'namespace': a.WORKER_NAMESPACE,
            'name': 'gc-job', 'uid': 'gc-job-uid'}, 'spec': {'template': {'spec': copy.deepcopy(gc['spec'])}}}
        return a.pod_identity(gc)

    def scheduled_gc(self):
        who = self.add_gc()
        self.slot = self.slot // 86400 * 86400 + 4 * 3600 + 17 * 60
        self.clock = self.slot - 50
        self.coordinator['metadata']['labels']['app'] = 'hestia-ci-store-gc-admission'
        for name, cron, slot in (('coord-job', 'hestia-ci-store-gc-admission', self.slot - 60),
                                ('gc-job', 'hestia-ci-store-gc', self.slot)):
            meta = self.api.jobs[name]['metadata']
            meta['ownerReferences'] = [{'kind': 'CronJob', 'name': cron, 'controller': True, 'uid': 'cron-uid'}]
            meta['annotations'] = {'batch.kubernetes.io/cronjob-scheduled-timestamp':
                a.dt.datetime.fromtimestamp(slot, a.dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}
        state = self.state()
        state['heartbeat'] = self.clock
        self.save(state)
        return who

    def test_scheduled_gc_backlog_pause_drain_claim_retire_restore(self):
        who = self.scheduled_gc()
        self.gl.pages['running'] = {'1': ([{'id': 8, 'status': 'running'}], {'X-Next-Page': ''})}
        def natural_drain(_):
            self.assertEqual(self.gl.puts, [{'paused': True}])
            self.assertEqual(self.state()['phase'], 'DRAINING')
            self.gl.pages.clear()
            self.clock = self.slot + 1
        a.coordinate(self.store, self.gl, self.me, now=lambda: self.clock, sleep=natural_drain)
        self.assertEqual(self.state()['operation']['slot'], self.slot)
        self.assertEqual(self.state()['operation']['worker'], who)
        self.claim_gc(who)
        self.assertTrue(self.state()['operation']['claimed'])
        self.assertEqual(self.state()['gc_holder']['identity'], who)
        self.finish('coord')
        self.recover()
        self.assertTrue(self.gl.paused)
        gc = self.api.snapshot[-1]
        gc['spec']['initContainers'] = [{'name': 'init'}]
        gc['spec']['ephemeralContainers'] = [{'name': 'debug'}]
        self.finish('gc')
        self.recover()
        self.assertTrue(self.gl.paused)  # Main/phase termination is insufficient.
        for key, name in (('initContainerStatuses', 'init'), ('ephemeralContainerStatuses', 'debug')):
            gc['status'][key] = [{'name': name, 'state': {'terminated': {'exitCode': 0}}}]
        self.recover()
        self.assertEqual(self.state()['phase'], 'DONE')
        self.assertIsNone(self.state()['gc_holder'])
        self.assertEqual(self.gl.puts, [{'paused': True}, {'paused': False}])

    def test_scheduled_gc_never_falls_back_to_idle_manual_claim(self):
        who = self.scheduled_gc()
        self.clock = self.slot + 1
        with self.assertRaises(a.Refuse):
            self.claim_gc(who)
        self.assertIsNone(self.state()['gc_holder'])

    def gc_gate(self):
        payload = {'metadata': {}, 'items': copy.deepcopy([
            p for p in self.api.snapshot if p['metadata']['namespace'] in {'ci', a.WORKER_NAMESPACE}])}
        self.assertTrue(r.pod_gate(payload, 'gc-uid'))

    def test_scheduled_gc_pending_ci_during_wait_releases_without_claim(self):
        who = self.scheduled_gc()
        self.finish('worker')
        self.clock = self.slot + 1
        state = self.state()
        state['phase'] = 'DRAINING'
        state['operation'] = a.new_operation(self.slot, self.me, self.policy)
        state['operation']['write'] = 'none'
        self.save(state)
        def materialize(_):
            job = copy.deepcopy(self.worker)
            job['metadata'].update(namespace='ci', name='accepted', uid='accepted',
                                   labels={'ci.brmartin.co.uk/job': 'true'})
            job['spec']['nodeName'] = ''
            job['status']['phase'] = 'Pending'
            self.api.snapshot.append(job)
            self.clock += 2
        with self.assertRaisesRegex(r.Refuse, 'active CI Pod'):
            a.gc_claim(self.store, who, self.gc_gate, now=lambda: self.clock, sleep=materialize)
        self.assertIsNone(self.state()['gc_holder'])
        self.assertFalse(self.state()['operation']['claimed'])
        self.finish('gc', 'Failed')
        self.finish('coord', 'Failed')
        self.recover()
        self.assertEqual(self.state()['phase'], 'DONE')
        # A running coordinator also detects a terminal refusal before drain.
        self.setUp()
        self.scheduled_gc()
        self.finish('gc', 'Failed')
        with self.assertRaisesRegex(a.Refuse, 'retired before admission'):
            self.coordinate()
        self.finish('coord', 'Failed')
        self.recover()
        self.assertFalse(self.gl.paused)

    def test_scheduled_gc_wait_to_grant_and_entrypoint_no_management_access(self):
        who = self.scheduled_gc()
        self.finish('worker')
        self.clock = self.slot + 1
        state = self.state()
        state['phase'] = 'DRAINING'
        state['operation'] = a.new_operation(self.slot, self.me, self.policy)
        state['operation']['write'] = 'none'
        self.save(state)
        def grant(_):
            state = self.state()
            state['phase'] = 'ADMITTED'
            state['operation']['worker'] = who
            self.save(state)
            self.clock += 2
        a.gc_claim(self.store, who, self.gc_gate, now=lambda: self.clock, sleep=grant)
        self.assertEqual(self.state()['phase'], 'CLAIMED')
        self.setUp()
        who = self.add_gc()
        # Actual entrypoint/import split with inert input I/O; no client/token.
        with patch.object(a, 'kube_store', return_value=self.store), \
                patch.object(a, 'self_identity', return_value=who), \
                patch.object(a, 'HTTP', side_effect=AssertionError('management client forbidden')), \
                patch.object(Path, 'read_text', side_effect=AssertionError('credential read forbidden')), \
                patch.object(importlib.util, 'module_from_spec', return_value=SimpleNamespace(api_gate=lambda: None)), \
                patch.object(importlib.machinery.SourceFileLoader, 'exec_module'), \
                patch.object(a.sys, 'argv', ['maintenance-admission.py', 'gc-claim']), \
                patch.dict(os.environ, {'POD_NAMESPACE': a.WORKER_NAMESPACE}), \
                contextlib.redirect_stdout(io.StringIO()):
            a.main()
        self.assertEqual(self.state()['gc_holder']['identity'], who)

    def test_scheduled_gc_missing_sealed_cross_slot_and_expired_release_promptly(self):
        for kind in ('IDLE', 'DONE', 'CLOSING', 'RESTORING', 'ALERT', 'cross-slot', 'expired', 'late-gate'):
            with self.subTest(kind=kind):
                self.setUp()
                who = self.scheduled_gc()
                self.coordinate()
                self.clock = self.slot + 1
                state = self.state()
                if kind == 'cross-slot':
                    state['phase'] = 'DRAINING'
                    state['operation'] = a.new_operation(self.slot + 1800, self.me, self.policy)
                    state['operation']['write'] = 'none'
                elif kind == 'expired':
                    self.clock = self.slot + 1200
                elif kind == 'late-gate':
                    pass  # A complete consumer snapshot crosses the wait bound.
                elif kind == 'IDLE':
                    state['phase'], state['operation'] = 'IDLE', None
                else:
                    state['phase'] = kind
                    if kind == 'DONE':
                        state['operation']['restored'] = True
                self.save(state)
                def gate():
                    if kind == 'late-gate':
                        self.clock = self.slot + 1200
                with self.assertRaises(a.Refuse):
                    a.gc_claim(self.store, who, gate, now=lambda: self.clock, sleep=self.fail)
                self.assertIsNone(self.state()['gc_holder'])

    def test_scheduled_gc_identity_mutations_never_claim(self):
        for kind in ('hour', 'minute', 'owner', 'owner-uid', 'owner-shape', 'uid', 'sa', 'bundle'):
            with self.subTest(kind=kind):
                self.setUp()
                who = self.scheduled_gc()
                self.coordinate()
                self.clock = self.slot + 1
                job = self.api.jobs['gc-job']
                meta = job['metadata']
                if kind in {'hour', 'minute'}:
                    stamp = meta['annotations']['batch.kubernetes.io/cronjob-scheduled-timestamp']
                    meta['annotations']['batch.kubernetes.io/cronjob-scheduled-timestamp'] = stamp.replace(
                        '04:17', '05:17' if kind == 'hour' else '04:47')
                elif kind == 'owner':
                    meta['ownerReferences'][0]['name'] = a.CACHE
                elif kind == 'owner-uid':
                    meta['ownerReferences'][0]['uid'] = ''
                elif kind == 'owner-shape':
                    meta['ownerReferences'] = [None]
                elif kind == 'uid':
                    meta['uid'] = 'replacement'
                elif kind == 'sa':
                    job['spec']['template']['spec']['serviceAccountName'] = a.CACHE_CONTROL
                else:
                    job['spec']['template']['spec']['volumes'][0]['configMap']['name'] += '-other'
                with self.assertRaises(a.Refuse):
                    a.gc_claim(self.store, who, lambda: None, now=lambda: self.clock, sleep=self.fail)
                self.assertIsNone(self.state()['gc_holder'])

    def test_scheduled_gc_claim_cas_seal_and_duplicate_are_one_shot(self):
        who = self.scheduled_gc()
        self.coordinate()
        self.clock = self.slot + 1
        original = self.store.save
        def seal(cm, state):
            if state['phase'] == 'CLAIMED':
                other_cm, other = self.store.read()
                other['phase'] = 'CLOSING'
                original(other_cm, other)
            return original(cm, state)
        with patch.object(self.store, 'save', seal), self.assertRaises(a.Conflict):
            self.claim_gc(who)
        self.assertIsNone(self.state()['gc_holder'])
        self.setUp()
        who = self.scheduled_gc()
        self.coordinate()
        self.clock = self.slot + 1
        self.claim_gc(who)
        with self.assertRaises(a.Refuse):
            self.claim_gc(who)
        self.assertEqual(self.state()['gc_holder']['identity'], who)

    def test_scheduled_gc_terminal_unclaimed_restores_promptly(self):
        self.scheduled_gc()
        self.coordinate()
        self.finish('coord')
        self.finish('gc', 'Failed')
        self.recover()
        self.assertEqual(self.state()['phase'], 'DONE')
        self.assertEqual(self.state()['operation']['outcome'], 'worker-unclaimed')
        self.assertFalse(self.gl.paused)

    def test_scheduled_gc_previous_slot_blocks_hourly_until_retired(self):
        who = self.scheduled_gc()
        self.coordinate()
        self.clock = self.slot + 1
        self.claim_gc(who)
        self.finish('coord')
        self.clock = self.slot + 1801  # Next hourly :47 cache slot.
        self.coordinator['metadata']['labels']['app'] = a.CACHE_CONTROL
        meta = self.api.jobs['coord-job']['metadata']
        meta['ownerReferences'][0]['name'] = a.CACHE_CONTROL
        meta['annotations']['batch.kubernetes.io/cronjob-scheduled-timestamp'] = (
            a.dt.datetime.fromtimestamp(self.slot + 1800, a.dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
        with self.assertRaisesRegex(a.Refuse, 'operation not closed'):
            self.coordinate()
        self.recover()
        self.assertEqual(self.gl.puts, [{'paused': True}])
        self.finish('gc')
        self.recover()
        self.assertEqual(self.gl.puts, [{'paused': True}, {'paused': False}])
        self.assertEqual(self.state()['phase'], 'DONE')
        # The frozen cache entrypoint supplies neither a slot nor a gate.
        self.hourly_worker_slot(self.slot + 1800)
        self.assert_cache_refuses_within_control_window()

    def hourly_worker_slot(self, slot):
        self.api.jobs['worker-job']['metadata']['annotations']['batch.kubernetes.io/cronjob-scheduled-timestamp'] = (
            a.dt.datetime.fromtimestamp(slot, a.dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))

    def assert_cache_refuses_within_control_window(self, transition=None):
        start = self.clock
        def poll(seconds):
            self.clock += seconds
            if transition is not None:
                transition()
        fence = a.WorkerFence(self.store, self.who, now=lambda: self.clock)
        with self.assertRaises(a.Refuse):
            fence.claim(sleep=poll)
        self.assertLessEqual(self.clock - start, 90, 'unclaimed cache worker retained Hestia')
        self.assertIsNone(fence.operation)

    def test_cache_foreign_claimed_to_done_between_polls_releases(self):
        who = self.scheduled_gc()
        self.coordinate()
        self.clock = self.slot + 1
        self.claim_gc(who)
        self.finish('coord')
        self.clock = self.slot + 1801
        self.hourly_worker_slot(self.slot + 1800)
        def restore():
            self.finish('gc')
            self.recover()
        self.assert_cache_refuses_within_control_window(restore)

    def test_cache_pregrant_consumer_arrival_releases_without_claim(self):
        cases = ((wait_phase, node, phase)
                 for wait_phase in ('IDLE', 'PAUSE_INTENT', 'DRAINING')
                 for node, phase in (('', 'Pending'), ('hestia', 'Pending'),
                                     ('hestia', 'Running'), ('unknown', 'Running')))
        for wait_phase, node, phase in cases:
            with self.subTest(wait_phase=wait_phase, node=node, phase=phase):
                self.setUp()
                if wait_phase != 'IDLE':
                    state = self.state()
                    state['phase'] = wait_phase
                    state['operation'] = a.new_operation(self.slot, self.me, self.policy)
                    if wait_phase == 'DRAINING':
                        state['operation']['write'] = 'none'
                    self.save(state)
                start = self.clock
                def materialize(seconds):
                    job = copy.deepcopy(self.worker)
                    job['metadata'].update(namespace='ci', name='accepted', uid='accepted',
                                           labels={'ci.brmartin.co.uk/job': 'true'})
                    job['spec']['nodeName'] = node
                    job['status']['phase'] = phase
                    self.api.snapshot.append(job)
                    self.clock += seconds
                fence = a.WorkerFence(self.store, self.who, now=lambda: self.clock)
                with self.assertRaisesRegex((a.Refuse, r.Refuse), 'active CI Pod'):
                    fence.claim(sleep=materialize)
                self.assertLessEqual(self.clock - start, 2)
                self.assertIsNone(fence.operation)
                self.assertEqual(self.gl.puts, [])

    def test_cache_start_before_pause_from_idle_or_previous_gc_done_can_claim(self):
        for previous_gc in (False, True):
            with self.subTest(previous_gc=previous_gc):
                self.setUp()
                if previous_gc:
                    who = self.scheduled_gc()
                    self.coordinate()
                    self.clock = self.slot + 1
                    self.claim_gc(who)
                    self.finish('coord')
                    self.finish('gc')
                    self.recover()
                    self.finish('recovery')
                    self.slot += 1800
                    self.clock = self.slot + 1
                    self.coordinator['metadata']['labels']['app'] = a.CACHE_CONTROL
                    self.coordinator['status'] = copy.deepcopy(self.worker['status'])
                    meta = self.api.jobs['coord-job']['metadata']
                    meta['ownerReferences'][0]['name'] = a.CACHE_CONTROL
                    meta['annotations']['batch.kubernetes.io/cronjob-scheduled-timestamp'] = (
                        a.dt.datetime.fromtimestamp(self.slot, a.dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
                    self.hourly_worker_slot(self.slot)
                    state = self.state()
                    state['heartbeat'] = self.clock
                    self.save(state)
                def grant(seconds):
                    self.clock += seconds
                    self.coordinate()
                fence = a.WorkerFence(self.store, self.who, now=lambda: self.clock)
                fence.claim(sleep=grant)
                self.assertEqual(self.state()['phase'], 'CLAIMED')
                self.assertEqual(self.state()['operation']['slot'], self.slot)

    def test_cache_pending_self_published_running_can_claim(self):
        for start in ('ADMITTED', 'IDLE', 'heracles', 'nyx'):
            with self.subTest(start=start):
                self.setUp()
                self.worker['status']['phase'] = 'Pending'
                if start != 'IDLE':
                    self.coordinate()
                if start in {'heracles', 'nyx'}:
                    remote = copy.deepcopy(self.worker)
                    remote['metadata'].update(namespace='ci', name='remote', uid='remote',
                                              labels={'ci.brmartin.co.uk/job': 'true'})
                    remote['spec']['nodeName'] = start
                    self.api.snapshot.append(remote)
                sleeps = []
                fence = a.WorkerFence(self.store, self.who, now=lambda: self.clock)
                def publish(seconds):
                    sleeps.append(seconds)
                    self.assertIsNone(fence.operation)
                    op = self.state()['operation']
                    self.assertTrue(op is None or not op['claimed'])
                    self.assertEqual(self.worker['status']['phase'], 'Pending')
                    self.clock += seconds
                    self.worker['status']['phase'] = 'Running'
                    if start == 'IDLE':
                        self.coordinate()
                fence.claim(sleep=publish)
                self.assertEqual(sleeps, [2])
                self.assertEqual(self.state()['phase'], 'CLAIMED')
                self.assertTrue(self.state()['operation']['claimed'])
                fence.check()

    def test_cache_persistent_pending_self_is_bounded_and_unclaimed(self):
        for admitted in (False, True):
            with self.subTest(admitted=admitted):
                self.setUp()
                self.worker['status']['phase'] = 'Pending'
                if admitted:
                    self.coordinate()
                start, sleeps = self.clock, []
                fence = a.WorkerFence(self.store, self.who, now=lambda: self.clock)
                def poll(seconds):
                    sleeps.append(seconds)
                    self.clock += seconds
                    self.assertIsNone(fence.operation)
                    op = self.state()['operation']
                    self.assertTrue(op is None or not op['claimed'])
                with self.assertRaisesRegex(a.Refuse, 'did not become Running'):
                    fence.claim(sleep=poll)
                self.assertEqual(sleeps, [2] * 14)
                self.assertEqual(self.clock - start, 28)
                self.assertIsNone(fence.operation)
                self.assertEqual(self.state()['phase'], 'ADMITTED' if admitted else 'IDLE')

    def test_cache_pending_self_consumer_arrival_refuses_without_claim(self):
        for namespace in ('ci', a.WORKER_NAMESPACE):
            with self.subTest(namespace=namespace):
                self.setUp()
                self.worker['status']['phase'] = 'Pending'
                self.coordinate()
                sleeps = []
                def materialize(seconds):
                    sleeps.append(seconds)
                    self.assertFalse(self.state()['operation']['claimed'])
                    self.clock += seconds
                    job = copy.deepcopy(self.worker)
                    job['metadata'].update(namespace=namespace, name='accepted', uid='accepted')
                    job['spec']['nodeName'] = ''
                    self.api.snapshot.append(job)
                fence = a.WorkerFence(self.store, self.who, now=lambda: self.clock)
                with self.assertRaisesRegex(a.Refuse, 'active CI Pod'):
                    fence.claim(sleep=materialize)
                self.assertEqual(sleeps, [2])
                self.assertFalse(self.state()['operation']['claimed'])
                self.assertIsNone(fence.operation)

    def test_cache_pending_self_invalidated_during_wait_refuses_immediately(self):
        for kind in ('uid', 'owner', 'labels', 'app', 'node', 'deleting', 'unknown', 'job-uid'):
            with self.subTest(kind=kind):
                self.setUp()
                self.worker['status']['phase'] = 'Pending'
                self.coordinate()
                sleeps = []
                def invalidate(seconds):
                    sleeps.append(seconds)
                    self.assertEqual(len(sleeps), 1, 'invalid self was retried')
                    self.assertFalse(self.state()['operation']['claimed'])
                    self.clock += seconds
                    if kind == 'uid':
                        self.worker['metadata']['uid'] = 'replacement'
                    elif kind == 'owner':
                        self.worker['metadata']['ownerReferences'][0]['uid'] = 'replacement'
                    elif kind == 'labels':
                        self.worker['metadata']['labels']['ci.brmartin.co.uk/maintenance'] = 'false'
                    elif kind == 'app':
                        self.worker['metadata']['labels']['app'] = a.GC
                    elif kind == 'node':
                        self.worker['spec']['nodeName'] = 'heracles'
                    elif kind == 'deleting':
                        self.worker['metadata']['deletionTimestamp'] = '2026-11-09T00:00:00Z'
                    elif kind == 'unknown':
                        self.worker['status']['phase'] = 'Unknown'
                    else:
                        self.api.jobs['worker-job']['metadata']['uid'] = 'replacement'
                fence = a.WorkerFence(self.store, self.who, now=lambda: self.clock)
                with self.assertRaises(a.Refuse):
                    fence.claim(sleep=invalidate)
                self.assertEqual(sleeps, [2])
                self.assertFalse(self.state()['operation']['claimed'])
                self.assertIsNone(fence.operation)

    def test_cache_pending_self_rechecks_complete_unique_snapshots(self):
        for kind in ('incomplete', 'malformed', 'duplicate'):
            with self.subTest(kind=kind):
                self.setUp()
                self.worker['status']['phase'] = 'Pending'
                self.coordinate()
                original, sleeps = self.api.request, []
                def request(method, path, body=None):
                    value, headers = original(method, path, body)
                    if sleeps and path.startswith(a.PODS):
                        assert isinstance(value, dict)
                        if kind == 'incomplete':
                            value['metadata']['continue'] = 'next'
                        elif kind == 'malformed':
                            value['items'].append({'metadata': {}})
                        else:
                            duplicate = copy.deepcopy(self.worker)
                            duplicate['metadata']['namespace'] = 'ci'
                            value['items'].append(duplicate)
                    return value, headers
                def poll(seconds):
                    sleeps.append(seconds)
                    self.assertEqual(len(sleeps), 1, 'invalid snapshot was retried')
                    self.clock += seconds
                fence = a.WorkerFence(self.store, self.who, now=lambda: self.clock)
                with patch.object(self.api, 'request', request), self.assertRaises(a.Refuse):
                    fence.claim(sleep=poll)
                self.assertEqual(sleeps, [2])
                self.assertFalse(self.state()['operation']['claimed'])
                self.assertIsNone(fence.operation)

    def test_cache_same_slot_done_or_foreign_worker_grant_never_waits(self):
        for phase in ('DONE', 'ADMITTED', 'CLAIMED'):
            with self.subTest(phase=phase):
                self.setUp()
                self.coordinate()
                state = self.state()
                state['phase'] = phase
                if phase == 'DONE':
                    state['operation']['restored'] = True
                else:
                    state['operation']['worker'] = dict(self.who, uid='replacement')
                    state['operation']['claimed'] = phase == 'CLAIMED'
                self.save(state)
                with self.assertRaises(a.Refuse):
                    a.WorkerFence(self.store, self.who, now=lambda: self.clock).claim(sleep=self.fail)

    def test_scheduled_gc_duplicate_worker_and_wrong_control_schedule_refused(self):
        self.scheduled_gc()
        duplicate = copy.deepcopy(self.api.snapshot[-1])
        duplicate['metadata'].update(name='gc-duplicate', uid='gc-duplicate')
        self.api.snapshot.append(duplicate)
        with self.assertRaisesRegex(a.Refuse, 'ambiguous worker'):
            self.coordinate()
        self.assertIsNone(self.state()['operation']['worker'])
        self.setUp()
        self.scheduled_gc()
        self.api.jobs['coord-job']['metadata']['annotations']['batch.kubernetes.io/cronjob-scheduled-timestamp'] = (
            a.dt.datetime.fromtimestamp(self.slot, a.dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))
        with self.assertRaises(a.Refuse):
            self.coordinate()
        self.assertEqual(self.gl.puts, [])

    def claim_gc(self, who):
        a.gc_claim(self.store, who, lambda: None, now=lambda: self.clock)

    def test_gc_claim_durable_before_effect_and_failure_zero_effects(self):
        who = self.add_gc()
        trace = []
        def gate():
            trace.append(self.state()['gc_holder'])
        a.gc_claim(self.store, who, gate, now=lambda: self.clock)
        self.assertIsNone(trace[0])
        self.assertEqual(trace[1]['identity'], who)
        self.finish('gc')
        self.recover()
        self.assertIsNone(self.state()['gc_holder'])
        self.assertEqual(self.gl.puts, [])
        self.api.fail_save = True
        trace.clear()
        with self.assertRaises(OSError):
            a.gc_claim(self.store, who, gate, now=lambda: self.clock)
        self.assertEqual(len(trace), 1)

    def test_gc_wins_coordinator_waits_and_restoration_waits_for_exact_retirement(self):
        who = self.add_gc()
        self.claim_gc(who)
        with self.assertRaises(a.Refuse):
            self.coordinate()
        self.assertEqual(self.state()['phase'], 'CLOSING')
        self.assertIsNone(self.state()['operation']['worker'])
        self.finish('coord')
        gc = self.api.snapshot[-1]
        for change in ('running', 'phase-only', 'missing', 'replacement', 'job-replacement'):
            saved = copy.deepcopy(gc)
            if change == 'phase-only':
                gc['status']['phase'] = 'Succeeded'
            elif change == 'missing':
                self.api.snapshot.remove(gc)
            elif change == 'replacement':
                gc['metadata']['uid'] = 'other'
            elif change == 'job-replacement':
                gc['metadata']['ownerReferences'][0]['uid'] = 'other'
            self.recover()
            self.assertEqual(self.gl.puts, [{'paused': True}], change)
            if change == 'missing':
                self.api.snapshot.append(gc)
            gc.clear()
            gc.update(saved)
        self.finish('gc')
        self.recover()
        self.assertEqual(self.gl.puts, [{'paused': True}, {'paused': False}])
        self.assertEqual(self.state()['phase'], 'DONE')
        self.assertIsNone(self.state()['gc_holder'])

    def test_gc_late_claim_and_stale_cas_are_fenced(self):
        who = self.add_gc()
        cm, stale = self.store.read()
        self.coordinate()
        for phase in ('ADMITTED', 'CLAIMED', 'CLOSING', 'RESTORING', 'ALERT'):
            state = self.state()
            state['phase'] = phase
            state['operation']['claimed'] = True
            self.save(state)
            with self.assertRaises(a.Refuse):
                self.claim_gc(who)
        stale['gc_holder'] = {'identity': who, 'claimed_at': self.clock}
        with self.assertRaises(a.Conflict):
            self.store.save(cm, stale)
        self.assertIsNone(self.state()['gc_holder'])

    def heartbeat_race(self, **changes):
        """Persist a concurrent recovery heartbeat, retaining the same schema."""
        concurrent = json.loads(self.api.cm['data']['state.json'])
        concurrent['heartbeat'] = self.clock + 30
        concurrent.update(changes)
        self.api.cm['metadata']['resourceVersion'] = str(
            int(self.api.cm['metadata']['resourceVersion']) + 1)
        self.api.cm['data']['state.json'] = json.dumps(concurrent)

    def test_heartbeat_only_race_retries_state_transition(self):
        cm, state = self.store.read()
        self.heartbeat_race()
        state['phase'] = 'ALERT'
        saved = self.store.save(cm, state)
        self.assertEqual(saved['phase'], 'ALERT')
        self.assertEqual(saved['heartbeat'], self.clock + 30)
        self.assertEqual(self.state()['phase'], 'ALERT')

    def test_semantic_race_still_refuses_without_overwrite(self):
        who = self.add_gc()
        cm, state = self.store.read()
        self.heartbeat_race(gc_holder={'identity': who, 'claimed_at': self.clock})
        state['phase'] = 'ALERT'
        with self.assertRaises(a.Conflict):
            self.store.save(cm, state)
        self.assertEqual(self.state()['phase'], 'IDLE')
        self.assertEqual(self.state()['gc_holder']['identity'], who)

    def test_repeated_heartbeat_races_are_bounded_and_refuse(self):
        cm, state = self.store.read()
        state['phase'] = 'ALERT'
        original = self.api.request
        def always_raced(method, path, body=None):
            if method == 'PUT' and path == a.STATE:
                self.heartbeat_race()
                raise a.Conflict('fixture CAS')
            return original(method, path, body)
        with patch.object(self.api, 'request', always_raced), self.assertRaises(a.Conflict):
            self.store.save(cm, state)
        self.assertEqual(self.state()['phase'], 'IDLE')

    def test_idle_unknown_gc_has_bounded_warning_and_strict_schema(self):
        who = self.add_gc()
        self.claim_gc(who)
        state = self.state()
        state['gc_holder']['claimed_at'] = True
        with self.assertRaises(a.Refuse):
            self.save(state)
        self.api.snapshot.pop()
        self.clock += 2700
        with self.assertRaises(a.Refuse):
            self.recover()
        self.assertEqual(self.state()['phase'], 'ALERT')
        self.assertEqual(self.gl.puts, [])

    def test_gc_start_real_cas_loses_to_coordinator_without_effects(self):
        who = self.add_gc()
        original = self.store.save
        trace = []
        def race(cm, state):
            if state['gc_holder'] is not None and not trace:
                trace.append('coordinator-wins')
                self.coordinate()
            return original(cm, state)
        gates = []
        with patch.object(self.store, 'save', race), self.assertRaises(a.Conflict):
            a.gc_claim(self.store, who, lambda: gates.append('gate'), now=lambda: self.clock)
        self.assertEqual(gates, ['gate'])
        self.assertIsNone(self.state()['gc_holder'])
        self.assertEqual(self.state()['phase'], 'ADMITTED')

    def test_coordinator_cas_loses_to_gc_before_pause(self):
        who = self.add_gc()
        original = self.store.save
        raced = []
        def race(cm, state):
            if state['phase'] == 'PAUSE_INTENT' and not raced:
                raced.append(True)
                self.claim_gc(who)
            return original(cm, state)
        with patch.object(self.store, 'save', race), self.assertRaises(a.Conflict):
            self.coordinate()
        self.assertEqual(self.gl.puts, [])
        self.assertEqual(self.state()['gc_holder']['identity'], who)

    def test_worker_job_generation_namespace_and_bundle_bound(self):
        for field in ('namespace', 'uid', 'name'):
            with self.subTest(field=field):
                saved = self.api.jobs['worker-job']['metadata'][field]
                self.api.jobs['worker-job']['metadata'][field] = 'foreign'
                with self.assertRaises(a.Refuse):
                    a.scheduled(self.api, self.worker, 'hestia-ci-cache-retention')
                self.api.jobs['worker-job']['metadata'][field] = saved
        self.api.jobs['worker-job']['spec']['template']['spec']['volumes'][0]['configMap']['name'] += '-foreign'
        with self.assertRaises(a.Refuse):
            a.scheduled(self.api, self.worker, 'hestia-ci-cache-retention')

    def test_true_baseline_and_persistence_failure_zero_puts(self):
        self.gl.paused = True
        self.coordinate()
        self.assertEqual(self.gl.puts, [])
        self.gl.paused, self.api.fail_save = False, True
        with self.assertRaises(OSError):
            self.coordinate()
        self.assertEqual(self.gl.puts, [])

    def test_normal_claim_terminal_restore_exact_puts(self):
        self.coordinate()
        fence = a.WorkerFence(self.store, self.who, now=lambda: self.clock)
        fence.claim(sleep=self.fail)
        fence.check()
        self.finish('coord')
        self.recover()
        self.assertEqual(self.gl.puts, [{'paused': True}])
        self.finish('worker')
        self.recover()
        self.assertEqual(self.gl.puts, [{'paused': True}, {'paused': False}])
        self.assertEqual(self.state()['phase'], 'DONE')
        self.assertEqual(self.state()['operation']['outcome'], 'cleanup-succeeded')
        with self.assertRaises(a.Refuse):
            fence.check()

    def test_failed_cleanup_restores_but_outcome_stays_failed(self):
        self.coordinate()
        a.WorkerFence(self.store, self.who, now=lambda: self.clock).claim(sleep=self.fail)
        self.finish('coord', 'Failed')
        self.finish('worker', 'Failed')
        self.recover()
        self.assertFalse(self.gl.paused)
        self.assertEqual(self.state()['operation']['outcome'], 'cleanup-failed')

    def test_pause_ack_coordinator_crash_independent_recovery(self):
        def crash(_):
            raise RuntimeError('fixture coordinator crashed after durable pause ack')
        self.gl.pages['running'] = {'1': ([{'id': 8, 'status': 'running'}], {'X-Next-Page': ''})}
        with self.assertRaises(RuntimeError):
            a.coordinate(self.store, self.gl, self.me, now=lambda: self.clock, sleep=crash)
        self.assertEqual(self.state()['phase'], 'DRAINING')
        self.finish('coord', 'Failed')
        self.recover()
        self.assertFalse(self.gl.paused)
        self.assertEqual(self.state()['phase'], 'DONE')

    def test_unknown_pause_and_restore_latch_no_extra_put(self):
        self.gl.unknown = True
        with self.assertRaises(a.Refuse):
            self.coordinate()
        self.assertEqual(self.state()['phase'], 'ALERT')
        self.finish('coord')
        with self.assertRaises(a.Refuse):
            self.recover()
        self.assertEqual(len(self.gl.puts), 1)
        self.setUp()
        self.coordinate()
        self.finish('coord')
        self.clock = self.slot + 1801
        self.gl.unknown = True
        with self.assertRaises(a.Refuse):
            self.recover()
        self.assertEqual(self.state()['phase'], 'ALERT')
        with self.assertRaises(a.Refuse):
            self.recover()
        self.assertEqual(len(self.gl.puts), 2)

    def test_pagination_malformed_and_accepted_running_fail_closed(self):
        self.gl.pages = {'running': {'1': ([], {'X-Next-Page': '2'}),
                                    '2': ([{'id': 22, 'status': 'running'}], {'X-Next-Page': ''})}}
        self.assertFalse(a.drained(self.gl))
        for page in (([], {}), ([{'id': 22, 'status': 'mystery'}], {'X-Next-Page': ''}),
                     ([], {'X-Next-Page': '1'})):
            self.gl.pages = {'running': {'1': page}}
            with self.assertRaises(a.Refuse):
                self.coordinate()
            self.assertNotIn(self.state()['phase'], {'ADMITTED', 'CLAIMED'})
            self.setUp()

    def test_status_filtered_idle_and_all_nonterminal_busy(self):
        expected = ('created', 'waiting_for_resource', 'preparing', 'waiting_for_callback',
                    'pending', 'manual', 'scheduled', 'running', 'canceling')
        self.assertTrue(a.drained(self.gl))
        self.assertEqual(self.gl.queries, [(status, '1') for status in expected])
        for status in expected:
            with self.subTest(status=status):
                gl = FakeGitLab()
                gl.pages[status] = {'1': ([{'id': 8, 'status': status}], {'x-next-page': '2'})}
                self.assertFalse(a.drained(gl))
                self.assertEqual(gl.queries[-1], (status, '1'))  # Busy needs no next page.

    def test_filtered_pagination_refuses_ignored_filter_bad_ids_and_bounds(self):
        bad_rows = [[{'id': 1, 'status': status}] for status in ('success', 'failed', 'canceled', 'skipped', 'running')]
        bad_rows += [[{'id': value, 'status': 'created'}] for value in (True, 0, -1, '8')]
        bad_rows += [[{'id': 1, 'status': 'created'}] * 2, [{}], {}]
        for rows in bad_rows:
            with self.subTest(rows=rows):
                self.gl.pages = {'created': {'1': (rows, {'X-Next-Page': ''})}}
                with self.assertRaises(a.Refuse):
                    a.drained(self.gl)
        for headers in ({}, {'x-next-page': None}, {'x-next-page': '0'},
                        {'x-next-page': '-1'}, {'x-next-page': '01'}, {'x-next-page': '1'}):
            self.gl.pages = {'created': {'1': ([], headers)}}
            with self.subTest(headers=headers), self.assertRaises(a.Refuse):
                a.drained(self.gl)
        self.gl.pages = {'created': {str(i): ([], {'x-next-page': str(i + 1)}) for i in range(1, 101)}}
        with self.assertRaisesRegex(a.Refuse, 'unbounded/incomplete'):
            a.drained(self.gl)
        self.gl.pages['created']['100'] = ([], {'x-next-page': ''})
        self.assertTrue(a.drained(self.gl))

    def test_hestia_local_drain_matches_worker_positive_remote_exemption(self):
        job = copy.deepcopy(self.worker)
        job['metadata'].update(namespace='ci', uid='ordinary-job', name='ordinary-job',
                               labels={'ci.brmartin.co.uk/job': 'true'})
        for node in ('heracles', 'nyx', 'hestia', 'unknown', ''):
            for phase in ('Running', 'Pending', 'Unknown', 'Succeeded', 'Failed'):
                for terminating in (False, True):
                    with self.subTest(node=node, phase=phase, terminating=terminating):
                        job['spec']['nodeName'], job['status']['phase'] = node, phase
                        job['metadata']['deletionTimestamp'] = 'fixture' if terminating else None
                        expected = not terminating and (phase in {'Succeeded', 'Failed'} or
                                   phase in {'Running', 'Pending'} and node in {'heracles', 'nyx'})
                        self.assertEqual(a.ci_drained([job]), expected)
                        payload = {'metadata': {}, 'items': [self.worker, job]}
                        if expected:
                            self.assertTrue(r.pod_gate(payload, self.who['uid']))
                        else:
                            with self.assertRaises(r.Refuse):
                                r.pod_gate(payload, self.who['uid'])
        job['spec'].pop('nodeName')
        job['status']['phase'], job['metadata']['deletionTimestamp'] = 'Pending', None
        self.assertFalse(a.ci_drained([job]))
        job['metadata'].pop('labels')
        with self.assertRaises(a.Refuse):
            a.ci_drained([job])
        self.api.snapshot.append(job)
        with self.assertRaises(a.Refuse):
            a.snapshot_all(self.api)

    def test_claim_cas_one_winner_and_seal_wins(self):
        self.coordinate()
        cm1, st1 = self.store.read()
        cm2, st2 = self.store.read()
        st1['phase'], st1['operation']['claimed'] = 'CLAIMED', True
        self.store.save(cm1, st1)
        st2['phase'] = 'CLOSING'
        with self.assertRaises(a.Conflict):
            self.store.save(cm2, st2)
        self.assertTrue(self.state()['operation']['claimed'])
        self.setUp()
        self.coordinate()
        cm1, st1 = self.store.read()
        cm2, st2 = self.store.read()
        st1['phase'] = 'CLOSING'
        self.store.save(cm1, st1)
        st2['phase'], st2['operation']['claimed'] = 'CLAIMED', True
        with self.assertRaises(a.Conflict):
            self.store.save(cm2, st2)
        with self.assertRaises(a.Refuse):
            a.WorkerFence(self.store, self.who, now=lambda: self.clock).claim(sleep=self.fail)

    def test_claimed_alive_missing_failuretarget_not_retirement(self):
        self.coordinate()
        fence = a.WorkerFence(self.store, self.who, now=lambda: self.clock)
        fence.claim(sleep=self.fail)
        self.finish('coord')
        self.clock = self.slot + 1801
        for phase in ('Running', 'Pending', 'Unknown'):
            self.api.snapshot[1]['status'].update(phase=phase, conditions=[{'type': 'FailureTarget', 'status': 'True'}])
            self.recover()
            self.assertEqual(len(self.gl.puts), 1)
        self.api.snapshot.pop(1)
        self.recover()
        self.assertEqual(len(self.gl.puts), 1)
        with self.assertRaises(a.Refuse):
            fence.check()
        self.clock = self.slot + 2700
        with self.assertRaises(a.Refuse):
            self.recover()
        self.assertEqual(self.state()['phase'], 'ALERT')

    def test_unclaimed_pending_sealed_does_not_block_restore(self):
        self.coordinate()
        self.finish('coord')
        self.api.snapshot[1]['status']['phase'] = 'Pending'
        self.clock = self.slot + 1801
        self.recover()
        self.assertEqual(self.state()['phase'], 'DONE')
        self.assertFalse(self.gl.paused)

    def test_stale_heartbeat_expiry_manual_late_schedule_zero_puts(self):
        for kind in ('heartbeat', 'token', 'manual', 'late'):
            with self.subTest(kind=kind):
                self.setUp()
                if kind == 'heartbeat':
                    state = self.state()
                    state['heartbeat'] = self.clock - 151
                    self.save(state)
                elif kind == 'manual':
                    self.api.jobs['coord-job']['metadata']['annotations'] = {}
                elif kind == 'late':
                    self.clock += 100
                with patch.object(a, 'TOKEN_EXPIRY', self.clock if kind == 'token' else a.TOKEN_EXPIRY):
                    with self.assertRaises(a.Refuse):
                        self.coordinate()
                self.assertEqual(self.gl.puts, [])

    def test_strict_types_uid_corruption_and_stale_holder(self):
        self.coordinate()
        state = self.state()
        state['operation']['baseline'] = 'false'
        with self.assertRaises(a.Refuse):
            self.save(state)
        self.api.cm['metadata']['uid'] = 'replacement'
        with self.assertRaises(a.Refuse):
            self.store.read()
        self.setUp()
        self.coordinate()
        self.finish('coord')
        self.clock = self.slot + 1801
        self.recover()
        self.assertEqual(self.state()['phase'], 'DONE')
        self.clock = self.slot + 3600 + 10
        stamp = a.dt.datetime.fromtimestamp(self.slot + 3600, a.dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.api.jobs['coord-job']['metadata']['annotations']['batch.kubernetes.io/cronjob-scheduled-timestamp'] = stamp
        state = self.state()
        state['heartbeat'] = self.clock
        self.save(state)
        with self.assertRaises(a.Refuse):
            self.coordinate()  # Previous restoration holder still Running.
        self.assertEqual(len(self.gl.puts), 2)

    def test_stale_dead_holder_is_reaped_and_admission_proceeds(self):
        # A clean restore reaches DONE with a recorded restoration holder. If the
        # recovery Job TTLs/deletes its Pod before retirement, terminal() reports
        # a 404 as unretired and admission refuses forever. The independent
        # recovery loop must reap such a provably-gone holder and advance to
        # clean IDLE so the next admission cycle proceeds.
        self.coordinate()                    # ADMITTED (worker granted, unclaimed)
        self.finish('coord')
        self.clock = self.slot + 1801
        self.recover()                       # -> DONE, holder = recovery Pod
        self.assertEqual(self.state()['phase'], 'DONE')
        self.assertIsNotNone(self.state()['operation']['holder'])
        # Recovery Pod is provably gone (Job TTL'd/deleted after clean restore).
        self.api.snapshot = [p for p in self.api.snapshot if p['metadata']['name'] != 'recovery']
        self.recover()                       # reaps the absent holder -> clean IDLE
        state = self.state()
        self.assertEqual(state['phase'], 'IDLE')
        self.assertIsNone(state['operation'])
        # Admission now proceeds at the next hourly slot instead of refusing.
        self.clock = self.slot + 3600 + 10
        stamp = a.dt.datetime.fromtimestamp(self.slot + 3600, a.dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.api.jobs['coord-job']['metadata']['annotations'][
            'batch.kubernetes.io/cronjob-scheduled-timestamp'] = stamp
        self.hourly_worker_slot(self.slot + 3600)
        state = self.state()
        state['heartbeat'] = self.clock
        self.save(state)
        self.coordinate()                    # proceeds: no 'holder not retired' refusal
        self.assertEqual(self.state()['operation']['slot'], self.slot + 3600)

    def test_live_restoration_holder_is_not_reaped(self):
        # A holder that is still present and Running could still be live; it must
        # never be reaped, and admission must keep refusing until it retires.
        self.coordinate()
        self.finish('coord')
        self.clock = self.slot + 1801
        self.recover()                       # -> DONE, holder = recovery Pod (Running)
        self.assertEqual(self.state()['phase'], 'DONE')
        self.assertIsNotNone(self.state()['operation']['holder'])
        self.recover()                       # holder still present/Running: no reap
        self.assertEqual(self.state()['phase'], 'DONE')
        self.assertIsNotNone(self.state()['operation'])
        self.clock = self.slot + 3600 + 10
        stamp = a.dt.datetime.fromtimestamp(self.slot + 3600, a.dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.api.jobs['coord-job']['metadata']['annotations'][
            'batch.kubernetes.io/cronjob-scheduled-timestamp'] = stamp
        state = self.state()
        state['heartbeat'] = self.clock
        self.save(state)
        with self.assertRaisesRegex(a.Refuse, 'previous restoration holder not retired'):
            self.coordinate()

    def test_stale_holder_reap_is_gated_to_terminal_done_phase(self):
        # Reaping is gated on the terminal DONE phase: a gone holder never lets a
        # non-terminal operation skip its restore to clean IDLE, and a present
        # holder is never reaped even in DONE.
        snapshot = a.snapshot_all(self.api)
        base = {'schema': 1, 'runner': 2, 'uid': 'state-uid', 'policy': self.policy,
                'heartbeat': self.clock, 'phase': 'DONE', 'gc_holder': None,
                'operation': a.new_operation(self.slot, self.me, self.policy)}
        base['operation']['holder'] = self.rec
        base['operation']['write'], base['operation']['restored'] = 'none', True
        gone = [p for p in snapshot if p['metadata']['name'] != 'recovery']
        other_phases = ('PAUSE_INTENT', 'DRAINING', 'ADMITTED', 'CLAIMED', 'CLOSING', 'RESTORING')
        for phase in other_phases:
            probe = copy.deepcopy(base)
            probe['phase'] = phase
            self.assertFalse(a.reap_stale_holder(probe, gone))
            self.assertEqual(probe['phase'], phase)
            self.assertIsNotNone(probe['operation'])
        # Present (Running) holder in terminal DONE is not reaped.
        live = copy.deepcopy(base)
        self.assertFalse(a.reap_stale_holder(live, snapshot))
        self.assertEqual(live['phase'], 'DONE')
        # Absent holder in terminal DONE is reaped to clean IDLE.
        done = copy.deepcopy(base)
        self.assertTrue(a.reap_stale_holder(done, gone))
        self.assertEqual(done['phase'], 'IDLE')
        self.assertIsNone(done['operation'])


class AdmissionBootstrapTests(unittest.TestCase):
    def test_independent_recovery_entrypoint_exists(self):
        self.assertTrue((CI / 'maintenance-admission.py').is_file(),
                        'production independent admission/recovery is absent')


class RetentionFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='retention-test-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.builds, self.cache = self.base / 'builds', self.base / 'cache'
        self.builds.mkdir()
        self.cache.mkdir()
        self.roots = ((self.builds, 7), (self.cache, 30))
        self.now = 2_000_000_000

    def candidate(self, root, name, age):
        path = root / name
        (path / 'nested').mkdir(parents=True)
        file = path / 'nested/data'
        file.write_text(name)
        stamp = self.now - age * r.DAY
        os.utime(file, (stamp, stamp))
        return path

    def run_retention(self, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()) as output, \
                patch.object(r, 'WORKSPACE_ROOT', self.builds), \
                patch.object(r, 'UV_ROOT', self.cache / 'uv'), \
                patch.object(r, 'ROOTS', self.roots):
            r.retain(self.roots, now=self.now, used=kwargs.pop('used', lambda _: 50),
                     available=kwargs.pop('available', lambda _: r.COLD_RESERVE),
                     opened=kwargs.pop('opened', set), mounts=kwargs.pop('mounts', set),
                     **kwargs)
        return output.getvalue()

class RetentionTests(RetentionFixture):
    def test_no_tool_namespace_pinned_go_dirs_reclaimable_by_age(self):
        # The reclaimer pins nothing: every cache dir — including the Go GOPATH
        # that holds installed tools — is reclaimable by age, and jobs rebuild
        # what they need (CI `command -v <tool> || go install ...`, version-scoped
        # GOPATH). Always-required tools belong in the build image, not here.
        tool = self.candidate(self.cache, 'go-go1.26.11', 40)
        build = self.candidate(self.cache, 'go-build-go1.26.11', 40)
        mod = self.candidate(self.cache, 'gomod', 40)
        self.run_retention(execute=True, used=lambda _: 50)
        self.assertFalse(tool.exists(), 'go-go GOPATH is a reclaimable cache')
        self.assertFalse(build.exists(), 'go build cache is reclaimable')
        self.assertFalse(mod.exists(), 'go module cache is reclaimable')

    def test_age_uses_newest_descendant_file_not_directory(self):
        stale = self.candidate(self.builds, 'stale', 8)
        fresh = self.candidate(self.cache, 'fresh', 40)
        new = fresh / 'nested/new'
        new.write_text('new')
        os.utime(new, (self.now, self.now))
        for path in (fresh, fresh / 'nested'):
            os.utime(path, (1, 1))
        self.run_retention(execute=True)
        self.assertFalse(stale.exists())  # Newly touched parent does not save old files.
        self.assertTrue(fresh.exists())   # Old parent does not expire a fresh descendant.
        self.assertTrue(self.builds.is_dir())
        self.assertTrue(self.cache.is_dir())

    def test_cache_30_day_boundary(self):
        old = self.candidate(self.cache, 'old', 30)
        fresh = self.candidate(self.cache, 'fresh', 29)
        owner = self.cache.stat().st_uid, self.cache.stat().st_gid
        self.run_retention(execute=True)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertEqual(owner, (self.cache.stat().st_uid, self.cache.stat().st_gid))

    def test_pressure_workspace_then_oldest_cache_until_65(self):
        work = self.candidate(self.builds, 'workspace', 1)
        old = self.candidate(self.cache, 'old', 2)
        new = self.candidate(self.cache, 'new', 1)
        def used(_):
            return 65 + 5 * int(work.exists()) + 5 * int(old.exists())
        self.run_retention(execute=True, used=used)
        self.assertFalse(work.exists())
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    def test_at_67_triggers_pressure_cleanup_to_65(self):
        path = self.candidate(self.builds, 'young', 1)
        self.run_retention(execute=True, used=lambda _: 65 + 2 * path.exists())
        self.assertFalse(path.exists())

    def test_under_67_preserves_young_data(self):
        path = self.candidate(self.builds, 'young', 1)
        self.run_retention(execute=True, used=lambda _: 66.99)
        self.assertTrue(path.exists())

    def test_age_cleanup_precedes_capacity_backstop(self):
        old = self.candidate(self.cache, 'aged', 40)
        young = self.candidate(self.builds, 'young', 1)
        self.run_retention(execute=True, used=lambda _: 66 + 10 * old.exists())
        self.assertFalse(old.exists())
        self.assertTrue(young.exists())

    def test_dry_run_never_mutates(self):
        path = self.candidate(self.cache, 'old', 40)
        output = self.run_retention(execute=False, used=lambda _: 80)
        self.assertIn('WOULD DELETE', output)
        self.assertTrue(path.exists())

    def test_idle_workspace_unlinks_nested_symlink_only(self):
        outside = self.base / 'outside'
        outside.mkdir()
        sentinel = outside / 'sentinel'
        sentinel.write_text('preserve outside data')
        before = sentinel.stat()
        path = self.candidate(self.builds, 'old-workspace', 8)
        link = path / 'nested/link'
        link.symlink_to(outside, target_is_directory=True)
        stamp = self.now - 8 * r.DAY
        os.utime(link, (stamp, stamp), follow_symlinks=False)
        self.run_retention(execute=True)
        self.assertFalse(path.exists())
        self.assertFalse(link.is_symlink())
        self.assertEqual(sentinel.read_text(), 'preserve outside data')
        self.assertEqual(sentinel.stat(), before)

    def test_workspace_link_forms_never_open_or_follow_targets(self):
        outside = self.base / 'outside'
        outside.mkdir()
        sentinel = outside / 'sentinel'
        sentinel.write_text('preserve')
        target_before = sentinel.stat(), outside.stat()
        for form in ('absolute-file', 'relative-file', 'directory', 'dangling', 'cycle'):
            with self.subTest(form=form):
                path = self.candidate(self.builds, form, 8)
                link = path / 'nested/link'
                target = {'absolute-file': sentinel, 'relative-file': '../../../outside/sentinel',
                          'directory': outside, 'dangling': 'missing', 'cycle': 'link'}[form]
                link.symlink_to(target)
                stamp = self.now - 8 * r.DAY
                os.utime(link, (stamp, stamp), follow_symlinks=False)
                original_open, original_stat = r.os.open, r.os.stat
                def no_link_open(name, flags, *args, **kwargs):
                    self.assertNotEqual(str(name), 'link', 'symlink leaf was opened')
                    return original_open(name, flags, *args, **kwargs)
                def no_link_follow(name, *args, **kwargs):
                    if str(name) == 'link':
                        self.assertIs(kwargs.get('follow_symlinks'), False)
                    return original_stat(name, *args, **kwargs)
                with patch.object(r.os, 'open', no_link_open), \
                        patch.object(r.os, 'stat', no_link_follow):
                    self.run_retention(execute=True)
                self.assertFalse(path.exists())
                self.assertEqual((sentinel.stat(), outside.stat()), target_before)
        self.assertEqual(sentinel.read_text(), 'preserve')

    def test_workspace_link_own_freshness_and_default_helper_veto(self):
        path = self.candidate(self.builds, 'fresh-link', 8)
        link = path / 'nested/link'
        link.symlink_to('missing')
        os.utime(link, (self.now, self.now), follow_symlinks=False)
        self.run_retention(execute=True)
        self.assertTrue(link.is_symlink())
        device = path.stat().st_dev
        with self.assertRaises(r.Refuse):
            r.snapshot(path, device)
        generic = path / 'generic'
        generic.mkdir()
        (generic / 'link').symlink_to('missing')
        with self.assertRaises(r.Refuse):
            r.remove_tree(generic, device, set(), set(), r.identity(generic.stat()))
        (generic / 'link').unlink()
        generic.rmdir()
        # A backdated link mtime cannot hide a recent link creation/change.
        self.now = link.lstat().st_ctime + r.DAY
        old = self.now - 8 * r.DAY
        os.utime(path / 'nested/data', (old, old))
        os.utime(link, (old, old), follow_symlinks=False)
        _, latest = r.snapshot(path, device, workspace=True)
        self.assertEqual(latest, link.lstat().st_ctime)
        self.run_retention(execute=True)
        self.assertTrue(link.is_symlink())

    def test_workspace_root_candidate_and_cache_links_remain_protected(self):
        outside = self.base / 'outside'
        outside.mkdir()
        alias = self.base / 'root-alias'
        alias.symlink_to(self.builds, target_is_directory=True)
        with self.assertRaises(r.Refuse):
            r.retain(((alias, 7),), opened=set, mounts=set)
        candidate_alias = self.builds / 'alias'
        candidate_alias.symlink_to(outside, target_is_directory=True)
        for workspace in (False, True):
            with self.subTest(workspace=workspace), self.assertRaises(r.Refuse):
                r.snapshot(candidate_alias, self.builds.stat().st_dev, workspace=workspace)
            with self.subTest(workspace=workspace), self.assertRaises(r.Refuse):
                r.remove_tree(candidate_alias, self.builds.stat().st_dev, set(), set(),
                              r.identity(candidate_alias.lstat()), workspace=workspace)
        cached = self.candidate(self.cache, 'cache-link', 40)
        (cached / 'nested/link').symlink_to(outside)
        # Permission follows the fixed workspace identity, not age or input order.
        self.roots = ((self.cache, 7), (self.builds, 30))
        output = self.run_retention(execute=True)
        self.assertIn('PROTECTED', output)
        self.assertTrue(cached.exists())
        self.assertTrue(candidate_alias.is_symlink())
        self.assertTrue(outside.is_dir())

    def test_workspace_link_changes_between_proofs_refuse(self):
        for change in ('retarget', 'replace-directory', 'replace-candidate'):
            with self.subTest(change=change):
                path = self.candidate(self.builds, change, 8)
                link = path / 'nested/link'
                link.symlink_to('missing')
                old = self.now - 8 * r.DAY
                os.utime(link, (old, old), follow_symlinks=False)
                def gate():
                    if change == 'replace-candidate':
                        path.rename(path.with_name('moved'))
                        path.mkdir()
                    elif change == 'replace-directory':
                        (path / 'nested').rename(path / 'saved')
                        (path / 'nested').symlink_to(self.base)
                    else:
                        link.unlink()
                        link.symlink_to('different-missing')
                        os.utime(link, (old, old), follow_symlinks=False)
                with self.assertRaisesRegex(r.Refuse, 'changed/open/mounted'):
                    self.run_retention(execute=True, gate=gate)
                self.assertTrue(path.is_dir())
                # Each race gets its own workspace pair; no prior residual is consumed.
                self.builds = self.base / (change + '-next-builds')
                self.cache = self.base / (change + '-next-cache')
                self.builds.mkdir()
                self.cache.mkdir()
                self.roots = ((self.builds, 7), (self.cache, 30))

    def test_workspace_link_safety_fences_and_rechecks(self):
        path = self.candidate(self.builds, 'guarded', 8)
        link = path / 'nested/link'
        link.symlink_to('missing')
        old = self.now - 8 * r.DAY
        os.utime(link, (old, old), follow_symlinks=False)
        link_id = r.identity(link.lstat())
        for evidence in ('opened', 'mounts'):
            for pass_number in (1, 2):
                with self.subTest(evidence=evidence, pass_number=pass_number):
                    calls = 0
                    def scan():
                        nonlocal calls
                        calls += 1
                        return {link_id} if calls >= pass_number else set()
                    if pass_number == 1:
                        output = self.run_retention(execute=True, **{evidence: scan})
                        self.assertIn('PROTECTED', output)
                    else:
                        with self.assertRaisesRegex(r.Refuse, 'changed/open/mounted'):
                            self.run_retention(execute=True, **{evidence: scan})
                    self.assertTrue(link.is_symlink())
        with self.assertRaises(r.Refuse):
            r.snapshot(path, path.stat().st_dev ^ 1, workspace=True)
        original_stat = r.os.stat
        def other_device(name, *args, **kwargs):
            st = original_stat(name, *args, **kwargs)
            if str(name) == 'link':
                return SimpleNamespace(st_dev=st.st_dev ^ 1, st_ino=st.st_ino,
                                       st_mode=st.st_mode)
            return st
        with patch.object(r.os, 'stat', other_device):
            self.assertIn('PROTECTED', self.run_retention(execute=True))
        self.assertTrue(link.is_symlink())
        def denied_gate():
            raise r.Refuse('fixture API refusal')
        with self.assertRaisesRegex(r.Refuse, 'API refusal'):
            self.run_retention(execute=True, gate=denied_gate)
        self.assertTrue((path / 'nested/data').is_file())
        special = path / 'nested/special'
        os.mkfifo(special)
        self.assertIn('PROTECTED', self.run_retention(execute=True))
        self.assertTrue(link.is_symlink())
        with self.assertRaisesRegex(r.Refuse, 'cannot reach 65%'):
            self.run_retention(execute=True, used=lambda _: 80)

    def test_workspace_link_and_directory_replacement_during_deletion_refuse(self):
        outside = self.base / 'outside'
        outside.mkdir()
        sentinel = outside / 'sentinel'
        sentinel.write_text('preserve')
        for race in ('link', 'directory'):
            with self.subTest(race=race):
                path = self.candidate(self.builds, race + '-workspace', 8)
                link = path / 'nested/link'
                link.symlink_to(outside)
                proof, _ = r.snapshot(path, path.stat().st_dev, workspace=True)
                original = r.os.stat
                changed = False
                def metadata(name, *args, **kwargs):
                    nonlocal changed
                    st = original(name, *args, **kwargs)
                    if not changed and str(name) == ('link' if race == 'link' else 'nested'):
                        changed = True
                        if race == 'link':
                            link.unlink()
                            link.symlink_to('different-missing')
                        else:
                            (path / 'nested').rename(path / 'saved')
                            (path / 'nested').symlink_to(outside)
                    return st
                with patch.object(r.os, 'stat', metadata), self.assertRaises((r.Refuse, OSError)):
                    r.remove_tree(path, path.stat().st_dev, set(), set(), proof[1], workspace=True)
                self.assertTrue(changed)
                self.assertTrue(path.exists())
                self.assertEqual(sentinel.read_text(), 'preserve')

    def test_symlink_and_image_store_rejected_without_following(self):
        outside = self.base / 'outside'
        outside.mkdir()
        target = self.candidate(self.cache, 'unsafe', 40)
        (target / 'link').symlink_to(outside, target_is_directory=True)
        (self.cache / 'alias').symlink_to(outside, target_is_directory=True)
        store = self.candidate(self.cache, 'storage', 40)
        safe = self.candidate(self.cache, 'safe', 40)
        output = self.run_retention(execute=True)
        self.assertIn('PROTECTED', output)
        self.assertTrue(outside.exists())
        self.assertTrue(target.exists())
        self.assertTrue(store.exists())
        self.assertFalse(safe.exists())

    def test_cross_device_and_same_device_mount_rejected(self):
        path = self.candidate(self.cache, 'mounted', 40)
        with self.assertRaises(r.Refuse):
            r.snapshot(path, path.stat().st_dev + 1)
        self.run_retention(execute=True, mounts=lambda: {r.identity((path / 'nested').stat())})
        self.assertTrue(path.exists())

    def test_open_file_path_alias_and_cwd_inode_protection(self):
        path = self.candidate(self.cache, 'busy', 40)
        alias = self.base / 'different-path'
        os.link(path / 'nested/data', alias)
        proc = self.base / 'proc'
        proc.mkdir()
        (proc / str(os.getpid())).symlink_to('/proc/self', target_is_directory=True)
        with alias.open():
            self.run_retention(execute=True, opened=lambda: r.open_ids(proc))
        self.assertTrue(path.exists())
        previous = Path.cwd()
        try:
            os.chdir(path / 'nested')
            self.assertIn(r.identity(Path.cwd().stat()), r.open_ids(proc))
        finally:
            os.chdir(previous)

    def fd_owner(self, pid='21610', targets=()):
        proc = self.base / 'proc'
        owner = proc / pid
        fd = owner / 'fd'
        fd.mkdir(parents=True, exist_ok=True)
        (owner / 'cwd').mkdir(exist_ok=True)
        references = []
        for name, target in targets:
            reference = fd / name
            reference.symlink_to(target)
            references.append(reference)
        return proc, references

    def test_transient_fd_permission_error_retries_then_succeeds(self):
        # A live process (e.g. qbittorrent-nox) churns its fd table: one fd
        # readlink transiently EACCES even for a root reader. One retry resolves.
        path = self.candidate(self.cache, 'busy', 40)
        opened_file = path / 'nested/data'
        proc, references = self.fd_owner(targets=[('25', opened_file)])
        reference = references[0]
        original = Path.stat
        calls = []
        def flaky(p, *args, **kwargs):
            if p == reference:
                calls.append(p)
                if len(calls) == 1:
                    raise PermissionError('transient fd churn')
            return original(p, *args, **kwargs)
        with patch.object(Path, 'stat', flaky), patch.object(r.time, "sleep", lambda _seconds: None):
            ids = r.open_ids(proc)
        self.assertEqual(calls, [reference, reference])
        self.assertIn(r.identity(opened_file.stat()), ids)

    def test_persistent_fd_permission_error_still_aborts(self):
        # Preserve the safety fence: an fd still unreadable after all bounded
        # retries must still abort the whole scan (an incomplete scan is unsafe).
        proc, references = self.fd_owner(targets=[('25', self.cache / 'plain')])
        (self.cache / 'plain').write_text('x')
        reference = references[0]
        original = Path.stat
        def denied(p, *args, **kwargs):
            if p == reference:
                raise PermissionError('persistent fd churn')
            return original(p, *args, **kwargs)
        with patch.object(Path, 'stat', denied), patch.object(r.time, "sleep", lambda _seconds: None):
            with self.assertRaises(PermissionError):
                r.open_ids(proc)

    def test_persistent_fd_eacces_outside_roots_is_skipped(self):
        # A fd whose stat() persistently EACCES but whose readlink target is
        # provably outside every cleanup root cannot be a cache file (e.g. a
        # torrent client's /data fd). The scan must skip it, not abort.
        outside = self.base / 'data' / 'deleted.mkv'
        proc, references = self.fd_owner(targets=[('25', outside)])
        reference = references[0]
        original = Path.stat
        def denied(p, *args, **kwargs):
            if p == reference:
                raise PermissionError('persistent fd EACCES')
            return original(p, *args, **kwargs)
        with patch.object(Path, 'stat', denied), patch.object(r.time, "sleep", lambda _seconds: None):
            ids = r.open_ids(proc, roots=(self.cache,))
        self.assertIsInstance(ids, set)  # completed without abort

    def test_persistent_fd_eacces_inside_roots_still_aborts(self):
        # Safety fence preserved: an unreadable fd whose target IS under a cleanup
        # root could be an in-use cache file, so the scan must still abort.
        inside = self.cache / 'busyfile'
        inside.write_text('x')
        proc, references = self.fd_owner(targets=[('25', inside)])
        reference = references[0]
        original = Path.stat
        def denied(p, *args, **kwargs):
            if p == reference:
                raise PermissionError('persistent fd EACCES')
            return original(p, *args, **kwargs)
        with patch.object(Path, 'stat', denied), patch.object(r.time, "sleep", lambda _seconds: None):
            with self.assertRaises(PermissionError):
                r.open_ids(proc, roots=(self.cache,))

    def mount_owner(self, pid='self', mountpoint='/', device=None):
        proc = self.base / 'proc'
        owner = proc / pid
        (owner / 'ns').mkdir(parents=True, exist_ok=True)
        (owner / 'ns/mnt').touch()
        if not (owner / 'root').exists():
            (owner / 'root').symlink_to(self.base, target_is_directory=True)
        device = self.cache.stat().st_dev if device is None else device
        record = (f'1 0 {os.major(device)}:{os.minor(device)} / {mountpoint} '
                  'rw - xfs fixture rw\n')
        (owner / 'mountinfo').write_text(record)
        return proc, owner

    def test_unrelated_inaccessible_mount_is_not_statted(self):
        proc, owner = self.mount_owner(mountpoint='/unrelated',
                                      device=self.cache.stat().st_dev ^ 1)
        unrelated = owner / 'root/unrelated'
        original = Path.stat
        touched = []
        def metadata(path, *args, **kwargs):
            if path == unrelated:
                touched.append(path)
                raise PermissionError('fixture unrelated filesystem')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'stat', metadata):
            try:
                mounted = r.mount_ids(self.cache.stat().st_dev, proc)
            except PermissionError as error:
                self.fail(f'provably unrelated mount root was accessed: {error}')
        self.assertEqual(mounted, set())
        self.assertEqual(touched, [])

    def test_unrelated_nsfs_opaque_root_is_not_resolved(self):
        proc, owner = self.mount_owner(mountpoint='/run/netns/fixture',
                                      device=os.makedev(0, 5))
        # Linux fs/namespace.c show_mountinfo() uses seq_dentry(); nsfs's
        # fs/nsfs.c ns_dname() emits an opaque namespace object, not a path.
        (owner / 'mountinfo').write_text(
            '1 0 0:5 net:[4026532000] /run/netns/fixture rw - nsfs nsfs rw\n')
        original = Path.stat
        def metadata(path, *args, **kwargs):
            if path == owner / 'root' or owner / 'root' in path.parents:
                self.fail(f'unrelated nsfs mount was resolved: {path}')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'stat', metadata):
            self.assertEqual(r.mount_ids(os.makedev(8, 1), proc), set())

    def test_mountinfo_alias_resolves_to_inode_in_other_namespace(self):
        path = self.candidate(self.cache, 'mounted', 40)
        proc = self.base / 'proc'
        for pid in ('self', '1', '123'):
            self.mount_owner(pid, '/alias\\040mount' if pid == '123' else '/')
        (self.base / 'alias mount').symlink_to(path / 'nested', target_is_directory=True)
        self.assertIn(r.identity((path / 'nested').stat()), r.mount_ids(self.cache.stat().st_dev, proc))
        self.run_retention(execute=True, mounts=lambda: r.mount_ids(self.cache.stat().st_dev, proc))
        self.assertTrue(path.exists())

    def test_relevant_mount_access_and_metadata_fail_closed(self):
        self.mount_owner()
        proc, owner = self.mount_owner('123', mountpoint='/relevant')
        target = owner / 'root/relevant'
        original_stat, original_read = Path.stat, Path.read_text
        for denied in (target, owner / 'ns/mnt', owner / 'mountinfo'):
            with self.subTest(denied=denied):
                def metadata(path, *args, **kwargs):
                    if path == denied:
                        raise PermissionError('fixture relevant metadata')
                    return original_stat(path, *args, **kwargs)
                def read(path, *args, **kwargs):
                    if path == denied:
                        raise PermissionError('fixture mountinfo')
                    return original_read(path, *args, **kwargs)
                with patch.object(Path, 'stat', metadata), patch.object(Path, 'read_text', read):
                    with self.assertRaises(PermissionError):
                        r.mount_ids(self.cache.stat().st_dev, proc)
        # A missing relevant mount with a still-live namespace is not an exit race.
        with self.assertRaises(FileNotFoundError):
            r.mount_ids(self.cache.stat().st_dev, proc)

    def test_malformed_mountinfo_refuses_even_for_unrelated_device(self):
        proc, owner = self.mount_owner(device=self.cache.stat().st_dev ^ 1)
        valid = (owner / 'mountinfo').read_text()
        valid_device = valid.split()[2]
        malformed = ['', '1 0 0:1 / /', valid.replace(' - ', ' '),
                     valid.replace(' - ', ' - - '), valid + valid,
                     valid.replace(' / / ', ' / relative '),
                     valid.replace(' / / ', ' / /bad\\999 '),
                     valid.replace(' / / ', ' / /../escape ')]
        for device in ('unknown', '0', '0:1:2', '-1:2', '0:-1', '+0:1',
                       '00:1', '0:01', '０:1', '0:999999999999999999999'):
            malformed.append(valid.replace(valid_device, device, 1))
        for record in malformed:
            with self.subTest(record=record):
                (owner / 'mountinfo').write_text(record)
                with self.assertRaises(r.Refuse):
                    r.mount_ids(self.cache.stat().st_dev, proc)
        # Root path grammar is required on the cleanup device, not universally:
        # nsfs supplies opaque roots through the kernel's dentry-name callback.
        proc, owner = self.mount_owner()
        valid = (owner / 'mountinfo').read_text()
        for root in ('relative', r'/bad\999', '/../escape'):
            with self.subTest(root=root):
                (owner / 'mountinfo').write_text(valid.replace(' / / ', f' {root} / '))
                with self.assertRaises(r.Refuse):
                    r.mount_ids(self.cache.stat().st_dev, proc)

    def test_exited_process_mount_scan_races(self):
        proc, _ = self.mount_owner()
        _, owner = self.mount_owner('123')
        original_read, original_stat = Path.read_text, Path.stat
        expected = {r.identity(self.base.stat())}
        for phase in ('namespace', 'mountinfo', 'root'):
            with self.subTest(phase=phase):
                # Model a vanished process namespace, including ENOENT after read.
                def metadata(path, *args, **kwargs):
                    if path == owner / 'ns/mnt' and phase == 'namespace':
                        path.unlink()
                        raise FileNotFoundError('fixture exited namespace')
                    if path == owner / 'root' and phase == 'root':
                        (owner / 'ns/mnt').unlink()
                        raise ProcessLookupError('fixture exited process')
                    return original_stat(path, *args, **kwargs)
                def read(path, *args, **kwargs):
                    if path == owner / 'mountinfo' and phase == 'mountinfo':
                        (owner / 'ns/mnt').unlink()
                        raise FileNotFoundError('fixture exited process')
                    return original_read(path, *args, **kwargs)
                with patch.object(Path, 'stat', metadata), patch.object(Path, 'read_text', read):
                    self.assertEqual(r.mount_ids(self.cache.stat().st_dev, proc), expected)
                (owner / 'ns/mnt').touch()

    def test_default_scanner_uses_validated_fixture_filesystem(self):
        path = self.candidate(self.cache, 'old', 40)
        calls = []
        def scanner(device):
            calls.append(device)
            return set()
        with patch.object(r, 'mount_ids', scanner):
            self.run_retention(execute=True, mounts=None)
        self.assertEqual(calls, [self.cache.stat().st_dev] * 2)
        self.assertFalse(path.exists())
        (self.base / 'root-alias').symlink_to(self.cache, target_is_directory=True)
        with patch.object(r, 'mount_ids', self.fail), self.assertRaises(r.Refuse):
            r.retain(((self.base / 'root-alias', 30),), opened=set)
        original = Path.lstat
        def other_device(path, *args, **kwargs):
            st = original(path, *args, **kwargs)
            if path == self.cache:
                return SimpleNamespace(st_mode=st.st_mode, st_dev=st.st_dev ^ 1)
            return st
        with patch.object(Path, 'lstat', other_device), patch.object(r, 'mount_ids', self.fail):
            with self.assertRaisesRegex(r.Refuse, 'share the same filesystem'):
                self.run_retention(mounts=None)
        path = self.candidate(self.cache, 'replaced-root', 40)
        def gate():
            changed.start()
        changed = patch.object(Path, 'lstat', other_device)
        self.addCleanup(changed.stop)
        with self.assertRaisesRegex(r.Refuse, 'root filesystem changed'):
            self.run_retention(execute=True, gate=gate)
        changed.stop()
        self.assertTrue(path.exists())

    def test_incomplete_proc_scan_and_unreachable_target_fail_closed(self):
        path = self.candidate(self.cache, 'busy', 40)
        def denied():
            raise PermissionError('fixture unreadable proc')
        with self.assertRaises(PermissionError):
            self.run_retention(execute=True, opened=denied)
        with self.assertRaisesRegex(r.Refuse, 'cannot reach 65%'):
            self.run_retention(execute=True, used=lambda _: 80,
                               opened=lambda: {r.identity(path.stat())})
        self.assertTrue(path.exists())

    def test_recheck_before_delete_and_gate(self):
        path = self.candidate(self.cache, 'old', 40)
        calls = []
        def gate():
            calls.append(True)
            (path / 'new').write_text('race')
        with self.assertRaisesRegex(r.Refuse, 'changed/open/mounted'):
            self.run_retention(execute=True, gate=gate)
        self.assertEqual(calls, [True])
        self.assertTrue((path / 'nested/data').exists())

    def test_hardlinks_within_and_across_candidates(self):
        for cross_candidate in (False, True):
            with self.subTest(cross_candidate=cross_candidate):
                first = self.candidate(self.builds, 'first', 40)
                second = self.candidate(self.cache, 'second', 40)
                target = second / 'nested/link' if cross_candidate else first / 'nested/link'
                os.link(first / 'nested/data', target)
                self.run_retention(execute=True)
                self.assertFalse(first.exists())
                self.assertFalse(second.exists())

    def test_hardlink_mutations_still_rejected(self):
        for change in ('content', 'mtime', 'mode', 'inode'):
            with self.subTest(change=change):
                path = self.candidate(self.cache, change, 40)
                file = path / 'nested/data'
                os.link(file, path / 'nested/link')
                def gate():
                    if change == 'content':
                        file.write_text('changed content')
                    elif change == 'mtime':
                        os.utime(file, (self.now, self.now))
                    elif change == 'mode':
                        file.chmod(0o400)
                    else:
                        file.unlink()
                        file.write_text(change)
                with self.assertRaisesRegex(r.Refuse, 'changed/open/mounted'):
                    self.run_retention(execute=True, gate=gate)
                self.assertTrue(file.exists())
                # Do not let earlier subtests become candidates in the next one.
                for child in (path / 'nested').iterdir():
                    child.unlink()
                (path / 'nested').rmdir()
                path.rmdir()

    def test_proc_evidence_once_per_pass_and_rechecked(self):
        path = self.candidate(self.cache, 'old', 40)
        calls = {'open': 0, 'mount': 0}
        def opened():
            calls['open'] += 1
            return {r.identity((path / 'nested/data').stat())} if calls['open'] == 2 else set()
        def mounted():
            calls['mount'] += 1
            return set()
        with self.assertRaisesRegex(r.Refuse, 'changed/open/mounted'):
            self.run_retention(execute=True, opened=opened, mounts=mounted)
        self.assertEqual(calls, {'open': 2, 'mount': 2})
        self.assertTrue(path.exists())

    def test_streaming_synthetic_metadata_memory_and_order(self):
        # Fixed directory width, increasing total entries; no real bulk files or
        # recording mocks (their call history would itself grow with the tree).
        def measure(branches, reverse=False):
            visits = 0
            def metadata(name, *, dir_fd, follow_symlinks=False):
                nonlocal visits
                visits += 1
                parts = (*dir_fd, name)
                directory = len(parts) < 3
                inode = 1 if len(parts) == 1 else 2 + int(parts[1][1:]) * 513
                if not directory:
                    inode += 1 + int(parts[2][1:])
                return SimpleNamespace(st_dev=1, st_ino=inode, st_uid=0, st_gid=0,
                    st_mode=(stat.S_IFDIR if directory else stat.S_IFREG) | 0o700,
                    st_size=1, st_mtime=1 if directory else 2,
                    st_mtime_ns=1 if directory else 2, st_ctime_ns=3)
            def names(fd):
                result = ([f'd{i:04}' for i in range(branches)] if len(fd) == 1
                          else [f'f{i:04}' for i in range(512)])
                return result[::-1] if reverse else result
            with patch.object(r.os, 'open', lambda name, flags, *, dir_fd=None:
                              () if dir_fd is None else (*dir_fd, name)), \
                 patch.object(r.os, 'close', lambda fd: None), \
                 patch.object(r.os, 'stat', metadata), \
                 patch.object(r.os, 'fstat', lambda fd: metadata(fd[-1], dir_fd=fd[:-1])), \
                 patch.object(r.os, 'listdir', names):
                tracemalloc.start()
                try:
                    proof, latest = r.snapshot(Path('/synthetic/tree'), 1)
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
            self.assertEqual(visits, 2 * (branches + 1) + branches * 512)
            self.assertEqual(latest, 2)
            self.assertEqual(len(proof[0]), 32)
            return proof, peak
        _, small = measure(8)
        proof, large = measure(128)
        reordered, _ = measure(128, reverse=True)
        self.assertEqual(proof, reordered)
        self.assertLess(large, small + 512 * 1024)
        self.assertLess(large, 2 * 1024 * 1024)
        print(f'streaming metadata peak bytes: 4096 files={small}, 65536 files={large}')

    def test_deletion_refuses_late_symlink_and_root_replacement(self):
        outside = self.base / 'outside'
        outside.write_text('preserve')
        for race in ('symlink', 'root'):
            path = self.candidate(self.cache, race, 40)
            proof, _ = r.snapshot(path, path.stat().st_dev)
            if race == 'symlink':
                (path / 'nested/data').unlink()
                (path / 'nested/data').symlink_to(outside)
            else:
                path.rename(path.with_name('moved'))
                path.mkdir()
            with self.assertRaises(r.Refuse):
                r.remove_tree(path, path.stat().st_dev, set(), set(), proof[1])
            self.assertEqual(outside.read_text(), 'preserve')


class UVTests(RetentionFixture):
    def uv(self, links=False):
        root = self.cache / 'uv'
        (root / 'archive-v0').mkdir(parents=True)
        (root / 'CACHEDIR.TAG').write_bytes(r.CACHE_TAG + b'\n')
        (root / '.lock').touch()
        payload = root / 'archive-v0/data'
        payload.write_text('cache')
        os.utime(payload, (1, 1))
        if links:
            (root / 'archive-v0/link').symlink_to(self.base / 'outside')
        return root

    def test_vendor_cache_buckets_and_retained_tool_directories(self):
        root = self.uv()
        buckets = ('archive-v0', 'builds-v0', 'environments-v2', 'interpreter-v4',
                   'sdists-v9', 'simple-v21', 'wheels-v6', 'python-v0', 'binaries-v0',
                   'osv-v0', 'flat-index-v2', 'git-v0', 'wheels-v5')
        with patch.object(r, 'UV_ROOT', root), patch.object(r, 'ROOTS', self.roots):
            for bucket in buckets:
                (root / bucket).mkdir(exist_ok=True)
            self.assertTrue(r.uv_proof(root, root.stat().st_dev, set(), set()))
            for name in ('tools', 'python', 'bun', 'cargo', 'unknown-v0', 'tools-v0'):
                with self.subTest(name=name):
                    (root / name).mkdir()
                    with self.assertRaisesRegex(r.Refuse, 'cache-only role'):
                        r.uv_proof(root, root.stat().st_dev, set(), set())
                    (root / name).rmdir()
            (root / 'git-v1').symlink_to(root / 'git-v0')
            with self.assertRaisesRegex(r.Refuse, 'cache-only role'):
                r.uv_proof(root, root.stat().st_dev, set(), set())
            (root / 'git-v1').unlink()
            os.mkfifo(root / 'python-v1')
            with self.assertRaisesRegex(r.Refuse, 'cache-only role'):
                r.uv_proof(root, root.stat().st_dev, set(), set())

    def test_uv_exclusion_age_pressure_and_skip_cases(self):
        root = self.uv()
        with patch.object(r, 'qualify_uv', self.fail), patch.object(r, 'owned_uv', self.fail):
            self.run_retention(execute=True)
            self.run_retention(execute=True, used=lambda _: 66.99)
            self.run_retention(execute=False, used=lambda _: 80)
            old = self.candidate(self.builds, 'aged', 8)
            self.run_retention(execute=True, used=lambda _: 65 + 15 * old.exists())
        self.assertTrue((root / 'archive-v0/data').exists())
        with patch.object(r, 'qualify_uv', return_value=None), \
                patch.object(r, 'remove_tree', self.fail), \
                patch.object(r, 'owned_uv', return_value=(0, b'')) as native:
            with self.assertRaisesRegex(r.Refuse, 'cannot reach 65%'):
                self.run_retention(execute=True, used=lambda _: 80)
            native.assert_called_once()

    def test_native_argv_success_and_tool_namespaces_reclaimed(self):
        root = self.uv(links=True)
        aged = [self.candidate(self.cache, name, 40) for name in
                ('bun', 'cargo', 'tools', 'python')]
        def native(argv):
            self.assertEqual(argv, ['/usr/local/bin/uv', '--no-config', '--offline',
                                   '--no-python-downloads', 'cache', 'clean', '--cache-dir', str(root)])
            (root / 'archive-v0/data').unlink()  # Only the fake owner mutates UV.
            return 0, b''
        with patch.object(r, 'qualify_uv', return_value=None), patch.object(r, 'owned_uv', native):
            self.run_retention(execute=True, used=lambda _: 80 if (root / 'archive-v0/data').exists() else 65)
        # No namespace is pinned: aged tool/runtime dirs are reclaimed like any
        # other cache entry...
        self.assertTrue(all(not (p / 'nested/data').exists() for p in aged))
        # ...and the native UV clean still removes the UV cache payload.
        self.assertFalse((root / 'archive-v0/data').exists())

    def test_native_absent_failure_timeout_insufficient_and_reserve(self):
        with patch.object(r, 'qualify_uv', self.fail), patch.object(r, 'owned_uv', self.fail):
            with self.assertRaisesRegex(r.Refuse, 'cannot reach 65%'):
                self.run_retention(execute=True, used=lambda _: 80)
        root = self.uv()
        for outcome in ((9, b''), r.subprocess.TimeoutExpired('fixture', 1), (0, b'')):
            with self.subTest(outcome=outcome), patch.object(r, 'qualify_uv', return_value=None), \
                    patch.object(r, 'owned_uv', side_effect=outcome if isinstance(outcome, Exception) else None,
                                 return_value=outcome) as native:
                with self.assertRaises((r.Refuse, r.subprocess.TimeoutExpired)):
                    self.run_retention(execute=True, used=lambda _: 80)
                native.assert_called_once()
                self.assertTrue((root / 'archive-v0/data').exists())
        calls = 0
        def used(_):
            return 65 if calls else 80
        def native(_):
            nonlocal calls
            calls += 1
            return 0, b''
        with patch.object(r, 'qualify_uv', return_value=None), patch.object(r, 'owned_uv', native):
            with self.assertRaisesRegex(r.Refuse, 'cold reserve'):
                self.run_retention(execute=True, used=used, available=lambda _: r.COLD_RESERVE - 1)
        self.assertEqual(calls, 1)

    def test_uv_guard_refusals_and_revalidation(self):
        root = self.uv(links=True)
        for field in ('opened', 'mounts'):
            with self.subTest(field=field), patch.object(r, 'qualify_uv', self.fail):
                with self.assertRaisesRegex(r.Refuse, 'open/mounted'):
                    self.run_retention(execute=True, used=lambda _: 80,
                                       **{field: lambda: {r.identity((root / 'archive-v0/data').stat())}})
        with patch.object(r, 'qualify_uv', return_value=None), patch.object(r, 'owned_uv', self.fail):
            def gate():
                (root / 'archive-v0/data').write_text('changed')
            with self.assertRaisesRegex(r.Refuse, 'fingerprint changed'):
                self.run_retention(execute=True, used=lambda _: 80, gate=gate)
            def denied_gate():
                raise r.Refuse('stale claim')
            with self.assertRaisesRegex(r.Refuse, 'stale claim'):
                self.run_retention(execute=True, used=lambda _: 80, gate=denied_gate)
        for mutation in ('marker', 'tool', 'replacement', 'root-link'):
            with self.subTest(mutation=mutation), patch.object(r, 'owned_uv', self.fail):
                if mutation == 'marker':
                    (root / 'CACHEDIR.TAG').write_text('invalid')
                elif mutation == 'tool':
                    (root / 'CACHEDIR.TAG').write_bytes(r.CACHE_TAG)
                    (root / 'tools').mkdir()
                elif mutation == 'replacement':
                    (root / 'tools').rmdir()
                else:
                    root.rename(self.cache / 'saved')
                    root.symlink_to(self.cache / 'saved')
                def qualify():
                    root.rename(self.cache / 'replaced')
                    root.mkdir()
                with patch.object(r, 'qualify_uv', qualify if mutation == 'replacement' else self.fail):
                    with self.assertRaises((r.Refuse, OSError)):
                        self.run_retention(execute=True, used=lambda _: 80)
                if mutation == 'replacement':
                    root.rmdir()
                    (self.cache / 'replaced').rename(root)
        with self.assertRaisesRegex(r.Refuse, 'wrong UV'):
            r.uv_proof(root, root.lstat().st_dev, set(), set())

    def test_qualified_binary_and_version(self):
        binary = self.base / 'uv-binary'
        binary.write_bytes(b'fixture binary')
        with patch.object(r, 'UV_BINARY', binary), patch.object(r, 'owned_uv') as native:
            with self.assertRaisesRegex(r.Refuse, 'unsupported UV binary'):
                r.qualify_uv()
            native.assert_not_called()
            with patch.object(r, 'UV_SHA256', r.hashlib.sha256(binary.read_bytes()).hexdigest()):
                for rc, output in ((0, b'uv 0.11.26\n'), (0, b'uv 0.11.25\n'), (2, b'uv 0.11.26\n')):
                    native.return_value = rc, output
                    if rc == 0 and output == b'uv 0.11.26\n':
                        r.qualify_uv()
                    else:
                        with self.assertRaisesRegex(r.Refuse, 'unsupported UV version'):
                            r.qualify_uv()
                self.assertEqual(native.call_args.args[0], [str(binary), '--version'])

    def test_owned_child_timeout_reaped_and_environment_scrubbed(self):
        real_popen = r.subprocess.Popen
        children = []
        def launch(*args, **kwargs):
            self.assertEqual(kwargs['env'], r.UV_ENV)
            self.assertEqual(kwargs['cwd'], '/')
            self.assertEqual(kwargs['stdin'], r.subprocess.DEVNULL)
            self.assertIsNone(kwargs['stdout'])
            self.assertNotIn('stderr', kwargs)
            child = real_popen(*args, **kwargs)
            children.append(child)
            return child
        with patch.object(r.os, 'getpid', return_value=1), patch.object(r.subprocess, 'Popen', launch), \
                patch.dict(os.environ, {'UV_CONFIG_FILE': '/untrusted', 'HTTPS_PROXY': 'untrusted'}):
            with self.assertRaises(r.subprocess.TimeoutExpired):
                r.owned_uv(['/usr/bin/python3', '-B', '-c', 'import time; time.sleep(60)'], timeout=0.1)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)
        with self.assertRaises(ChildProcessError):
            os.waitpid(children[0].pid, os.WNOHANG)
        with patch.object(r.os, 'getpid', return_value=2), patch.object(r.subprocess, 'Popen', self.fail):
            with self.assertRaisesRegex(r.Refuse, 'private PID'):
                r.owned_uv(['never'])

    def test_native_fresh_open_mount_parent_link_and_device_guards(self):
        root = self.uv()
        with patch.object(r, 'UV_ROOT', root), patch.object(r, 'ROOTS', self.roots):
            with self.assertRaisesRegex(r.Refuse, 'filesystem changed'):
                r.uv_proof(root, root.stat().st_dev ^ 1, set(), set())
            with patch.object(r.os, 'statvfs', return_value=SimpleNamespace(f_flag=os.ST_RDONLY)):
                with self.assertRaisesRegex(r.Refuse, 'read-only'):
                    r.uv_proof(root, root.stat().st_dev, set(), set())
            alias = self.base / 'alias'
            alias.symlink_to(self.cache)
            with patch.object(r, 'UV_ROOT', alias / 'uv'), patch.object(r, 'ROOTS', ((self.builds, 7), (alias, 30))):
                with self.assertRaisesRegex(r.Refuse, 'ancestor'):
                    r.uv_proof(alias / 'uv', root.stat().st_dev, set(), set())
        for field in ('opened', 'mounts'):
            calls = 0
            def scan():
                nonlocal calls
                calls += 1
                return {r.identity(root.stat())} if calls > 1 else set()
            with self.subTest(field=field), patch.object(r, 'qualify_uv', return_value=None), \
                    patch.object(r, 'owned_uv', self.fail):
                with self.assertRaisesRegex(r.Refuse, 'open/mounted'):
                    self.run_retention(execute=True, used=lambda _: 80, **{field: scan})
            self.assertEqual(calls, 2)

    def test_owned_child_baseexception_and_unreaped_containment(self):
        primary = KeyboardInterrupt('fixture primary')
        class Child:
            stdout = None
            def __init__(self):
                self.trace = []
            def wait(self, *, timeout):
                self.trace.append(('wait', timeout))
                if len(self.trace) == 1:
                    raise primary
                raise r.subprocess.TimeoutExpired('fixture', timeout)
            def kill(self):
                self.trace.append(('kill',))
        child = Child()
        with patch.object(r.os, 'getpid', return_value=1), patch.object(r.subprocess, 'Popen', return_value=child):
            with self.assertRaises(KeyboardInterrupt) as caught:
                r.owned_uv(['fixture'])
        self.assertIs(caught.exception, primary)
        self.assertEqual(child.trace, [('wait', 330), ('kill',), ('wait', 5)])
        self.assertTrue(any('retirement UNPROVED' in note for note in primary.__notes__))


class GateTests(unittest.TestCase):
    def test_api_gate_reads_real_namespaces_and_rejects_ci_self(self):
        own = self.payload()
        own['items'][0]['metadata']['namespace'] = 'ci-maintenance-worker'
        env = {'NODE_NAME': 'hestia', 'POD_UID': 'self', 'POD_NAME': 'retention',
               'POD_NAMESPACE': 'ci-maintenance-worker', 'KUBERNETES_SERVICE_HOST': 'fixture',
               'KUBERNETES_SERVICE_PORT_HTTPS': '443'}
        urls = []
        lists = {'ci': {'metadata': {}, 'items': []}, 'ci-maintenance-worker': own}
        def response(request, **kwargs):
            urls.append(request.full_url)
            return io.StringIO(json.dumps(lists[request.full_url.split('/')[6]]))
        with patch.dict(r.os.environ, env), patch.object(r.ssl, 'create_default_context'), \
                patch.object(Path, 'read_text', return_value='fixture-token'), \
                patch.object(r.urllib.request, 'urlopen', response):
            r.api_gate()
            self.assertEqual(urls, ['https://fixture:443/api/v1/namespaces/ci/pods?limit=500',
                                    'https://fixture:443/api/v1/namespaces/ci-maintenance-worker/pods?limit=500'])
            lists['ci'] = copy.deepcopy(own)
            lists['ci']['items'][0]['metadata']['namespace'] = 'ci'
            lists['ci-maintenance-worker'] = {'metadata': {}, 'items': []}
            with self.assertRaises(r.Refuse):
                r.api_gate()

    def test_cross_namespace_complete_or_refuse(self):
        own = self.payload()
        own['items'][0]['metadata']['namespace'] = 'ci-maintenance-worker'
        empty = {'metadata': {}, 'items': []}
        lists = {'ci': copy.deepcopy(empty), 'ci-maintenance-worker': own}
        self.assertTrue(r.pod_gate(r.combined_pods(lists.__getitem__), 'self'))
        for namespace in lists:
            for bad in (None, {'metadata': {'continue': 'more'}, 'items': []},
                        {'metadata': {}, 'items': [None]}, {'metadata': {}, 'items': None}):
                changed = copy.deepcopy(lists)
                changed[namespace] = bad
                with self.subTest(namespace=namespace, bad=bad), self.assertRaises(r.Refuse):
                    r.pod_gate(r.combined_pods(changed.__getitem__), 'self')
        duplicate = copy.deepcopy(own['items'][0])
        duplicate['metadata']['namespace'] = 'ci'
        lists['ci']['items'] = [duplicate]
        with self.assertRaises(r.Refuse):
            r.pod_gate(r.combined_pods(lists.__getitem__), 'self')
        lists['ci']['items'][0]['metadata']['namespace'] = 'foreign'
        with self.assertRaises(r.Refuse):
            r.combined_pods(lists.__getitem__)

    def payload(self, phase='Running'):
        return {'metadata': {}, 'items': [{
            'metadata': {'uid': 'self', 'name': 'retention', 'labels': {
                'ci.brmartin.co.uk/job': 'true', 'ci.brmartin.co.uk/maintenance': 'true'}},
            'spec': {'nodeName': 'hestia'}, 'status': {'phase': phase}}]}

    def gate_results(self, case):
        # GC and UV now execute the same production gate, not duplicate parsers.
        try:
            embedded = 0 if r.pod_gate(case, 'self') else 75
        except r.Refuse:
            embedded = 1
        try:
            retention = 0 if r.pod_gate(case, 'self') else 75
        except r.Refuse:
            retention = 1
        return embedded, retention

    def test_remote_active_ci_is_node_local(self):
        for node in ('heracles', 'nyx'):
            for phase in ('Running', 'Pending'):
                case = self.payload()
                remote = copy.deepcopy(case['items'][0])
                remote['metadata'].update(uid='remote', name='runner-remote')
                remote['metadata']['labels'].pop('ci.brmartin.co.uk/maintenance')
                remote['spec']['nodeName'] = node
                remote['status']['phase'] = phase
                case['items'].append(remote)
                with self.subTest(node=node, phase=phase):
                    self.assertEqual(self.gate_results(case), (0, 0))

    def test_gate_matches_existing_gc_fence(self):
        cases = [self.payload(), self.payload('Pending')]
        for phase in ('Running', 'Pending'):
            item = copy.deepcopy(self.payload()['items'][0])
            item['metadata']['uid'] = 'other'
            item['status']['phase'] = phase
            cases.append({'metadata': {}, 'items': [*self.payload()['items'], item]})
        for field, value in [('uid', 'absent'), ('deletionTimestamp', 'now'), ('labels', {})]:
            value_case = self.payload()
            value_case['items'][0]['metadata'][field] = value
            cases.append(value_case)
        paged = self.payload()
        paged['metadata']['continue'] = 'more'
        cases.extend([paged, {'metadata': {}, 'items': []}, {'items': None}])
        wrong_node = self.payload()
        wrong_node['items'][0]['spec']['nodeName'] = 'nyx'
        cases.append(wrong_node)
        for case in cases:
            with self.subTest(payload=case):
                embedded, retention = self.gate_results(case)
                self.assertEqual(embedded, retention)

    def test_node_local_safety_matrix(self):
        for node in ('hestia', 'heracles', 'nyx', '', 'unknown'):
            for phase in ('Running', 'Pending', 'Unknown', '', 'Failed', 'Succeeded'):
                for terminating in (False, True):
                    case = self.payload()
                    other = copy.deepcopy(case['items'][0])
                    other['metadata'].update(uid='other', name='runner-other')
                    other['spec']['nodeName'] = node
                    other['status']['phase'] = phase
                    if terminating:
                        other['metadata']['deletionTimestamp'] = 'now'
                    case['items'].append(other)
                    allowed = not terminating and (phase in ('Failed', 'Succeeded') or
                        phase in ('Running', 'Pending') and node in ('heracles', 'nyx'))
                    expected = 0 if allowed else 1
                    with self.subTest(node=node, phase=phase, terminating=terminating):
                        self.assertEqual(self.gate_results(case), (expected, expected))
        for mutation in ('uid', 'name', 'labels', 'spec', 'status', 'item', 'duplicate'):
            for remote in (False, True):
                case = self.payload()
                item = copy.deepcopy(case['items'][0])
                if remote:
                    item['metadata'].update(uid='remote', name='runner-remote')
                    item['spec']['nodeName'] = 'heracles'
                if mutation in ('uid', 'name', 'labels'):
                    item['metadata'][mutation] = '' if mutation != 'labels' else None
                elif mutation in ('spec', 'status'):
                    item[mutation] = None
                elif mutation == 'item':
                    item = None
                case['items'] = [case['items'][0], item] if remote else [item]
                if mutation == 'duplicate':
                    case['items'].append(copy.deepcopy(item))
                with self.subTest(mutation=mutation, remote=remote):
                    self.assertEqual(self.gate_results(case), (1, 1))
        for malformed in (None, {}, {'items': None}, {'metadata': {}, 'items': [None]},
                          {'metadata': {'continue': 'more'}, 'items': []}):
            with self.subTest(malformed=malformed):
                self.assertEqual(self.gate_results(malformed), (1, 1))
        # Preserve otherwise valid non-CI observations, even unknown phases.
        case = self.payload()
        other = copy.deepcopy(case['items'][0])
        other['metadata'].update(uid='non-ci', labels={})
        other['status']['phase'] = 'Unknown'
        case['items'].append(other)
        self.assertEqual(self.gate_results(case), (0, 0))

    def test_local_conflict_during_pending_retry_is_fatal(self):
        conflict = self.payload('Pending')
        other = copy.deepcopy(conflict['items'][0])
        other['metadata']['uid'] = 'arriving'
        other['status']['phase'] = 'Running'
        conflict['items'].append(other)
        self.assertEqual(self.gate_results(conflict), (1, 1))
        payloads = iter([self.payload('Pending'), conflict, self.payload()])
        sleeps = []
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(r.Refuse):
            r.wait_for_gate(lambda: next(payloads), 'self', sleeps.append)
        self.assertEqual(sleeps, [2])
        self.assertEqual(next(payloads), self.payload())

    def test_pending_retry_bounded_and_rejections_not_retried(self):
        with contextlib.redirect_stdout(io.StringIO()):
            payloads = iter([self.payload('Pending'), self.payload()])
            sleeps = []
            r.wait_for_gate(lambda: next(payloads), 'self', sleeps.append)
            self.assertEqual(sleeps, [2])
            sleeps.clear()
            with self.assertRaisesRegex(r.Refuse, 'did not become Running'):
                r.wait_for_gate(lambda: self.payload('Pending'), 'self', sleeps.append)
            self.assertEqual(len(sleeps), 14)
            with self.assertRaises(r.Refuse):
                r.wait_for_gate(lambda: {'items': []}, 'self', self.fail)


if __name__ == '__main__':
    unittest.main(verbosity=2)
