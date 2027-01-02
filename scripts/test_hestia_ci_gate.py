#!/usr/bin/env python3
"""CI pod-gate (cross-namespace idle-gate) tests."""
import sys
from _ci_testkit import *  # noqa: F401,F403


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

    def gate_result(self, case):
        # 0 allowed, 1 refused (including a Busy idle gate), 2 self still Pending.
        try:
            allowed = r.pod_gate(case, 'self')
        except r.Refuse:
            return 1
        return 0 if allowed else 2

    def test_remote_active_ci_is_node_local(self):
        for node in ('heracles', 'nyx', 'hades'):
            for phase in ('Running', 'Pending'):
                case = self.payload()
                remote = copy.deepcopy(case['items'][0])
                remote['metadata'].update(uid='remote', name='runner-remote')
                remote['metadata']['labels'].pop('ci.brmartin.co.uk/maintenance')
                remote['spec']['nodeName'] = node
                remote['status']['phase'] = phase
                case['items'].append(remote)
                with self.subTest(node=node, phase=phase):
                    self.assertEqual(self.gate_result(case), 0)

    def test_identity_and_membership_refusals(self):
        allowed = self.payload()
        self.assertEqual(self.gate_result(allowed), 0)
        # wait_for_gate retries only the maintenance Pod's own Pending state.
        self.assertEqual(self.gate_result(self.payload('Pending')), 2)
        for phase in ('Running', 'Pending'):
            item = copy.deepcopy(allowed['items'][0])
            item['metadata']['uid'] = 'other'
            item['status']['phase'] = phase
            with self.subTest(phase=phase):
                self.assertEqual(self.gate_result({'metadata': {}, 'items': [*allowed['items'], item]}), 1)
        for field, value in [('uid', 'absent'), ('deletionTimestamp', 'now'), ('labels', {})]:
            case = self.payload()
            case['items'][0]['metadata'][field] = value
            with self.subTest(field=field):
                self.assertEqual(self.gate_result(case), 1)
        paged = self.payload()
        paged['metadata']['continue'] = 'more'
        self.assertEqual(self.gate_result(paged), 1)
        self.assertEqual(self.gate_result({'metadata': {}, 'items': []}), 1)
        self.assertEqual(self.gate_result({'items': None}), 1)
        wrong_node = self.payload()
        wrong_node['items'][0]['spec']['nodeName'] = 'nyx'
        self.assertEqual(self.gate_result(wrong_node), 1)

    def test_node_local_safety_matrix(self):
        for node in ('hestia', 'heracles', 'nyx', 'hades', '', 'unknown'):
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
                    allowed = not terminating and (
                        phase in ('Failed', 'Succeeded')
                        or phase in ('Running', 'Pending') and (
                            node in ('heracles', 'nyx', 'hades')
                            or phase == 'Pending' and node == ''))
                    expected = 0 if allowed else 1
                    with self.subTest(node=node, phase=phase, terminating=terminating):
                        self.assertEqual(self.gate_result(case), expected)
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
                    self.assertEqual(self.gate_result(case), 1)
        for malformed in (None, {}, {'items': None}, {'metadata': {}, 'items': [None]},
                          {'metadata': {'continue': 'more'}, 'items': []}):
            with self.subTest(malformed=malformed):
                self.assertEqual(self.gate_result(malformed), 1)
        # Preserve otherwise valid non-CI observations, even unknown phases.
        case = self.payload()
        other = copy.deepcopy(case['items'][0])
        other['metadata'].update(uid='non-ci', labels={})
        other['status']['phase'] = 'Unknown'
        case['items'].append(other)
        self.assertEqual(self.gate_result(case), 0)

    def test_local_conflict_during_pending_retry_is_fatal(self):
        conflict = self.payload('Pending')
        other = copy.deepcopy(conflict['items'][0])
        other['metadata']['uid'] = 'arriving'
        other['status']['phase'] = 'Running'
        conflict['items'].append(other)
        self.assertEqual(self.gate_result(conflict), 1)
        payloads = iter([self.payload('Pending'), conflict, self.payload()])
        sleeps = []
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(r.Refuse):
            r.wait_for_gate(lambda: next(payloads), 'self', sleeps.append)
        self.assertEqual(sleeps, [2])
        self.assertEqual(next(payloads), self.payload())

    def test_main_skips_on_busy_idle_gate(self):
        # Idle-gated retention: a busy Hestia is a clean skip (exit 0), not a failure.
        with patch.object(r, 'api_gate', side_effect=r.Busy('active CI Pod: job (Running)')), \
                patch.object(sys, 'argv', ['cache-retention.py', '--execute']), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertIsNone(r.main())
        self.assertIn('SKIP: active CI Pod: job (Running)', output.getvalue())

    def test_main_propagates_non_busy_refusal(self):
        with patch.object(r, 'api_gate', side_effect=r.Refuse('incomplete Pod list')), \
                patch.object(sys, 'argv', ['cache-retention.py', '--execute']):
            with self.assertRaises(r.Refuse):
                r.main()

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
