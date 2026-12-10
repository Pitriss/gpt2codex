#!/usr/bin/env python3
"""Offline Queue and app-server regression tests. No Unix bind or live Codex."""
import base64
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from concurrent.futures import Future
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import gpt2codex_queue_app_server as app
import gpt2codex_queue_handoff as handoff

spec = importlib.util.spec_from_file_location('queue_under_test', ROOT / 'gpt2codex-github-queue.py')
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)

CWD = '/test/project'
THREAD = str(uuid.UUID(int=1))
OTHER = str(uuid.UUID(int=2))
READ_ONLY = {'type': 'readOnly', 'networkAccess': False}
PROCESS_MATCHES = app.process_matches


class MemoryRpc:
    def __init__(self, cwd=CWD, sandbox=READ_ONLY):
        self.cwd = cwd
        self.sandbox = sandbox
        self.calls = []
        self.turn = 10
        self.history = []
        self.reject = None

    def notify(self, method, params):
        self.calls.append((method, params))

    def call(self, method, params):
        self.calls.append((method, copy.deepcopy(params)))
        if method == 'initialize':
            return {'userAgent': 'fixture'}
        if method == 'account/read':
            return {'account': {'type': 'chatgpt'}}
        thread = {'id': THREAD, 'cwd': self.cwd, 'turns': self.history}
        if method in ('thread/start', 'thread/resume'):
            result = {'thread': thread, 'cwd': self.cwd, 'approvalPolicy': 'never',
                      'approvalsReviewer': 'user', 'modelProvider': 'openai', 'sandbox': self.sandbox}
            if 'permissions' in params:
                result['runtimeWorkspaceRoots'] = params['runtimeWorkspaceRoots']
                result['activePermissionProfile'] = {
                    'id': params['permissions'],
                    'extends': params['config']['permissions'][params['permissions']]['extends']}
            return result
        if method == 'thread/read':
            return {'thread': thread}
        if method == 'turn/start':
            if self.reject is not None:
                raise self.reject
            self.turn += 1
            return {'turn': {'id': str(uuid.UUID(int=self.turn)), 'status': 'inProgress', 'items': []}}
        if method == 'turn/steer':
            return {'turnId': params['expectedTurnId']}
        if method == 'model/list':
            return {'data': [{'model': 'chosen-model'}]}
        return {}


def event(turn, status='completed', *, thread=THREAD, error=None, text=None):
    item = {'type': 'agentMessage', 'phase': 'final_answer', 'text': text}
    return {'method': 'turn/completed', 'params': {'threadId': thread, 'turn': {
        'id': turn, 'status': status, 'error': {'codexErrorInfo': error} if error else None,
        'items': [item] if text else [],
    }}}


class SessionTest(unittest.TestCase):
    def setUp(self):
        self.rpc = MemoryRpc()
        self.snapshots = []
        self.results = []
        self.schema = {'type': 'object'}
        self.session = app.Session(self.rpc, CWD, READ_ONLY, self.schema,
                                   self.snapshots.append, self.report)
        self.session.initialize()
        self.session.new_thread()

    def report(self, text):
        self.results.append(text)
        return text == 'valid report'

    def automatic(self):
        return self.session.start([{'type': 'text', 'text': 'original task'}], origin='queue')['turn']['id']

    def manual(self, text='continue', **options):
        return self.session.operator('turn/start', {'threadId': THREAD,
                                                    'input': [{'type': 'text', 'text': text}], **options})

    def test_initialization_dispatch_and_exact_terminal_evidence(self):
        self.assertEqual([method for method, _ in self.rpc.calls],
                         ['initialize', 'initialized', 'account/read', 'thread/start'])
        turn = self.automatic()
        self.assertTrue(self.snapshots[-2]['pending'])
        self.assertEqual(self.snapshots[-1]['active'], turn)
        call = self.rpc.calls[-1][1]
        self.assertEqual((call['threadId'], call['cwd'], call['sandboxPolicy'], call['outputSchema']),
                         (THREAD, CWD, READ_ONLY, self.schema))
        self.session.event(event(turn, thread=OTHER, text='invalid'))
        self.session.event(event(OTHER, text='invalid'))
        self.assertIsNone(self.session.state['outcome'])
        self.session.event(event(turn, text='valid report'))
        self.assertEqual(self.session.wait(), 'completed')
        self.assertEqual(self.results, ['valid report'])

    def test_quota_rate_and_interruption_are_distinct(self):
        turn = self.automatic()
        for status, error, expected in (
                ('failed', 'usageLimitExceeded', 'waiting_limit'),
                ('failed', 'rateLimitExceeded', 'waiting_rate'),
                ('interrupted', None, 'interrupted'),
                ('failed', 'badRequest', 'failed')):
            self.session.event(event(turn, status, error=error))
            self.assertEqual(self.session.wait(), expected)
            if expected != 'failed':
                turn = self.manual(model='chosen-model')['turn']['id']
                self.assertEqual(self.rpc.calls[-1][1]['outputSchema'], self.schema)
        prompts = [args['input'][0]['text'] for method, args in self.rpc.calls if method == 'turn/start']
        self.assertEqual(prompts, ['original task', 'continue', 'continue', 'continue'])

    def test_transport_rejection_preserves_structured_limit(self):
        self.rpc.reject = app.RpcRejected({'data': {'codexErrorInfo': 'usageLimitExceeded'}})
        with self.assertRaises(app.RpcRejected):
            self.automatic()
        self.assertEqual(self.session.wait(), 'waiting_limit')
        self.assertFalse(self.session.state['pending'])

    def test_reconnect_steer_and_interrupt_stay_on_bound_turn(self):
        turn = self.automatic()
        for _ in range(2):
            self.assertEqual(self.session.operator('thread/resume', {'threadId': THREAD})['thread']['id'], THREAD)
            self.session.operator('thread/unsubscribe', {'threadId': THREAD})
        self.assertEqual(self.manual('operator instruction')['turn']['id'], turn)
        self.session.operator('turn/interrupt', {'threadId': THREAD, 'turnId': turn})
        self.assertEqual(self.rpc.calls[-2][0], 'turn/steer')
        self.assertEqual(self.rpc.calls[-1], ('turn/interrupt', {'threadId': THREAD, 'turnId': turn}))
        self.assertEqual(self.session.state['operator_actions'], 2)
        self.assertEqual(sum(m == 'turn/start' for m, _ in self.rpc.calls), 1)
        self.assertEqual(self.session.state['active'], turn)

    def test_two_clients_do_not_start_parallel_turns(self):
        turn = self.automatic()
        self.session.event(event(turn, 'interrupted'))
        start = threading.Barrier(3)
        outputs = []

        def send():
            start.wait()
            outputs.append(self.manual()['turn']['id'])

        clients = [threading.Thread(target=send) for _ in range(2)]
        for client in clients:
            client.start()
        start.wait()
        for client in clients:
            client.join(timeout=3)
        self.assertEqual(len(outputs), 2)
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(sum(method == 'turn/start' for method, _ in self.rpc.calls), 2)
        self.assertEqual(sum(method == 'turn/steer' for method, _ in self.rpc.calls), 1)

    def test_post_job_turn_cannot_replace_handoff(self):
        turn = self.automatic()
        self.session.event(event(turn, text='valid report'))
        self.session.closed = True
        saved = copy.deepcopy(self.snapshots)
        manual = self.manual()['turn']['id']
        self.assertNotIn('outputSchema', self.rpc.calls[-1][1])
        self.session.event(event(manual, text='unrelated post-job text'))
        self.assertEqual(self.results, ['valid report'])
        # The Worker ignores post-job checkpoints. The Session report callback
        # must also never be reached for a post-job turn.
        self.assertEqual(saved[-1]['outcome'], 'completed')

    def test_restore_exact_saved_turn_without_resending_input(self):
        turn = self.automatic()
        saved = self.snapshots[-1]
        restored = app.Session(self.rpc, CWD, READ_ONLY, self.schema,
                               self.snapshots.append, self.report, saved=saved)
        self.rpc.history = [event(OTHER, text='other')['params']['turn'],
                            event(turn, text='valid report')['params']['turn']]
        self.assertEqual(restored.recover(), 'completed')
        self.assertEqual(self.rpc.calls[-1][0], 'thread/read')
        self.assertEqual(sum(m == 'turn/start' for m, _ in self.rpc.calls), 1)

    def test_running_history_only_recovers_when_original_upstream_is_present(self):
        turn = self.automatic()
        self.rpc.history = [event(turn, 'inProgress')['params']['turn']]
        self.assertIsNone(self.session.recover())
        self.assertEqual(self.session.recover(observe_live=True), 'inProgress')
        self.assertEqual(sum(m == 'turn/start' for m, _ in self.rpc.calls), 1)

    def test_ambiguous_dispatch_is_never_replayed(self):
        self.rpc.reject = app.AppServerError('lost reply')
        with self.assertRaises(app.AppServerError):
            self.automatic()
        self.assertTrue(self.snapshots[-1]['pending'])
        self.assertIsNone(self.session.recover())
        with self.assertRaises(app.Refused):
            self.automatic()

    def test_unsupported_policy_and_rpc_never_reach_upstream(self):
        before = len(self.rpc.calls)
        for method, params in (
                ('thread/start', {}), ('thread/read', {'threadId': OTHER}),
                ('thread/resume', {'path': '/alternate'}),
                ('thread/resume', {'config': {'approval_policy': 'on-request'}}),
                ('thread/resume', {'runtimeWorkspaceRoots': ['/elsewhere']}),
                ('turn/start', {'permissions': ':danger-full-access'}),
                ('turn/start', {'cyberAccessProgram': 'daybreakBlue'}),
                ('turn/start', {'serviceTier': 'fast'}),
                ('turn/start', {'sandboxPolicy': {'type': 'dangerFullAccess'}}),
                ('turn/start', {'cwd': '/elsewhere'}),
                ('turn/start', {'outputSchema': {}}),
                ('turn/start', {'input': [{'type': 'skill', 'path': '/anything'}]}),
                ('turn/start', {'toolOutput': {'type': 'anything'}}),
                ('thread/shellCommand', {'command': 'fixture'}),
                ('config/value/write', {}), ('config/batchWrite', {}), ('mcpServer/tool/call', {}),
                ('command/exec', {}), ('account/read', {'refreshToken': True})):
            with self.subTest(method=method, fields=list(params)), self.assertRaises(app.Refused):
                self.session.operator(method, {'threadId': THREAD, **params})
        self.assertEqual(len(self.rpc.calls), before)
        denied = app.server_request_error({'id': 42, 'method': 'item/commandExecution/requestApproval'})
        self.assertEqual(denied['id'], 42)
        self.assertNotIn('result', denied)
        with self.assertRaisesRegex(app.Refused, 'approved named filesystem profile'):
            app.policy_for('read-only', CWD, None, {'deny_paths': ['/protected']})

    def test_config_read_preserves_upstream_trust_layers_and_safe_values(self):
        project = {'type': 'project', 'dotCodexFolder': CWD + '/.codex'}
        foreign = {'type': 'project', 'dotCodexFolder': '/foreign/.codex'}
        user = {'name': {'type': 'user', 'file': '/home/fixture/.codex/config.toml'}, 'version': '2'}
        reason = f'{CWD} is marked as untrusted in the effective configuration.'
        unfiltered = {
            'model': 'actual-model', 'approval_policy': 'on-request',
            'sandbox_mode': 'workspace-write', 'developer_instructions': 'private',
            'mcp_servers': {'fixture': {'env': {'TOKEN': 'private'}}},
            'projects': {CWD: {'trust_level': 'untrusted', 'other': 'private'},
                         '/foreign': {'trust_level': 'trusted'}},
            'sandbox_workspace_write': {'network_access': False, 'writable_roots': ['/private']},
        }
        upstream = {
            'config': unfiltered, 'origins': {'model': user, 'mcp_servers.fixture.env.TOKEN': user},
            'layers': [
                {**user, 'config': unfiltered},
                {'name': project, 'version': '1', 'disabledReason': reason, 'config': {'secret': 'private'}},
                {'name': foreign, 'version': '1', 'config': {'model': 'private'}},
            ],
        }
        effective = {'model': 'actual-model', 'approval_policy': 'on-request',
                     'sandbox_mode': 'workspace-write', 'projects': {CWD: {'trust_level': 'untrusted'}},
                     'sandbox_workspace_write': {'network_access': False}}
        with mock.patch.object(self.rpc, 'call', return_value=upstream) as call:
            result = self.session.operator('config/read', {'cwd': CWD, 'includeLayers': True})
            call.assert_called_once_with('config/read', {'cwd': CWD, 'includeLayers': True})
            self.assertEqual(result, {'config': effective, 'origins': {'model': user}, 'layers': [
                {**user, 'config': effective},
                {'name': project, 'version': '1', 'disabledReason': reason, 'config': {}},
            ]})
            call.reset_mock(return_value=True)
            call.return_value = {**upstream, 'layers': None}
            result = self.session.operator('config/read', {})
            call.assert_called_once_with('config/read', {'cwd': CWD, 'includeLayers': False})
            self.assertEqual(result, {'config': effective, 'origins': {'model': user}, 'layers': None})
            call.reset_mock()
            for params in ({'cwd': '/foreign', 'includeLayers': True}, {'includeLayers': 1},
                           {'include_layers': True}, {'cwd': CWD + '/child'}):
                with self.subTest(params=params), self.assertRaises(app.Refused):
                    self.session.operator('config/read', params)
            call.assert_not_called()

    def test_attached_thread_listing_uses_real_filters_on_the_bound_thread(self):
        # A TUI asks for attached side conversations during startup. The
        # bound thread must never be reported as its own side conversation.
        with mock.patch.object(self.rpc, 'call', return_value={'data': [], 'nextCursor': None}) as call:
            self.assertEqual(self.session.operator('thread/list', {'attachedToThreadId': THREAD}),
                             {'data': [], 'nextCursor': None})
            call.assert_called_once_with('thread/list', {'attachedToThreadId': THREAD, 'cwd': CWD,
                                                         'includedThreadIds': [THREAD]})
            call.reset_mock()
            with self.assertRaises(app.Refused):
                self.session.operator('thread/list', {'attachedToThreadId': OTHER})
            call.assert_not_called()

    def test_native_turn_metadata_preserves_queue_policy(self):
        first = self.automatic()
        self.session.event(event(first, 'interrupted'))
        with self.assertRaisesRegex(app.Refused, 'Unsupported TUI reasoning summary'):
            self.manual(summary={'invalid': 'value'})
        self.manual(serviceTier='default', cyberAccessProgram='standard', summary='auto',
                    clientUserMessageId='fixture-message', turnTrigger='user', approvalPolicy='never')
        method, params = self.rpc.calls[-1]
        self.assertEqual(method, 'turn/start')
        self.assertEqual(params['clientUserMessageId'], 'fixture-message')
        self.assertEqual(params['sandboxPolicy'], READ_ONLY)
        self.assertEqual(params['approvalPolicy'], 'never')
        self.assertFalse({'serviceTier', 'cyberAccessProgram', 'summary'} & params.keys())

    def test_proxy_initializes_per_client_and_never_relays_approval_reply(self):
        turn = self.automatic()
        transport = app.TuiProxy.__new__(app.TuiProxy)
        transport.lock = threading.Lock()
        transport.clients = set()
        transport.connections = set()
        transport.closing = False
        transport.trace = None
        transport.closed_errors = (ValueError,)
        transport.get_session = lambda: self.session
        requests = [
            {'id': 1, 'method': 'initialize'},
            {'id': 2, 'method': 'thread/resume', 'params': {'threadId': THREAD}},
            {'id': 3, 'method': 'turn/steer', 'params': {'threadId': THREAD, 'expectedTurnId': turn,
                                                       'input': [{'type': 'text', 'text': 'continue'}]}},
            {'id': 4, 'method': 'turn/start', 'params': {'threadId': OTHER}},
            {'id': 5, 'result': {'decision': 'accept'}},
        ]
        for _ in range(2):
            conn = mock.MagicMock()
            conn.socket.getsockopt.return_value = struct.pack('3i', os.getpid(), os.getuid(), os.getgid())
            conn.__iter__.return_value = iter(map(json.dumps, requests))
            transport.handle(conn)
            replies = [json.loads(args.args[0]) for args in conn.send.call_args_list]
            self.assertEqual([msg['id'] for msg in replies], [1, 2, 3, 4])
            self.assertIn('error', replies[-1])
            self.assertEqual(transport.clients, set())
            self.assertEqual(transport.connections, set())
        self.assertEqual(sum(m == 'initialize' for m, _ in self.rpc.calls), 1)
        self.assertEqual(sum(m == 'turn/start' for m, _ in self.rpc.calls), 1)
        self.assertEqual(sum(m == 'turn/steer' for m, _ in self.rpc.calls), 2)

    def test_named_profile_must_be_confirmed_and_cannot_be_overridden(self):
        with tempfile.TemporaryDirectory() as temp:
            temp = str(Path(temp).resolve())
            policy = app.policy_for('read-only', temp, None, {
                'mode': 'read-only', 'network': False, 'read_dirs': [], 'write_dirs': [],
                'deny_paths': [temp + '/private']}, digest='a' * 64)
            rpc = MemoryRpc(temp)
            session = app.Session(rpc, temp, policy, self.schema, lambda snapshot: None, self.report)
            session.new_thread()
            params = rpc.calls[-1][1]
            self.assertEqual(params['permissions'], policy['name'])
            self.assertNotIn('sandbox', params)
            self.assertEqual(params['runtimeWorkspaceRoots'], [temp])
            with self.assertRaises(app.Refused):
                session.verify_thread({'thread': {'id': THREAD}, 'cwd': temp,
                                       'approvalPolicy': 'never', 'modelProvider': 'openai',
                                       'sandbox': READ_ONLY})
            session.start([{'type': 'text', 'text': 'original task'}], origin='queue')
            self.assertEqual(rpc.calls[-1][1]['permissions'], policy['name'])
            self.assertNotIn('sandboxPolicy', rpc.calls[-1][1])
            with self.assertRaises(app.Refused):
                session.operator('turn/start', {'threadId': THREAD, 'sandboxPolicy': READ_ONLY})

    def test_structured_error_event_applies_only_to_the_bound_failed_turn(self):
        turn = self.automatic()
        self.session.event({'method': 'error', 'params': {
            'threadId': THREAD, 'turnId': turn, 'willRetry': False,
            'error': {'codexErrorInfo': 'usageLimitExceeded'}}})
        self.assertEqual(self.snapshots[-1]['error_info'], 'usageLimitExceeded')
        self.session.event(event(turn, 'failed'))
        self.assertEqual(self.session.wait(), 'waiting_limit')

    def test_constrained_workspace_policy_and_native_argv(self):
        binding = {'directories': {'tmp': ['/test/task-tmp'], 'log': ['/test/task-log']}}
        policy = app.policy_for('workspace-write', CWD, binding, None, protected=['/test/other'])
        self.assertEqual(policy['writableRoots'], ['/test/task-tmp', '/test/task-log'])
        self.assertTrue(policy['excludeSlashTmp'])
        with self.assertRaises(app.Refused):
            app.policy_for('workspace-write', CWD, binding, None, protected=[CWD + '/private'])
        self.assertEqual(app.tui_argv('codex', '/test/rpc.sock', CWD, THREAD),
                         ['codex', '--remote', 'unix:///test/rpc.sock', '--cd', CWD, 'resume', THREAD])


class MemoryStore:
    def __init__(self, root, jobs=()):
        self.tmp_dir = self.log_dir = self.state_dir = root
        self.state = {'jobs': {str(job['number']): job for job in jobs}}
        self.guard = threading.RLock()

    @contextlib.contextmanager
    def lock(self):
        with self.guard:
            yield

    def load(self):
        return copy.deepcopy(self.state)

    def save(self, data):
        self.state = copy.deepcopy(data)


def claim(number, project, status=app.APPROVED):
    return {'number': number, 'id': 100 + number, 'digest': 'a' * 64, 'project': project,
            'mode': 'read-only', 'status': status, 'backend': app.BACKEND}


class InMemoryEndpoint:
    def __init__(self, rpc, api):
        self.rpc = rpc
        self.rpc.dead = False
        self.api = api
        self.session = None
        self.record = {'endpoint': {'pid': 42}, 'server': {'pid': 43}}
        self.thread = None
        self.error = None
        self.stack = contextlib.ExitStack()

    def factory(self, codex, cwd, tmp, log, *, independent):
        assert independent
        self.codex = str(codex)
        self.cwd = cwd
        return self

    def attach(self, session):
        self.session = session

    def close(self):
        self.rpc.dead = True

    def spawn(self, store, cfg, job, prompt):
        def run():
            try:
                worker.run_app_endpoint(store, cfg, job['number'], job['app_claim'], prompt,
                                        server_factory=self.factory, api=self.api)
            except Exception as exc:
                self.error = exc
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        return self

    def poll(self):
        return None if self.thread.is_alive() else 0

    def observe(self, record, directory, claim, *, active_turn=None):
        if record != self.record or claim != self.session.claim or self.rpc.dead:
            raise app.Refused('Fixture endpoint unavailable')
        with self.session.lock:
            state = copy.deepcopy(self.session.state)
            if active_turn is not None and active_turn != (state['thread'], state['active'], self.cwd):
                raise app.Refused('Fixture turn changed')
            return state

    def __enter__(self):
        self.stack.enter_context(mock.patch.object(worker, 'launch_app_endpoint', self.spawn))
        self.stack.enter_context(mock.patch.object(app, 'observe_endpoint', self.observe))
        self.stack.enter_context(mock.patch.object(app, 'process_matches',
                                                  lambda record: not self.rpc.dead))
        return self

    def __exit__(self, *exc):
        self.close()
        if self.thread is not None:
            self.thread.join(3)
            assert not self.thread.is_alive()
        self.stack.close()
        if self.error is not None:
            raise self.error


class CrashHostVersionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            'crash_host_under_test', ROOT / 'gpt2codex-app-server-worker-crash-host-test.py')
        cls.helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.helper)

    def test_version_is_reported_without_gating_fixture(self):
        for version in (b'codex-cli 0.172.0\n', b'codex-cli 0.174.0\n',
                        b'codex-cli 1.99.0-dev\n', b''):
            with self.subTest(version=version), \
                    mock.patch.object(self.helper.subprocess, 'run', return_value=mock.Mock(stdout=version)) as probe, \
                    mock.patch.object(self.helper.tempfile, 'TemporaryDirectory',
                                      side_effect=RuntimeError('fixture entry')) as scratch, \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                with self.assertRaisesRegex(RuntimeError, '^fixture entry$'):
                    self.helper.run('/test/codex', manual=False)
                probe.assert_called_once_with(['/test/codex', '--version'], check=True,
                                              capture_output=True, timeout=10)
                scratch.assert_called_once_with(prefix='app-crash-', dir=ROOT / '.tmp')
                self.assertIn(version.decode().strip() or 'nedostupná', output.getvalue())

    def test_failed_version_probe_still_reaches_fixture(self):
        with mock.patch.object(self.helper.subprocess, 'run', side_effect=OSError), \
                mock.patch.object(self.helper.tempfile, 'TemporaryDirectory',
                                  side_effect=RuntimeError('fixture entry')), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaisesRegex(RuntimeError, '^fixture entry$'):
                self.helper.run('/test/codex', manual=False)
            self.assertIn('nedostupná', output.getvalue())


class ProtocolCompatibilityTest(unittest.TestCase):
    def test_scheduling_observer_checks_exact_live_turn_without_resuming(self):
        record = {'socket': 'fixture.sock', 'endpoint': {'pid': 42}}
        snapshot = {'thread': THREAD, 'active': OTHER, 'pending': False, 'outcome': None}
        claim_id = {'fixture': True}
        for thread_id, turn_id, status, cwd in (
                (THREAD, OTHER, 'inProgress', CWD), (OTHER, OTHER, 'inProgress', CWD),
                (THREAD, THREAD, 'inProgress', CWD), (THREAD, OTHER, 'completed', CWD),
                (THREAD, OTHER, 'inProgress', '/other')):
            with self.subTest(thread=thread_id, turn=turn_id, status=status, cwd=cwd):
                client = mock.MagicMock()
                client.recv.side_effect = [json.dumps(reply) for reply in (
                    {'id': 1, 'result': snapshot}, {'id': 2, 'result': {}},
                    {'id': 3, 'result': {'thread': {'id': thread_id, 'cwd': cwd,
                                                   'turns': [{'id': turn_id, 'status': status}]}}})]
                connect = mock.Mock(return_value=contextlib.nullcontext(client))
                peer = mock.Mock()
                peer.getsockopt.return_value = struct.pack('3i', 42, os.getuid(), os.getgid())
                fake_modules = {'websockets.sync.client': types.SimpleNamespace(unix_connect=connect),
                                'websockets.exceptions': types.SimpleNamespace(WebSocketException=OSError)}
                with mock.patch.dict(sys.modules, fake_modules), \
                        mock.patch.object(app, 'binding_ok', return_value=True), \
                        mock.patch.object(app.socket, 'socket', return_value=contextlib.nullcontext(peer)):
                    if (thread_id, turn_id, status, cwd) == (THREAD, OTHER, 'inProgress', CWD):
                        self.assertEqual(app.observe_endpoint(record, Path(CWD), claim_id,
                                                              active_turn=(THREAD, OTHER, CWD)), snapshot)
                    else:
                        with self.assertRaises(app.Refused):
                            app.observe_endpoint(record, Path(CWD), claim_id, active_turn=(THREAD, OTHER, CWD))
                self.assertEqual([json.loads(call.args[0])['method'] for call in client.send.call_args_list],
                                 ['queue/observe', 'initialize', 'thread/read'])

    def test_project_server_initializes_using_protocol_without_cli_version_probe(self):
        for agent in ('codex/0.172.0', 'codex/0.174.0', 'codex/1.99.0-dev'):
            rpc = MemoryRpc()
            initialize_result = {'userAgent': agent, 'futureCapabilities': {'any': True}}
            with self.subTest(agent=agent), \
                    mock.patch.object(rpc, 'call', side_effect=[initialize_result, {'account': {'type': 'chatgpt'}}]) as call, \
                    mock.patch.object(app.subprocess, 'run') as version, \
                    mock.patch.object(app.subprocess, 'Popen') as launch, \
                    mock.patch.object(app, 'RpcTrace'), mock.patch.object(app, 'StdioRpc', return_value=rpc), \
                    mock.patch.object(app.threading, 'Thread'):
                server = app.ProjectServer('/test/codex', CWD, None, None, serve=False)
                self.addCleanup(server.close)
                self.assertEqual(server.init_result, initialize_result)
                self.assertEqual(call.call_args_list, [
                    mock.call('initialize', app.INIT), mock.call('account/read', {'refreshToken': False})])
                self.assertEqual(rpc.calls, [('initialized', {})])
                version.assert_not_called()
                self.assertEqual(launch.call_args.args[0][:4], ['/test/codex', 'app-server', '--listen', 'stdio://'])

    def test_missing_initialize_field_identifies_handshake(self):
        rpc = mock.Mock()
        rpc.call.return_value = {'extra': True}
        with self.assertRaisesRegex(app.ProtocolError, 'initialize: missing userAgent'):
            app.initialize(rpc)
        rpc.notify.assert_not_called()

    def test_optional_response_and_event_fields_preserve_thread_and_turn(self):
        rpc = MemoryRpc()
        call = rpc.call
        sandbox = {'type': 'named', 'mode': 'read-only', 'name': 'fixture',
                   'definition': {'extends': ':read-only'}, 'networkAccess': False}
        reports = []
        session = app.Session(rpc, CWD, sandbox, {}, lambda _: None,
                              lambda text: reports.append(text) or True)

        def extra_fields(method, params):
            if method == 'thread/resume':
                result = copy.deepcopy(call('thread/start', session.thread_policy()))
            else:
                result = copy.deepcopy(call(method, params))
            result['futureMetadata'] = {'new': True}
            if method in ('thread/start', 'thread/resume'):
                result['thread']['futureMetadata'] = 'ignored'
                result['activePermissionProfile']['label'] = 'optional metadata'
            return result

        with mock.patch.object(rpc, 'call', side_effect=extra_fields):
            session.initialize()
            session.new_thread()
            turn = session.start([{'type': 'text', 'text': 'fixture'}], origin='queue')['turn']['id']
            session.operator('thread/resume', {'threadId': THREAD})
            session.event({'method': 'future/notification', 'params': ['unrecognized', 'shape']})
            terminal = event(turn, text='report')
            terminal['params']['turn']['items'][0]['futureMetadata'] = True
            terminal['params']['turn']['futureMetadata'] = True
            session.event(terminal)
        self.assertEqual(reports, ['report'])
        self.assertEqual(session.state['thread'], THREAD)
        self.assertEqual(session.state['turns'], [{'id': turn, 'origin': 'queue', 'outcome': 'completed'}])

    def test_named_profile_resume_rejects_changed_filesystem_identity(self):
        rpc = MemoryRpc()
        sandbox = {'type': 'named', 'mode': 'read-only', 'name': 'fixture',
                   'definition': {'extends': ':read-only'}, 'networkAccess': False}
        session = app.Session(rpc, CWD, sandbox, None, lambda _: None, lambda _: None)
        session.new_thread()
        result = rpc.call('thread/start', session.thread_policy())
        result['activePermissionProfile']['extends'] = ':workspace'
        with mock.patch.object(rpc, 'call', return_value=result):
            with self.assertRaisesRegex(app.Refused, 'thread/resume:.*filesystem permission profile'):
                session.operator('thread/resume', {'threadId': THREAD})
        self.assertTrue(session.lost)
        self.assertEqual(session.state['thread'], THREAD)

    def test_security_sensitive_response_changes_fail_before_turn(self):
        sandbox = app.policy_for('workspace-write', CWD, {
            'directories': {'tmp': ['/test/task-tmp'], 'log': ['/test/task-log']}}, None)
        for field, value, reason in (
                ('approvalPolicy', 'on-request', 'approval policy'),
                ('approvalsReviewer', None, 'approval policy'),
                ('cwd', '/elsewhere', 'project'),
                ('sandbox', {**sandbox, 'networkAccess': 0}, 'network access'),
                ('sandbox', {**sandbox, 'writableRoots': ['/elsewhere']}, 'filesystem roots'),
                ('sandbox', {**sandbox, 'excludeSlashTmp': 1}, 'filesystem roots')):
            rpc = MemoryRpc(sandbox=sandbox)
            session = app.Session(rpc, CWD, sandbox, None, lambda _: None, lambda _: None)
            result = rpc.call('thread/start', {})
            result[field] = value
            with self.subTest(field=field, value=value), mock.patch.object(rpc, 'call', return_value=result) as call:
                with self.assertRaisesRegex(app.Refused, f'thread/start:.*{reason}'):
                    session.new_thread()
                self.assertIsNone(session.state['thread'])
                self.assertEqual(call.call_args.args[0], 'thread/start')

    def test_unsupported_rpc_names_method_and_code_without_wire_message(self):
        with mock.patch.object(app.threading, 'Thread'):
            rpc = app.StdioRpc(mock.Mock())

        for code, message, reason in (
                (-32601, 'sensitive detail', 'method unavailable'),
                (-32600, 'Invalid request: unknown variant `turn/steer`, expected sensitive detail',
                 'method unavailable'),
                (-32600, 'Invalid request: unknown variant `other`, expected sensitive detail',
                 'request rejected'),
                (-32602, 'sensitive detail', 'parameters rejected')):
            def respond(request):
                rpc.pending[request['id']].put_nowait({
                    'id': request['id'], 'error': {'code': code, 'message': message}})

            with self.subTest(code=code, reason=reason), mock.patch.object(rpc, 'send', side_effect=respond):
                with self.assertRaisesRegex(app.RpcRejected, rf'^App-server turn/steer: {reason} \({code}\)$'):
                    rpc.call('turn/steer', {})

    def test_incompatible_terminal_status_cannot_finalize_an_active_turn(self):
        rpc = MemoryRpc()
        session = app.Session(rpc, CWD, READ_ONLY, None, lambda _: None, lambda _: None)
        session.new_thread()
        turn = session.start([{'type': 'text', 'text': 'fixture'}], origin='queue')['turn']['id']
        with self.assertRaisesRegex(app.ProtocolError, 'turn/completed: unsupported terminal status'):
            session.event(event(turn, 'futureStatus'))
        self.assertEqual(session.state['active'], turn)
        self.assertIsNone(session.state['outcome'])


class WorkerTest(unittest.TestCase):
    def test_fifo_reservation_and_capacity_without_canary(self):
        jobs = [claim(1, 'reserved', 'waiting_limit'), claim(2, 'reserved'),
                claim(3, 'alpha'), claim(4, 'alpha'), claim(5, 'beta'), claim(6, 'over-capacity')]
        store = MemoryStore(Path('/test'), jobs)
        cfg = {'execution_backend': app.BACKEND, 'project_parallel_capacity': 2, 'worker_hostname': 'fixture'}
        pool = mock.Mock()
        pool.submit.side_effect = lambda *args: mock.Mock()
        inflight = {}
        with mock.patch.object(worker, 'worker_event'):
            worker._dispatch_parallel(mock.Mock(), store, cfg, pool, inflight,
                                      list(reversed([(j['number'], j) for j in jobs[1:]])))
        self.assertEqual(set(inflight), {'alpha', 'beta'})
        self.assertEqual([entry[0] for entry in inflight.values()], [3, 5])
        self.assertEqual(store.state['jobs']['2']['block']['code'], 'claim_unverified')
        self.assertEqual(store.state['jobs']['4']['queue_wait']['code'], 'project_fifo')
        self.assertEqual(store.state['jobs']['6']['queue_wait']['code'], 'capacity')
        with self.assertRaisesRegex(worker.QueueError, 'project_busy'):
            worker.check_claim_order(store.load(), 2, 'reserved', app.BACKEND, cfg)

    def test_issue_92_queued_successor_is_admitted_once_after_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            temp = str(root)
            store = worker.Store.__new__(worker.Store)
            store.tmp_dir = store.log_dir = store.state_dir = root
            store.file, store.lockfile = root / 'state.json', root / 'state.lock'
            cfg = {'execution_backend': app.BACKEND, 'worker_hostname': 'fixture', 'codex_bin': '/usr/bin/true',
                   '_runtime': {'generation': 'fixture-generation'},
                   'project_roots': {'gpt2codex': temp}}
            snapshot = {'thread': THREAD, 'active': OTHER, 'pending': False, 'outcome': None,
                        'turns': [{'id': OTHER, 'outcome': None}]}
            old = {**claim(90, 'gpt2codex', 'running'), 'started_at': 1, 'thread_id': THREAD, 'title': 'Fixture',
                   'worker_host': 'fixture', 'app_turn_state': snapshot,
                   'handoff_nonce': 'b' * 32, 'handoff_version': 1,
                   'artifact_root': temp, 'app_root': worker.app_root_identity(temp),
                   'app_sandbox': READ_ONLY, 'app_console': {'endpoint': {'pid': 42}}}
            old['app_claim'] = worker.app_claim_binding(old)
            ready = {**claim(91, 'gpt2codex'), 'title': 'Fixture', 'mode': 'workspace-write',
                     'worker_host': 'fixture', 'runtime_generation': 'fixture-generation',
                     'workspace_binding': {'fixture': True}}
            stale_block = {'code': 'project_busy', 'at': 1,
                           'message': 'Projekt má dříve převzatou úlohu s neověřeným výsledkem.'}
            with store.lock():
                store.save({'version': 1, 'jobs': {'90': old, '91': {**ready, 'block': stale_block}}})
            pool = mock.Mock()
            future = Future()
            pool.submit.return_value = future
            inflight = {'gpt2codex': (90, future)}
            attempted = set()

            def poll():
                worker.run_approved(mock.Mock(), store, cfg, pool=pool,
                                    inflight=inflight, attempted=attempted)
                return store.load()['jobs']['91']

            with mock.patch.object(worker, 'worker_event') as event_log, \
                    mock.patch.object(app, 'observe_endpoint', return_value=snapshot) as observe, \
                    contextlib.redirect_stderr(io.StringIO()) as events:
                # Reading a v1 state with a legacy block alone preserves it.
                self.assertEqual(worker.scheduling_view(store.load()['jobs']['91'])['display_status'], 'blocked')
                queued = poll()
                self.assertEqual(poll(), queued)
                self.assertEqual({k: v for k, v in queued.items() if k != 'queue_wait'}, ready)
                self.assertEqual(queued['queue_wait']['issue'], 90)
                self.assertIn('Čeká na dokončení #90', queued['queue_wait']['message'])
                observe.assert_called_with(old['app_console'], root, old['app_claim'],
                                           active_turn=(THREAD, OTHER, temp))
                event_log.assert_called_once_with(store, 'queued', 91, app.BACKEND)
                self.assertEqual(events.getvalue().count('QUEUED #91'), 1)
                pool.submit.assert_not_called()
                with contextlib.redirect_stdout(io.StringIO()) as gui:
                    worker.gui_list(store)
                rows = json.loads(gui.getvalue())
                self.assertEqual((rows[1]['status'], rows[1]['display_status']), (app.APPROVED, 'queued'))
                with contextlib.redirect_stdout(io.StringIO()) as cli:
                    worker.show_jobs(store)
                self.assertIn('Čeká na dokončení #90', cli.getvalue())
                self.assertIn(app.APPROVED, cli.getvalue())

                with store.lock():
                    state = store.load()
                    state['jobs']['90']['app_turn_state'] = {
                        **snapshot, 'active': None, 'outcome': 'completed',
                        'turns': [{'id': OTHER, 'outcome': 'completed'}],
                    }
                    store.save(state)
                with mock.patch.object(worker, 'publish_app_receipt'), \
                        mock.patch.object(worker, 'publish_artifacts'), mock.patch.object(worker, 'publish_handoff'):
                    self.assertEqual(worker.settle_app_job(
                        mock.Mock(), store, cfg, old, None, 'completed', worker.app_report_path(store, old)), 0)
                finished = store.load()['jobs']['90']
                self.assertEqual(finished['status'], 'done')
                self.assertEqual(finished['exit_code'], 0)
                self.assertEqual(finished['handoff']['body'], handoff.fallback_body(finished))
                poll()  # The predecessor still holds its handoff lease.
                pool.submit.assert_not_called()
                future.set_result(0)
                pool.submit.return_value = Future()
                poll()
                poll()
                pool.submit.assert_called_once()
                self.assertEqual(pool.submit.call_args.args[-2:], (91, app.BACKEND))
                run, api, store_arg, config, number, backend = pool.submit.call_args.args
                with mock.patch.object(worker, 'require_runnable_backend'), \
                        mock.patch.object(worker, 'current_policy', return_value=cfg), \
                        mock.patch.object(worker, 'validated_remote', return_value={**ready, 'task': 'Fixture'}), \
                        mock.patch.object(worker, 'managed_storage', return_value=ready['workspace_binding']), \
                        mock.patch.object(worker, 'legacy_write_options', return_value=[]), \
                        mock.patch.object(worker.rules, 'launch_check'), \
                        mock.patch.object(worker, 'app_policy', return_value=READ_ONLY), \
                        mock.patch.object(worker, 'refuse_unmanaged_app_endpoint'), \
                        mock.patch.object(worker, 'launch_app_endpoint') as launch, \
                        mock.patch.object(worker, 'watch_app_session', return_value=0):
                    self.assertEqual(run(api, store_arg, config, number, backend), 0)
                    launch.assert_called_once()
                claimed = poll()
                self.assertEqual(claimed['status'], 'running')
                self.assertNotIn('queue_wait', claimed)
                self.assertNotIn('block', claimed)
                self.assertEqual(claimed['app_claim'], worker.app_claim_binding(claimed))
                for key in ('digest', 'runtime_generation', 'worker_host', 'backend', 'mode', 'workspace_binding'):
                    self.assertEqual(claimed[key], ready[key])
                with mock.patch.object(worker, 'publish_app_receipt'), \
                        mock.patch.object(worker, 'publish_artifacts'), mock.patch.object(worker, 'publish_handoff'):
                    worker.finalize_job(api, store, cfg, 91, 'done', 0, None)
                pool.submit.return_value.set_result(0)
                self.assertEqual(poll()['status'], 'done')
                pool.submit.assert_called_once()

    def test_waiting_approval_cannot_survive_digest_or_generation_change(self):
        queued = {**claim(91, 'gpt2codex'), 'queue_wait': {'code': 'capacity'},
                  'worker_host': 'fixture', 'runtime_generation': 'old'}
        cfg = {'worker_hostname': 'fixture', '_runtime': {'generation': 'new'}}
        store = MemoryStore(Path('/test'), [queued])
        with mock.patch.object(worker, 'require_runnable_backend'):
            with self.assertRaisesRegex(worker.QueueError, 'runtime generation; approve again'):
                worker._execute_claimed(mock.Mock(), store, cfg, 91, app.BACKEND, None, 'gpt2codex')
        self.assertEqual(store.load()['jobs']['91']['status'], 'pending')
        self.assertNotIn('queue_wait', store.load()['jobs']['91'])

        store = MemoryStore(Path('/test'), [queued])
        api = mock.Mock()
        api.issues.return_value = [{'number': 91}]
        edited = {**queued, 'digest': 'b' * 64, 'title': 'Fixture', 'author': 'fixture'}
        with mock.patch.object(worker, 'remote_item', return_value=edited):
            worker.scan(api, store, cfg)
        self.assertEqual(store.load()['jobs']['91']['status'], 'stale')
        self.assertNotIn('queue_wait', store.load()['jobs']['91'])
        self.assertEqual(store.load()['jobs']['91']['digest'], queued['digest'])

    def test_unverified_predecessor_blocks_queued_successor_once(self):
        snapshot = {'thread': THREAD, 'active': OTHER, 'pending': False, 'outcome': None,
                    'turns': [{'id': OTHER, 'outcome': None}]}
        cfg = {'execution_backend': app.BACKEND, 'worker_hostname': 'fixture'}
        for status, response in (
                ('unknown', snapshot), ('stale', snapshot), ('waiting_limit', snapshot),
                ('running', ProcessLookupError()), ('running', FileNotFoundError()),
                ('running', {**snapshot, 'thread': OTHER}),
                ('running', {**snapshot, 'active': THREAD}),
                ('running', {**snapshot, 'active': None, 'outcome': 'completed'})):
            with self.subTest(status=status, response=type(response).__name__):
                old = {**claim(90, 'gpt2codex', status), 'started_at': 1,
                       'app_turn_state': snapshot, 'thread_id': THREAD, 'worker_host': 'fixture',
                       'app_claim': {'fixture': True}, 'app_console': {'endpoint': {'pid': 42}}}
                ready = {**claim(91, 'gpt2codex'), 'queue_wait': {'code': 'project_busy'}}
                store = MemoryStore(Path('/test'), [old, ready])
                with mock.patch.object(worker, 'worker_event') as events, \
                        mock.patch.object(worker, 'verify_app_job', return_value=CWD), \
                        mock.patch.object(app, 'observe_endpoint', side_effect=[response, response]):
                    for _ in range(2):
                        worker._dispatch_parallel(mock.Mock(), store, cfg, mock.Mock(),
                                                  {'gpt2codex': (90, Future())}, worker._approved_jobs(store))
                    events.assert_called_once_with(store, 'blocked', 91, app.BACKEND)
                successor = store.load()['jobs']['91']
                self.assertEqual(successor['status'], app.APPROVED)
                self.assertEqual(successor['block']['code'], 'claim_unverified')
                self.assertNotIn('queue_wait', successor)
                self.assertEqual(store.load()['jobs']['90'], old)

    def test_legacy_process_and_global_lock_are_distinct_from_unknown(self):
        cfg = {'execution_backend': 'exec', 'worker_hostname': 'fixture'}
        old = {**claim(90, 'first', 'running'), 'backend': 'exec', 'started_at': 1,
               'worker_host': 'fixture', 'exec_process': {'pid': 42, 'exe': []}}
        ready = {**claim(91, 'second', 'approved'), 'backend': 'exec'}
        store = MemoryStore(Path('/test'), [old, ready])
        future, pool = Future(), mock.Mock()
        inflight = {None: (90, future)}
        with mock.patch.object(worker, 'worker_event'), \
                mock.patch.object(app, 'process_matches', side_effect=[True, False]):
            worker._dispatch_parallel(mock.Mock(), store, cfg, pool, inflight, worker._approved_jobs(store))
            self.assertEqual(store.load()['jobs']['91']['queue_wait']['issue'], 90)
            worker._dispatch_parallel(mock.Mock(), store, cfg, pool, inflight, worker._approved_jobs(store))
            self.assertEqual(store.load()['jobs']['91']['block']['code'], 'claim_unverified')
        pool.submit.assert_not_called()

    def test_app_handoff_is_bound_to_original_issue_and_published_once(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            job = {**claim(13, 'fixture', 'running'), 'handoff_nonce': 'b' * 32,
                   'handoff_version': 1, 'handoff_artifacts_required': True, 'artifact_root': temp}
            store = MemoryStore(path, [job])
            report = dict.fromkeys(handoff.FIELDS, [])
            report.update(issue=13, request_sha256=job['digest'], run_nonce=job['handoff_nonce'],
                          implemented=['Úloha dokončena.'], artifacts=[])
            self.assertFalse(worker.app_report(store, job, json.dumps({**report, 'issue': 99})))
            self.assertTrue(worker.app_report(store, job, json.dumps(report)))
            api = mock.Mock()
            api.issue.return_value = {'id': job['id'], 'number': 13, 'state': 'open'}
            cfg = {'worker_hostname': 'fixture'}
            session = mock.Mock(lock=threading.RLock())
            with mock.patch.object(worker, 'publish_handoff') as publish,                  mock.patch.object(worker, 'publish_artifacts'), contextlib.redirect_stdout(io.StringIO()):
                worker.settle_app_job(api, store, cfg, job, session, 'completed', worker.app_report_path(store, job))
            saved = store.state['jobs']['13']
            self.assertEqual(saved['status'], 'done')
            self.assertEqual(saved['handoff']['report_diagnostic'], 'structured_report')
            self.assertTrue(session.closed)
            publish.assert_called_once()
            api.close.assert_called_once_with(13)

    def test_missing_optional_transport_does_not_disable_exec(self):
        unavailable = app.AppServerError('Missing Python transport')
        with mock.patch.object(app, 'transport_module', side_effect=unavailable), \
                mock.patch.object(worker.dispatch, 'require_legacy_launch_allowed'):
            worker.require_runnable_backend('exec')
            self.assertEqual(worker.execution_backend({}), 'project-screen')
            with self.assertRaisesRegex(worker.QueueError, 'Missing Python transport'):
                worker.require_runnable_backend(app.BACKEND)

    def test_terminal_status_releases_capacity_and_keeps_issue_open(self):
        job = {**claim(13, 'fixture', 'running'), 'app_turn_state': {'outcome': 'waiting_limit'}}
        with tempfile.TemporaryDirectory() as temp:
            store = MemoryStore(Path(temp), [job])
            api = mock.Mock()
            with contextlib.redirect_stdout(io.StringIO()):
                worker.settle_app_job(api, store, {}, job, None, 'waiting_limit', None)
            self.assertEqual(store.state['jobs']['13']['status'], 'waiting_limit')
            api.close.assert_not_called()
            self.assertTrue(worker.unresolved_claim(store.state['jobs']['13']))


class CrashMatrix(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(scratch).resolve()
        self.cfg = {'project_roots': {'fixture': str(root)}, 'worker_hostname': 'fixture'}
        self.job = {**claim(13, 'fixture', 'running'), 'handoff_nonce': 'b' * 32,
                    'handoff_version': 1, 'handoff_artifacts_required': True,
                    'worker_host': 'fixture', 'artifact_root': str(root), 'app_sandbox': READ_ONLY,
                    'app_root': worker.app_root_identity(root)}
        self.job['app_claim'] = worker.app_claim_binding(self.job)
        self.store = MemoryStore(root, [self.job])
        self.api = mock.Mock()
        self.api.issue.return_value = {'id': self.job['id'], 'number': 13, 'state': 'open'}
        self.rpc = MemoryRpc(str(root))
        self.endpoint = self.enterContext(InMemoryEndpoint(self.rpc, self.api))
        self.endpoint.factory('/fake/codex', str(root), root, root, independent=True)
        self.session, self.report = worker.app_session(self.api, self.store, self.cfg, self.job, self.endpoint)
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def job_state(self):
        return self.store.load()['jobs']['13']

    def start(self):
        self.session.new_thread()
        return self.session.start([{'type': 'text', 'text': 'fixture'}], origin='queue')['turn']['id']

    def assert_starts(self, count):
        self.assertEqual(sum(m == 'turn/start' for m, _ in self.rpc.calls), count)

    def test_before_start_intent(self):
        self.session.new_thread()
        self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 2)
        self.assertEqual(self.job_state()['app_recovery_diagnostic'], 'no_durable_start_intent')
        self.assert_starts(0)

    def test_intent_before_send(self):
        self.session.new_thread()
        self.session.state['pending'] = True
        with self.session.lock:
            self.session.save()
        self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 2)
        self.assertEqual(self.job_state()['app_recovery_diagnostic'], 'turn_id_not_durable')
        self.assert_starts(0)

    def test_late_ack_leaves_ambiguous_claim_reserved(self):
        self.session.new_thread()
        call = self.rpc.call

        def delayed(method, params):
            result = call(method, params)
            if method == 'turn/start':
                self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 2)
            return result

        with mock.patch.object(self.rpc, 'call', side_effect=delayed):
            turn = self.session.start([{'type': 'text', 'text': 'fixture'}], origin='queue')['turn']['id']
        self.session.event(event(turn, 'failed'))
        self.assertEqual(self.job_state()['status'], 'unknown')
        self.assertTrue(worker.unresolved_claim(self.job_state()))
        self.api.comment.assert_not_called()
        self.assert_starts(1)

    def test_after_send_before_ack(self):
        self.rpc.reject = app.AppServerError('fixture lost ACK')
        with self.assertRaises(app.AppServerError):
            self.start()
        self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 2)
        self.assertEqual(self.job_state()['app_recovery_diagnostic'], 'turn_id_not_durable')
        self.assert_starts(1)

    def test_after_ack_before_durable_turn(self):
        checkpoint = self.session.checkpoint

        def fail_after_ack(snapshot):
            if snapshot.get('active'):
                raise OSError('fixture checkpoint loss')
            checkpoint(snapshot)

        self.session.checkpoint = fail_after_ack
        with self.assertRaises(OSError):
            self.start()
        self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 2)
        self.assertEqual(self.job_state()['app_recovery_diagnostic'], 'turn_id_not_durable')
        self.assert_starts(1)

    def test_new_worker_observes_active_turn_and_outage_steering(self):
        turn = self.start()
        self.session.operator('turn/steer', {'threadId': THREAD, 'expectedTurnId': turn,
                                            'input': [{'type': 'text', 'text': 'fixture follow-up'}]})
        observed = []
        report = dict.fromkeys(handoff.FIELDS, [])
        report.update(issue=13, request_sha256=self.job['digest'], run_nonce=self.job['handoff_nonce'],
                      implemented=['Dokončeno.'], artifacts=[])

        def observe(record, directory, claim):
            state = self.endpoint.observe(record, directory, claim)
            observed.append(state)
            self.session.event(event(OTHER, text='wrong turn'))
            self.session.event(event(turn, thread=OTHER, text='wrong thread'))
            self.assertEqual(self.job_state()['app_turn_state']['active'], turn)
            return state

        def finish(_):
            completed = event(turn, text=json.dumps(report))
            completed['params']['futureMetadata'] = {'sequence': 1}
            self.session.event(completed)

        with mock.patch.object(app, 'observe_endpoint', side_effect=observe), \
                mock.patch.object(worker.time, 'sleep', side_effect=finish), \
                mock.patch.object(worker, 'publish_handoff') as publish:
            self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 0)
        self.assertEqual((observed[0]['thread'], observed[0]['active'], observed[0]['operator_actions']),
                         (THREAD, turn, 1))
        final = self.job_state()
        self.assertEqual(final['thread_id'], THREAD)
        self.assertEqual(final['app_turn_state']['turns'], [
            {'id': turn, 'origin': 'queue', 'outcome': 'completed'}])
        self.assertEqual(final['handoff']['report_diagnostic'], 'structured_report')
        self.assert_starts(1)
        self.assertEqual(sum(m == 'thread/start' for m, _ in self.rpc.calls), 1)
        publish.assert_called_once()

    def test_terminal_while_worker_absent_is_finalized_from_endpoint_checkpoint(self):
        turn = self.start()
        self.assertEqual(self.job_state()['status'], 'running')
        self.session.event(event(turn, 'failed'))
        self.assertEqual(self.job_state()['status'], 'running')
        with mock.patch.object(app, 'observe_endpoint') as observe, \
                mock.patch.object(worker, 'publish_handoff'):
            self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 1)
        observe.assert_not_called()
        self.assertEqual(self.job_state()['app_turn_state']['turns'][-1]['id'], turn)
        self.assert_starts(1)

    def test_terminal_text_does_not_mask_valid_report_from_exact_turn_history(self):
        turn = self.start()
        report = dict.fromkeys(handoff.FIELDS, [])
        report.update(issue=13, request_sha256=self.job['digest'], run_nonce=self.job['handoff_nonce'],
                      implemented=['Dokončeno.'], artifacts=[])
        text = json.dumps(report)
        self.rpc.history = [event(OTHER, text=text)['params']['turn'],
                            event(turn, text=text)['params']['turn']]
        self.session.event(event(turn, text='Terminal summary outside the schema.'))
        self.assertTrue(self.report.is_file())
        self.assertEqual(self.job_state()['app_turn_state']['outcome'], 'completed')
        with mock.patch.object(worker, 'publish_handoff') as publish:
            self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 0)
        self.assertEqual(self.job_state()['handoff']['report_diagnostic'], 'structured_report')
        publish.assert_called_once()
        self.assert_starts(1)

    def test_missing_answer_never_uses_another_turns_report(self):
        turn = self.start()
        report = dict.fromkeys(handoff.FIELDS, [])
        report.update(issue=13, request_sha256=self.job['digest'], run_nonce=self.job['handoff_nonce'],
                      implemented=['Dokončeno.'], artifacts=[])
        self.rpc.history = [event(OTHER, text=json.dumps(report))['params']['turn']]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.session.event(event(turn))
        self.assertIn('missing_final_answer', output.getvalue())
        self.assertFalse(self.report.exists())
        self.assertEqual(self.job_state()['app_turn_state']['outcome'], 'completed')
        with mock.patch.object(worker, 'publish_handoff') as publish:
            self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 0)
        finished = self.job_state()
        self.assertEqual(finished['status'], 'done')
        self.assertEqual(finished['handoff']['body'], handoff.fallback_body(finished))
        publish.assert_called_once()
        self.api.close.assert_called_once_with(13)
        self.assert_starts(1)

    def test_rejected_report_falls_back_without_reopening_completed_turn(self):
        turn = self.start()
        report = dict.fromkeys(handoff.FIELDS, [])
        report.update(issue=13, request_sha256=self.job['digest'], run_nonce=self.job['handoff_nonce'],
                      implemented=['Dokončeno.\nVíce řádků.'], artifacts=[])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.session.event(event(turn, text=json.dumps(report)))
        self.assertIn('text_syntax:implemented:0', output.getvalue())
        self.assertFalse(self.report.exists())
        self.assertEqual(self.job_state()['app_turn_state']['turns'][-1]['outcome'], 'completed')
        with mock.patch.object(worker, 'publish_handoff') as publish:
            self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 0)
        finished = self.job_state()
        self.assertEqual(finished['status'], 'done')
        self.assertEqual(finished['handoff']['report_diagnostic'], 'report_rejected:report_missing')
        self.assertEqual(finished['handoff']['body'], handoff.fallback_body(finished))
        publish.assert_called_once()
        self.assert_starts(1)

    def test_partial_report_keeps_safe_detail_after_worker_recovery(self):
        turn = self.start()
        report = dict.fromkeys(handoff.FIELDS, [])
        report.update(issue=13, request_sha256=self.job['digest'], run_nonce=self.job['handoff_nonce'],
                      implemented=['Dokončeno.', 'Odmítnutá\npoložka.'], artifacts=[])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.session.event(event(turn, text=json.dumps(report)))
        diagnostic = 'structured_report_partial:text_syntax:implemented:1'
        self.assertIn(diagnostic, output.getvalue())
        self.assertTrue(self.report.is_file())
        self.assertEqual(self.job_state()['app_turn_state']['outcome'], 'completed')
        with mock.patch.object(worker, 'publish_handoff') as publish:
            self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 0)
        finished = self.job_state()
        self.assertEqual(finished['status'], 'done')
        self.assertEqual(finished['handoff']['report_diagnostic'], diagnostic)
        self.assertIn(r'Dokončeno\.', finished['handoff']['body'])
        self.assertNotIn('Odmítnutá', finished['handoff']['body'])
        publish.assert_called_once()
        self.assert_starts(1)

    def test_report_write_error_preserves_verified_completion(self):
        turn = self.start()
        report = dict.fromkeys(handoff.FIELDS, [])
        report.update(issue=13, request_sha256=self.job['digest'], run_nonce=self.job['handoff_nonce'],
                      implemented=['Dokončeno.'], artifacts=[])
        with mock.patch.object(worker.os, 'replace', side_effect=OSError), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.session.event(event(turn, text=json.dumps(report)))
        self.assertIn('report_write', output.getvalue())
        self.assertEqual(list(self.report.parent.glob(self.report.name + '*')), [])
        self.assertEqual(self.job_state()['app_turn_state']['outcome'], 'completed')
        with mock.patch.object(worker, 'publish_handoff'):
            self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 0)
        finished = self.job_state()
        self.assertEqual(finished['handoff']['body'], handoff.fallback_body(finished))

    def test_dev_checkout_change_preserves_active_claim_but_requires_new_admission(self):
        bundle = self.store.tmp_dir / 'dev-checkout'
        bundle.mkdir()
        for module in worker.runtime.MODULES:
            (bundle / module).write_text('# test bundle\n')
        self.cfg.update(runtime_mode='dev', runtime_paths={'dev': {
            'bridge_cli': sys.executable, 'queue_dir': str(bundle), 'gui': sys.executable}})
        self.cfg['_runtime'] = worker.runtime.selection(self.cfg)
        self.job['runtime_generation'] = self.cfg['_runtime']['generation']
        self.job['app_claim'] = worker.app_claim_binding(self.job)
        state = self.store.load()
        state['jobs']['13'] = self.job
        self.store.save(state)
        self.session, self.report = worker.app_session(self.api, self.store, self.cfg, self.job, self.endpoint)
        report = dict.fromkeys(handoff.FIELDS, [])
        report.update(issue=13, request_sha256=self.job['digest'], run_nonce=self.job['handoff_nonce'],
                      implemented=['Dokončeno.'], artifacts=[])
        bind_runtime = worker.bind_runtime
        with mock.patch.object(worker, 'bind_runtime', side_effect=lambda cfg: bind_runtime(cfg, require_local=False)), \
                mock.patch.object(app, 'observe_endpoint', side_effect=self.endpoint.observe) as observe, \
                mock.patch.object(worker, 'publish_handoff') as publish:
            turn = self.start()
            (bundle / worker.runtime.APP_SERVER).write_text('# test bundle edited during the turn\n')
            newer = bind_runtime(self.cfg, require_local=False)
            self.assertNotEqual(newer['_runtime']['generation'], self.job['runtime_generation'])
            with self.assertRaisesRegex(worker.QueueError, 'Runtime build changed'):
                worker.verify_app_job(self.cfg, self.store, self.job_state())
            self.assertEqual(worker.verify_app_job(self.cfg, self.store, self.job_state(), observe=True),
                             self.job['artifact_root'])
            with mock.patch.object(worker.time, 'sleep', side_effect=lambda _: self.session.event(
                    event(turn, text=json.dumps(report)))):
                self.assertEqual(worker.resume_app_job(self.api, self.store, newer, 13), 0)
        observe.assert_called_once()
        publish.assert_called_once()
        self.assertEqual(self.job_state()['app_turn_state']['turns'],
                         [{'id': turn, 'origin': 'queue', 'outcome': 'completed'}])
        self.assert_starts(1)

    def test_poll_failure_still_schedules_original_running_claim(self):
        self.start()
        pool = mock.Mock()
        inflight = {}
        with mock.patch.object(worker, 'scan', side_effect=worker.QueueError('Runtime build changed')):
            with self.assertRaisesRegex(worker.QueueError, 'Runtime build changed'):
                worker.watch_poll(self.api, self.store, self.cfg, pool, inflight)
        pool.submit.assert_called_once_with(
            worker.run_app_recovery_logged, self.api, self.store, self.cfg, 13)
        self.assertIn('fixture', inflight)
        self.assert_starts(1)

    def test_restart_after_outbox_commit_only_publishes_pending_output(self):
        turn = self.start()
        self.session.event(event(turn, 'failed'))
        with mock.patch.object(worker, 'publish_app_receipt', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                worker.resume_app_job(self.api, self.store, self.cfg, 13)
        saved = self.job_state()
        self.assertEqual((saved['status'], saved['handoff']['phase'], saved['app_receipt']),
                         ('failed', 'pending', 'pending'))
        self.api.actor_id.return_value = 1
        self.api.issue_comments.return_value = []
        worker.reconcile_handoffs(self.api, self.store, self.cfg)
        worker.reconcile_handoffs(self.api, self.store, self.cfg)
        self.assertEqual(self.job_state()['handoff']['phase'], 'published')
        bodies = [call.args[1] for call in self.api.comment.call_args_list]
        self.assertEqual(bodies.count(saved['handoff']['body']), 1)
        self.api.close.assert_called_once_with(13)
        self.assert_starts(1)

    def test_terminal_checkpoint_survives_endpoint_loss(self):
        turn = self.start()
        self.session.event(event(OTHER, 'failed'))
        self.session.event(event(turn, 'failed'))
        self.endpoint.close()
        with mock.patch.object(worker, 'publish_handoff') as publish:
            self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 1)
            worker.resume_app_job(self.api, self.store, self.cfg, 13)
        publish.assert_called_once()
        self.assertEqual(self.job_state()['status'], 'failed')
        self.assert_starts(1)

    def test_interrupted_and_rate_results_keep_the_claim(self):
        turn = self.start()
        self.session.event(event(OTHER, 'failed', error='rateLimitExceeded'))
        self.session.event(event(turn, 'interrupted'))
        self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 0)
        self.assertEqual(self.job_state()['status'], 'interrupted')
        self.assertTrue(worker.unresolved_claim(self.job_state()))

    def test_codex_process_loss_is_not_worker_loss(self):
        self.start()
        self.endpoint.close()
        self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 2)
        self.assertEqual(self.job_state()['app_recovery_diagnostic'], 'original_app_server_process_lost')
        self.assert_starts(1)

    def test_gui_distinguishes_unavailable_endpoint_from_unverified_identity(self):
        self.start()
        state = self.store.load()
        job = state['jobs']['13']
        job['status'] = 'unknown'
        job['app_console']['inode'] = [1, 2]
        for reason, phase in (
                ('original_app_server_process_lost', 'app_server_endpoint_unavailable'),
                ('original_claim_policy_changed', 'app_server_identity_unverified')):
            with self.subTest(reason=reason):
                job['app_recovery_diagnostic'] = reason
                self.store.save(state)
                with contextlib.redirect_stdout(io.StringIO()) as output, \
                        mock.patch.object(worker, 'app_console_target') as target:
                    worker.gui_activity(self.store, self.cfg)
                row, = json.loads(output.getvalue())
                self.assertEqual((row['phase'], row['runtime_verified']), (phase, False))
                self.assertEqual((row['turns_started'], row['turns_completed']), (1, 0))
                target.assert_not_called()

    def test_observer_rpc_requires_exact_claim_and_exposes_only_checkpoint(self):
        turn = self.start()
        proxy = app.TuiProxy.__new__(app.TuiProxy)
        proxy.lock = threading.Lock()
        proxy.clients = set()
        proxy.connections = set()
        proxy.closing = False
        proxy.trace = None
        proxy.closed_errors = (ValueError,)
        proxy.get_session = lambda: self.session
        conn = mock.MagicMock()
        conn.socket.getsockopt.return_value = struct.pack('3i', os.getpid(), os.getuid(), os.getgid())
        conn.__iter__.return_value = iter(json.dumps({
            'id': number, 'method': 'queue/observe', 'params': {'claim': digest},
        }) for number, digest in enumerate(('wrong', self.job['app_claim'])))
        # A half-written in-memory state cannot be returned to a Worker.
        with self.session.lock:
            self.session.state['active'] = OTHER
        proxy.handle(conn)
        denied, accepted = (json.loads(row.args[0]) for row in conn.send.call_args_list)
        self.assertIn('error', denied)
        self.assertEqual(accepted['result']['active'], turn)
        self.assertEqual(accepted['result'], self.job_state()['app_turn_state'])
        self.assert_starts(1)

    def test_stale_claim_and_replaced_root_are_rejected(self):
        self.start()
        with mock.patch.object(worker, 'app_root_identity', return_value=[1, 2]):
            self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 2)
        self.assertEqual(self.job_state()['app_recovery_diagnostic'], 'original_claim_policy_changed')
        state = self.store.load()
        state['jobs']['13'].update(status='running', digest='c' * 64)
        self.store.save(state)
        self.assertEqual(worker.resume_app_job(self.api, self.store, self.cfg, 13), 2)
        self.assertEqual(self.job_state()['app_recovery_diagnostic'], 'original_claim_policy_changed')
        self.assert_starts(1)

    def test_fake_socket_and_process_generation_mismatches(self):
        root = self.store.tmp_dir
        directory = root / 'app-fixture'
        path = directory / 'rpc.sock'
        self_pid = os.getpid()
        record = app.endpoint_generation(self_pid)
        identity = {'endpoint': record, 'server': record, 'socket': str(path), 'inode': [1, 2]}

        def validate(parent_mode, socket_mode, *, uid=os.getuid(), inode=2, endpoint=record):
            parent = mock.Mock(st_mode=parent_mode, st_uid=os.getuid())
            sock = mock.Mock(st_mode=socket_mode, st_uid=uid, st_dev=1, st_ino=inode)
            with mock.patch.object(Path, 'lstat', side_effect=[parent, sock]), \
                    mock.patch.object(app, 'process_matches', PROCESS_MATCHES):
                return app.binding_ok({**identity, 'endpoint': endpoint}, root)

        parent = stat.S_IFDIR | 0o700
        sock = stat.S_IFSOCK | 0o600
        self.assertTrue(validate(parent, sock))
        for field in ('pid', 'ticks', 'boot', 'pid_namespace', 'user_namespace', 'exe', 'uid', 'host'):
            with self.subTest(field=field):
                self.assertFalse(validate(parent, sock, endpoint={**record, field: -1}))
        self.assertFalse(validate(parent, sock, uid=os.getuid() + 1))
        self.assertFalse(validate(parent, sock, inode=3))
        self.assertFalse(validate(stat.S_IFLNK | 0o700, sock))
        self.assertFalse(validate(parent, stat.S_IFLNK | 0o600))
        self.assertFalse(validate(parent | 0o010, sock))
        self.assertFalse(validate(parent, sock | 0o010))


base_spec = importlib.util.spec_from_file_location('app_attachment_fixture',
                                                   ROOT / 'tests/unit/gpt2codex-github-queue-test.py')
base = importlib.util.module_from_spec(base_spec)
base_spec.loader.exec_module(base)


class AppReportRecoveryTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = worker.Store.__new__(worker.Store)
        self.store.tmp_dir = self.store.log_dir = self.store.state_dir = root
        self.store.file, self.store.lockfile = root / 'state.json', root / 'state.lock'
        self.cfg = {'project_roots': {'fixture': str(root)}, 'worker_hostname': 'fixture',
                    'allowed_authors': ['fixture'], 'repository': 'fixture/queue'}
        self.issue = {'number': 13, 'id': 113, 'title': '[g2c] fixture', 'state': 'open',
                      'user': {'login': 'fixture'},
                      'body': '### Projekt\n\nfixture\n\n### Rezim\n\nread-only\n\n### Zadani\n\nFixture.'}
        self.prompt = 'The approved Queue prompt.'
        self.job = {
            **worker.compact(worker.parse_issue(self.issue, self.cfg)),
            'status': 'waiting_report', 'backend': app.BACKEND, 'worker_host': 'fixture',
            'handoff_nonce': 'b' * 32, 'handoff_version': 1, 'handoff_artifacts_required': True,
            'artifact_root': str(root), 'app_root': worker.app_root_identity(root),
            'app_prompt_digest': worker.hashlib.sha256(self.prompt.encode()).hexdigest(),
            'thread_id': THREAD, 'app_turn_state': {
                'thread': THREAD, 'active': None, 'pending': False, 'rejected': False,
                'turns': [{'id': OTHER, 'origin': 'queue', 'outcome': 'waiting_report'}],
                'outcome': 'waiting_report',
            },
        }
        self.job['app_claim'] = worker.app_claim_binding(self.job)
        self.report = worker.app_report_path(self.store, self.job)
        self.store.save({'version': 1, 'jobs': {'13': self.job}})
        self.answer = dict.fromkeys(handoff.FIELDS, [])
        self.answer.update(issue=13, request_sha256=self.job['digest'], run_nonce=self.job['handoff_nonce'],
                           implemented=['Dokončeno.', 'Odmítnutá\npoložka.'], artifacts=[])
        self.sessions = root / 'sessions'
        self.sessions.mkdir()
        self.rollout = self.sessions / f'rollout-fixture-{THREAD}.jsonl'
        self.api = mock.Mock()
        self.api.issue.side_effect = lambda _: copy.deepcopy(self.issue)
        self.api.close.side_effect = lambda _: self.issue.update(state='closed')
        self.api.actor_id.return_value = 123
        self.api.issue_comments.return_value = []
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def write_rollout(self, *, session_thread=THREAD, complete_turn=OTHER, prompt=None, extra=()):
        records = [
            ('session_meta', {'id': session_thread, 'cwd': self.job['artifact_root']}),
            ('event_msg', {'type': 'task_started', 'turn_id': OTHER}),
            ('turn_context', {'turn_id': OTHER, 'cwd': self.job['artifact_root']}),
            ('response_item', {'type': 'message', 'role': 'user', 'content': [
                {'type': 'input_text', 'text': self.prompt if prompt is None else prompt}]}),
            ('event_msg', {'type': 'task_complete', 'turn_id': complete_turn,
                           'last_agent_message': json.dumps(self.answer)}),
            *extra,
        ]
        self.rollout.write_text(''.join(json.dumps({'type': kind, 'payload': payload}) + '\n'
                                        for kind, payload in records))
        self.rollout.chmod(0o600)

    def recover(self, api=None, *, digest=None, thread=THREAD, turn=OTHER):
        return worker.recover_app_report(api, self.store, self.cfg, 13, digest or self.job['digest'],
                                         thread, turn, self.sessions)

    def assert_preview_refused(self, reason, **expected):
        snapshot = self.store.file.read_bytes()
        with self.assertRaisesRegex(worker.QueueError, reason):
            self.recover(**expected)
        self.assertEqual(self.store.file.read_bytes(), snapshot)
        self.assertFalse(self.report.exists())
        self.assertFalse(self.store.lockfile.exists())

    def test_preview_is_read_only_and_keeps_partial_diagnostic(self):
        self.write_rollout()
        (self.store.state_dir / '.tmp').mkdir()
        (self.store.state_dir / '.log').mkdir()
        snapshot = self.store.file.read_bytes()
        files = set(self.store.state_dir.rglob('*'))
        with mock.patch.object(worker, 'load_config', return_value=self.cfg), \
                mock.patch.object(worker, 'Store', return_value=self.store), \
                mock.patch.object(worker, 'read_token') as token, \
                mock.patch.object(worker, 'GitHub') as github, \
                mock.patch.dict(worker.os.environ, {'CODEX_HOME': str(self.sessions.parent)}):
            argv = ['--repo-root', str(self.store.state_dir), 'recover-app-report', '13',
                    '--expect-digest', self.job['digest'], '--expect-thread', THREAD, '--expect-turn', OTHER]
            self.assertEqual(worker.main(argv), 0)
        token.assert_not_called()
        github.assert_not_called()
        self.assertEqual(self.store.file.read_bytes(), snapshot)
        self.assertEqual(set(self.store.state_dir.rglob('*')), files)
        self.assertIn('structured_report_partial:text_syntax:implemented:1 (preview only)', self.output.getvalue())

    def test_mismatched_queue_identity_is_refused(self):
        self.write_rollout()
        self.assert_preview_refused('Exact Issue digest', digest='c' * 64)
        self.assert_preview_refused('Queue claim thread mismatch', thread=OTHER)
        self.assert_preview_refused('original terminal turn', turn=THREAD)

    def test_mismatched_rollout_thread_turn_and_prompt_are_refused(self):
        for kwargs, error in (
                ({'session_thread': OTHER}, 'session thread or project mismatch'),
                ({'complete_turn': THREAD}, 'completion does not match'),
                ({'prompt': 'Different prompt.'}, 'prompt digest does not match'),
                ({'extra': [('event_msg', {'type': 'task_started', 'turn_id': THREAD})]}, 'additional turn'),
                ({'extra': [('event_msg', {'type': 'task_complete', 'turn_id': OTHER})]}, 'completion does not match')):
            with self.subTest(kwargs=kwargs):
                self.write_rollout(**kwargs)
                self.assert_preview_refused(error)

    def test_mismatched_report_issue_digest_and_nonce_are_refused(self):
        for key, value in (('issue', 14), ('request_sha256', 'c' * 64), ('run_nonce', 'c' * 32)):
            with self.subTest(key=key), mock.patch.dict(self.answer, {key: value}):
                self.write_rollout()
                self.assert_preview_refused('report rejected: identity')

    def test_active_pending_and_operator_intent_are_refused(self):
        self.write_rollout()
        for field, value in (('active', OTHER), ('pending', True), ('app_operator_request', 'resume')):
            job = copy.deepcopy(self.job)
            target = job if field == 'app_operator_request' else job['app_turn_state']
            target[field] = value
            with self.subTest(field=field):
                self.store.save({'version': 1, 'jobs': {'13': job}})
                self.assert_preview_refused('no active or pending turn')

    def test_apply_finalizes_once_and_keeps_original_report(self):
        self.write_rollout()
        with mock.patch.object(app.Session, 'start') as start, \
                mock.patch.object(app.ProjectServer, '__init__') as endpoint, \
                mock.patch.object(worker, 'write_app_report', wraps=worker.write_app_report) as write:
            self.assertTrue(self.recover(self.api))
            state = self.store.file.read_bytes()
            self.assertTrue(self.recover(self.api))
            self.assertEqual(self.store.file.read_bytes(), state)
            self.assertTrue(self.recover())
        start.assert_not_called()
        endpoint.assert_not_called()
        write.assert_called_once()
        self.api.close.assert_called_once_with(13)
        self.assertEqual(self.api.comment.call_count, 2)
        job = self.store.load()['jobs']['13']
        self.assertEqual((job['status'], job['exit_code'], job['app_receipt']), ('done', 0, 'closed'))
        self.assertEqual(job['app_turn_state']['turns'][0]['outcome'], 'completed')
        self.assertEqual(job['handoff']['phase'], 'published')
        self.assertIn(r'Dokončeno\.', job['handoff']['body'])
        self.assertNotIn('Odmítnutá', job['handoff']['body'])
        self.assertEqual(handoff.read_report(self.report), self.answer)
        self.assertEqual(job['app_claim'], self.job['app_claim'])

    def test_apply_checks_remote_issue_and_retries_publication_only(self):
        self.write_rollout()
        with mock.patch.dict(self.issue, {'body': self.issue['body'] + ' Changed.'}):
            with self.assertRaisesRegex(worker.QueueError, 'Issue request changed'):
                self.recover(self.api)
        self.assertFalse(self.report.exists())
        self.api.comment.assert_not_called()
        self.api.comment.side_effect = [None, worker.PostRejected('fixture'), None]
        self.assertFalse(self.recover(self.api))
        with mock.patch.object(worker, 'write_app_report') as write:
            self.assertTrue(self.recover(self.api))
        write.assert_not_called()
        self.assertEqual(self.api.comment.call_count, 3)
        self.api.close.assert_called_once_with(13)

    def test_apply_can_retry_after_report_write_before_durable_settlement(self):
        self.write_rollout()
        before = self.store.file.read_bytes()
        with mock.patch.object(self.store, 'save', side_effect=OSError):
            with self.assertRaisesRegex(worker.QueueError, 'Could not commit'):
                self.recover(self.api)
        self.assertEqual(self.store.file.read_bytes(), before)
        self.assertEqual(handoff.read_report(self.report), self.answer)
        self.api.comment.assert_not_called()
        self.api.close.assert_not_called()
        self.assertTrue(self.recover(self.api))


class ApprovedAttachmentTest(unittest.TestCase):
    setUp = base.PatchAttachmentTests.setUp
    fixture = base.PatchAttachmentTests.fixture
    job = base.PatchAttachmentTests.job
    approve = base.PatchAttachmentTests.approve_patch

    def test_worker_policy_protects_private_authorization_state(self):
        overlapping_config = {
            '_preapproval_config_path': self.project / 'queue.json',
            'token_file': self.project / '.tmp' / 'queue.token',
            'registry_config': str(self.project / 'registry.toml'),
        }
        cwd = str(self.project)
        item = {**claim(1, 'kencoder'), 'mode': 'workspace-write',
                '_workspace_binding': self.workspace_binding}
        for field, value in overlapping_config.items():
            with self.subTest(field=field):
                cfg = {**self.cfg, field: value}
                with self.assertRaisesRegex(worker.QueueError, 'overlaps protected local state'):
                    worker.app_policy(cfg, self.store, item, cwd)
                self.assertEqual(worker.app_policy(
                    cfg, self.store, {**item, 'mode': 'read-only'}, cwd), READ_ONLY)
        with mock.patch.object(self.store, 'state_dir', self.project / '.log' / 'private'):
            with self.assertRaisesRegex(worker.QueueError, 'overlaps protected local state'):
                worker.app_policy(self.cfg, self.store, item, cwd)
        with mock.patch.dict(os.environ, {'CODEX_HOME': str(self.project / '.codex-home')}):
            with self.assertRaisesRegex(worker.QueueError, 'overlaps protected local state'):
                worker.app_policy(self.cfg, self.store, item, cwd)

    def test_claim_dispatch_with_exact_patch_and_document(self):
        self.store = worker.Store(self.project)
        self.cfg['execution_backend'] = app.BACKEND
        self.cfg['patch_attachments_projects'] = {'kencoder': True}
        api = self.fixture()
        raw = b'Document fixture.\n'
        doc_hash = hashlib.sha256(raw).hexdigest()
        issue = api.issue(1)
        issue['body'] = issue['body'].replace(
            '### Zadani', f'### Dokumenty\n\ncomment:42 {doc_hash}\n\n### Zadani')
        document = {**self.comment, 'id': 42,
                    'body': 'g2c-document-v1 fixture.txt\n' + base64.b64encode(raw).decode()}
        api.document_source = mock.Mock(return_value=document)
        with contextlib.redirect_stdout(io.StringIO()):
            self.approve(api, backend=app.BACKEND)
        original = self.job()['digest']
        sandbox = app.policy_for('workspace-write', str(self.project), self.workspace_binding, None)

        class InstantRpc(MemoryRpc):
            def call(self, method, params):
                result = super().call(method, params)
                if method == 'turn/start':
                    schema = params['outputSchema']['properties']
                    report = dict.fromkeys(handoff.FIELDS, [])
                    report.update({name: schema[name]['enum'][0] for name in (
                        'issue', 'request_sha256', 'run_nonce')})
                    report.update(implemented=['Přílohy ověřeny.'], artifacts=[])
                    result['turn'].update(status='completed', items=[
                        {'type': 'agentMessage', 'phase': 'final_answer', 'text': json.dumps(report)}])
                return result

        rpc = InstantRpc(str(self.project), sandbox)
        with InMemoryEndpoint(rpc, api) as endpoint, \
                mock.patch.object(worker, 'require_runnable_backend'), \
                mock.patch.object(worker, 'publish_handoff') as publish, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(worker.run_one(api, self.store, self.cfg, 1, backend=app.BACKEND), 0)
        publish.assert_called_once()
        job = self.job()
        self.assertEqual((job['status'], job['digest'], job['thread_id']), ('done', original, THREAD))
        payload = next(p for method, p in rpc.calls if method == 'turn/start')
        self.assertEqual(payload['sandboxPolicy'], sandbox)
        prompt = payload['input'][0]['text']
        self.assertIn(hashlib.sha256(self.data).hexdigest(), prompt)
        self.assertIn(doc_hash, prompt)
        self.assertEqual((self.target / 'issue-1/comment.patch').read_bytes(), self.data)
        self.assertEqual((self.project / '.tmp/issue-1/documents/fixture.txt').read_bytes(), raw)
        self.assertEqual(job['handoff']['report_diagnostic'], 'structured_report')
        self.assertEqual(api.closed, [1])

    def test_worker_policy_allows_dev_runtime_inside_workspace(self):
        cfg = {**self.cfg, '_runtime': {
            'queue_dir': str(self.project),
            'bridge_cli': str(self.project / 'target/release/gpt2codex'),
            'gui': str((self.project / '.tmp').resolve() / 'build/gpt2codex-gui'),
        }}
        store = worker.Store(self.project)
        cwd = str(self.project)
        item = {**claim(1, 'kencoder'), 'mode': 'workspace-write',
                '_workspace_binding': self.workspace_binding}
        self.assertEqual(worker.app_policy(cfg, store, item, cwd), {
            'type': 'workspaceWrite', 'networkAccess': False,
            'writableRoots': [str((self.project / name).resolve()) for name in ('.tmp', '.log')],
            'excludeSlashTmp': True, 'excludeTmpdirEnvVar': True,
        })
        self.assertEqual(worker.app_policy(cfg, store, {**item, 'mode': 'read-only'}, cwd),
                         READ_ONLY)


    def test_gui_resume_uses_same_thread_and_output_schema_without_replay(self):
        self.cfg['execution_backend'] = app.BACKEND
        api = base.FakeGitHub([base.make_issue(number=14, task='Original fixture text.')])
        with mock.patch.object(worker, 'require_runnable_backend'), \
                mock.patch.object(worker.sys.stdin, 'isatty', return_value=True), \
                mock.patch('builtins.input', return_value='SCHVALUJI 14'), \
                contextlib.redirect_stdout(io.StringIO()):
            worker.scan(api, self.store, self.cfg)
            first = self.store.load()['jobs']['14']
            worker.approve(api, self.store, self.cfg, 14, first['digest'])

        class LimitRpc(MemoryRpc):
            def call(self, method, params):
                result = super().call(method, params)
                if method == 'turn/start' and self.turn == 11:
                    result['turn'].update(status='failed', error={'codexErrorInfo': 'usageLimitExceeded'})
                return result

        rpc = LimitRpc(str(self.project))

        with InMemoryEndpoint(rpc, api) as endpoint, \
                mock.patch.object(worker, 'require_runnable_backend'), \
                mock.patch.object(worker, 'publish_handoff') as publish, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(worker.run_one(api, self.store, self.cfg, 14, backend=app.BACKEND), 0)
            waiting = self.store.load()['jobs']['14']
            self.assertEqual(waiting['status'], 'waiting_limit')
            self.assertEqual(api.closed, [])
            worker.operator_action(self.store, 14, 'resume', first['digest'], 'RESUME 14')
            session = endpoint.session
            with session.changed:
                self.assertTrue(session.changed.wait_for(lambda: session.state['active'], timeout=3))
                active = session.state['active']
                params = [p for method, p in rpc.calls if method == 'turn/start']
                self.assertEqual(len(params), 2)
                self.assertEqual([p['threadId'] for p in params], [THREAD, THREAD])
                self.assertEqual(params[0]['outputSchema'], params[1]['outputSchema'])
                self.assertEqual(params[0]['sandboxPolicy'], params[1]['sandboxPolicy'])
                self.assertEqual(params[1]['input'][0]['text'], worker.CONTINUATION_TEXT)
                report = dict.fromkeys(handoff.FIELDS, [])
                report.update(issue=14, request_sha256=first['digest'], run_nonce=waiting['handoff_nonce'],
                              implemented=['Úloha dokončena.'], artifacts=[])
                session.event(event(active, text=json.dumps(report)))
            worker.resume_app_job(api, self.store, self.cfg, 14)
            publish.assert_called_once()
            self.assertEqual(api.closed, [14])
            # The endpoint and its existing subscription are still available
            # after the Worker has finalized the Queue claim.
            deadline = time.monotonic() + 3
            while not session.closed and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(session.closed)
            done = self.store.load()['jobs']['14']
            manual = session.operator('turn/start', {
                'threadId': THREAD, 'input': [{'type': 'text', 'text': 'post-job fixture'}]})
            self.assertNotIn('outputSchema', rpc.calls[-1][1])
            session.event(event(manual['turn']['id'], text='ordinary answer'))
            self.assertEqual(self.store.load()['jobs']['14'], done)
            publish.assert_called_once()


if __name__ == '__main__':
    unittest.main()
