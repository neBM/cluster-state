#!/usr/bin/env python3
"""CI admission / maintenance state-machine tests (pause/drain/claim/recover)."""
import hashlib
from _ci_testkit import *  # noqa: F401,F403


class FakeAPI:
    def __init__(self, state, snapshot, jobs):
        self.cm = {'kind': 'ConfigMap', 'metadata': {'name': 'hestia-ci-maintenance-state',
                   'namespace': 'ci-maintenance', 'uid': 'state-uid', 'resourceVersion': '1'},
                   'data': {'state.json': json.dumps(state)}}
        self.snapshot, self.jobs, self.fail_save = snapshot, jobs, False
        self.state_read_timeouts = 0
        self.timeout_phase = None
        self.commit_then_timeout_phase = None

    def request(self, method, path, body=None):
        if path == a.STATE:
            if method == 'PUT':
                if self.fail_save:
                    raise OSError('fixture state unavailable')
                if body['metadata']['resourceVersion'] != self.cm['metadata']['resourceVersion']:
                    raise a.Conflict('fixture CAS')
                self.cm = copy.deepcopy(body)
                self.cm['metadata']['resourceVersion'] = str(int(self.cm['metadata']['resourceVersion']) + 1)
                if self.commit_then_timeout_phase == json.loads(self.cm['data']['state.json'])['phase']:
                    self.commit_then_timeout_phase = None
                    raise TimeoutError('fixture lost save response')
            else:
                if self.state_read_timeouts and (
                        self.timeout_phase is None
                        or json.loads(self.cm['data']['state.json'])['phase'] == self.timeout_phase):
                    self.state_read_timeouts -= 1
                    raise TimeoutError('fixture state read timeout')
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
        self.get_timeouts = 0

    def request(self, method, path, body=None):
        if method == 'PUT':
            assert path == '/runners/2' and set(body) == {'paused'} and type(body['paused']) is bool
            self.puts.append(copy.deepcopy(body))
            self.paused = body['paused']
            if self.unknown:
                raise TimeoutError('fixture effect unknown')
            return {'id': 2, 'paused': self.paused}, {}
        if path == '/runners/2':
            if self.get_timeouts:
                self.get_timeouts -= 1
                raise TimeoutError('fixture runner read timeout')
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
        state = {'schema': 1, 'runner': 2, 'uid': 'state-uid',
                 'heartbeat': self.clock, 'phase': 'IDLE', 'operation': None, 'gc_holder': None}
        self.api = FakeAPI(state, snapshot, jobs)
        self.store = a.Store(self.api)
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
        state['operation'] = a.new_operation(self.slot, self.me)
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
        state['operation'] = a.new_operation(self.slot, self.me)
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
                    state['operation'] = a.new_operation(self.slot + 1800, self.me)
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
                    state['operation'] = a.new_operation(self.slot, self.me)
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
        for start in ('ADMITTED', 'IDLE', 'heracles', 'nyx', 'hades'):
            with self.subTest(start=start):
                self.setUp()
                self.worker['status']['phase'] = 'Pending'
                if start != 'IDLE':
                    self.coordinate()
                if start in {'heracles', 'nyx', 'hades'}:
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

    def test_transient_post_pause_state_read_timeout_retries_and_admits(self):
        self.api.timeout_phase = 'PAUSE_INTENT'
        self.api.state_read_timeouts = 1
        self.coordinate()
        self.assertEqual(self.state()['phase'], 'ADMITTED')
        self.assertEqual(self.state()['operation']['write'], 'none')
        self.assertEqual(self.gl.puts, [{'paused': True}])

    def test_committed_state_save_timeout_reconciles_by_readback(self):
        self.api.commit_then_timeout_phase = 'DRAINING'
        self.coordinate()
        self.assertEqual(self.state()['phase'], 'ADMITTED')
        self.assertEqual(self.state()['operation']['write'], 'none')
        self.assertEqual(self.gl.puts, [{'paused': True}])

    def test_persistent_state_read_timeout_fails_before_pause(self):
        self.api.state_read_timeouts = 99
        with self.assertRaises(TimeoutError):
            self.coordinate()
        self.assertEqual(self.gl.puts, [])
        self.assertEqual(99 - self.api.state_read_timeouts, a.READ_ATTEMPTS)
        self.api.state_read_timeouts = 0
        self.assertEqual(self.state()['phase'], 'IDLE')

    def test_transient_gitlab_read_timeout_does_not_latch_recovery(self):
        self.coordinate()
        self.finish('coord')
        self.clock = self.slot + 1801
        self.gl.get_timeouts = 1
        self.recover()
        self.assertEqual(self.state()['phase'], 'DONE')
        self.assertFalse(self.gl.paused)

    def test_exhausted_gitlab_read_timeout_still_latches_recovery(self):
        self.coordinate()
        self.finish('coord')
        self.clock = self.slot + 1801
        self.gl.get_timeouts = 99
        with self.assertRaises(a.Refuse):
            self.recover()
        self.assertEqual(self.state()['phase'], 'ALERT')
        self.assertEqual(self.state()['operation']['outcome'], 'recovery-api-or-credential-unavailable')
        self.assertEqual(99 - self.gl.get_timeouts, a.READ_ATTEMPTS)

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
        for node in ('heracles', 'nyx', 'hades', 'hestia', 'unknown', ''):
            for phase in ('Running', 'Pending', 'Unknown', 'Succeeded', 'Failed'):
                for terminating in (False, True):
                    with self.subTest(node=node, phase=phase, terminating=terminating):
                        job['spec']['nodeName'], job['status']['phase'] = node, phase
                        job['metadata']['deletionTimestamp'] = 'fixture' if terminating else None
                        expected = not terminating and (phase in {'Succeeded', 'Failed'} or
                                   phase in {'Running', 'Pending'} and node in {'heracles', 'nyx', 'hades'})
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
        base = {'schema': 1, 'runner': 2, 'uid': 'state-uid',
                'heartbeat': self.clock, 'phase': 'DONE', 'gc_holder': None,
                'operation': a.new_operation(self.slot, self.me)}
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

    def test_state_identity_is_configmap_uid_not_policy_bytes(self):
        # State identity is the schema plus the ConfigMap UID. No policy stamp
        # is part of state, and operation identity derives only from the slot
        # and coordinator UID, so routine bundle changes cannot stall recovery.
        state = self.state()
        self.assertNotIn('policy', state)
        with self.assertRaisesRegex(a.Refuse, 'invalid state fields'):
            self.save(dict(state, policy='f' * 64))
        op = a.new_operation(self.slot, self.me)
        expected = hashlib.sha256(f"{self.slot}:{self.me['uid']}".encode()).hexdigest()
        self.assertEqual(op['id'], expected)


class AdmissionBootstrapTests(unittest.TestCase):
    def test_independent_recovery_entrypoint_exists(self):
        self.assertTrue((CI / 'maintenance-admission.py').is_file(),
                        'production independent admission/recovery is absent')

if __name__ == '__main__':
    unittest.main(verbosity=2)
