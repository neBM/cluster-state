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

    def hourly_worker_slot(self, slot):
        self.api.jobs['worker-job']['metadata']['annotations']['batch.kubernetes.io/cronjob-scheduled-timestamp'] = (
            a.dt.datetime.fromtimestamp(slot, a.dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))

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

    def test_cache_start_before_pause_from_idle_can_claim(self):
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
                        self.worker['metadata']['labels']['app'] = 'other-app'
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
        cm, state = self.store.read()
        self.heartbeat_race(phase='ALERT')
        with self.assertRaises(a.Conflict):
            self.store.save(cm, state)
        self.assertEqual(self.state()['phase'], 'ALERT')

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
