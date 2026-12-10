"""Private, policy-bound Codex Queue sessions and native TUI transport."""
import contextlib
from collections import deque
import copy
import json
import os
from pathlib import Path
import queue
import re
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import tomllib
import uuid

from gpt2codex_queue_codex import managed_write_dirs, profile_options
from gpt2codex_queue_screen import clean_env, generation

BACKEND = 'app-server'
APPROVED = 'approved-app-server'
WAITING = ('waiting_limit', 'waiting_rate', 'interrupted', 'waiting_report')
MAX_FRAME = 16 * 1024 * 1024
TERMINAL = ('completed', 'failed', 'interrupted')
READ_THREAD = {
    'thread/read': {'includeTurns'},
    'thread/turns/list': {'cursor', 'itemsView', 'limit', 'sortDirection'},
    'thread/items/list': {'cursor', 'deferOutput', 'limit', 'sortDirection', 'turnId'},
    'thread/goal/get': set(),
    'thread/backgroundTerminals/list': {'cursor', 'limit'},
}
READ_LOCAL = {
    'model/list': {'cursor', 'includeHidden', 'limit', 'modelProvider'},
    'configRequirements/read': set(),
    'experimentalFeature/list': {'cursor', 'limit', 'threadId'},
    'account/rateLimits/read': {'excludeResetCreditDetails', 'supportsLunaReserve'},
    'collaborationMode/list': set(),
}
CONFIG_FIELDS = {
    'approval_policy', 'approvals_reviewer', 'model', 'model_provider',
    'model_reasoning_effort', 'model_reasoning_summary', 'model_verbosity',
    'model_context_window', 'model_auto_compact_token_limit', 'model_auto_compact_token_limit_scope',
    'sandbox_mode', 'service_tier', 'web_search',
}
REQUIREMENT_FIELDS = {
    'allowedApprovalPolicies', 'allowedApprovalsReviewers', 'allowedSandboxModes',
    'allowedWebSearchModes', 'allowedWindowsSandboxImplementations',
    'allowedPermissionProfiles', 'featureRequirements',
}
TRACE_METHODS = READ_THREAD.keys() | READ_LOCAL.keys() | {
    'connection', 'initialize', 'initialized', 'account/read', 'config/read', 'config/value/write',
    'config/batchWrite', 'environment/info', 'environment/status', 'skills/list', 'skills/extraRoots/set',
    'plugin/list', 'mcpServerStatus/list', 'modelProvider/capabilities/read', 'modelProvider/list',
    'account/workspaceMessages/read', 'account/securitySetup/read', 'app/list', 'app/installed',
    'thread/readState/update', 'thread/backgroundTerminals/list', 'thread/memory/read',
    'thread/list', 'thread/loaded/list', 'thread/start', 'thread/resume', 'thread/unsubscribe',
    'thread/name/set', 'thread/metadata/update', 'thread/status/changed', 'thread/started',
    'turn/start', 'turn/steer', 'turn/interrupt', 'turn/started', 'turn/completed',
    'item/started', 'item/completed', 'item/agentMessage/delta', 'error',
    'item/commandExecution/requestApproval', 'item/fileChange/requestApproval',
    'item/permissions/requestApproval', 'item/tool/requestUserInput', 'item/tool/call',
    'mcpServer/elicitation/request', 'account/chatgptAuthTokens/refresh',
}
INIT = {'clientInfo': {'name': 'gpt2codex-queue', 'version': '1'},
        'capabilities': {'experimentalApi': True}}


class AppServerError(RuntimeError):
    pass


class Refused(AppServerError):
    """The request was rejected before a mutation was forwarded."""


class ProtocolError(AppServerError):
    """Local, payload-free diagnostic that can be shown to an operator."""


class RpcRejected(ProtocolError):
    def __init__(self, error, method='RPC'):
        self.code = error.get('code') if type(error.get('code')) is int else None
        self.info = (error.get('data') or {}).get('codexErrorInfo') if isinstance(
            error.get('data'), dict) else None
        reason = {-32601: 'method unavailable', -32602: 'parameters rejected'}.get(
            self.code, 'request rejected')
        # Codex's request decoder can report an unknown method as Invalid Request.
        message = error.get('message')
        if self.code == -32600 and isinstance(message, str) and message.startswith(
                f'Invalid request: unknown variant `{method}`, expected'):
            reason = 'method unavailable'
        code = f' ({self.code})' if self.code is not None else ''
        super().__init__(f'App-server {method}: {reason}{code}')


class RpcTrace:
    """Bounded metadata about protocol traffic, with no wire payloads or client IDs."""
    LIMIT = 1024

    def __init__(self, log, methods=()):
        with tempfile.NamedTemporaryFile(prefix='app-rpc-', suffix='.jsonl', dir=log,
                                         delete=False) as file:
            self.path = Path(file.name)
        self.rows = deque(maxlen=self.LIMIT)
        self.methods = TRACE_METHODS.union(methods)
        self.serial = 0
        self.lock = threading.Lock()

    def record(self, direction, method, status, *, code=None, peer=None):
        with self.lock:
            self.serial += 1
            row = {'seq': self.serial, 'direction': direction,
                   'method': method if isinstance(method, str) and method in self.methods else '(other)',
                   'status': status}
            if code is not None:
                row['code'] = code
            if peer is not None:
                row['peer'] = peer
            self.rows.append(row)
            if self.serial <= self.LIMIT:
                with contextlib.suppress(OSError), self.path.open('a', encoding='utf-8') as file:
                    file.write(json.dumps(row) + '\n')


def project_path(value, cwd):
    if not isinstance(value, str) or not value.startswith('/') or '..' in Path(value).parts:
        return False
    path = Path(value)
    return path == cwd or path in cwd.parents


def tui_config(response, cwd):
    """Keep the live config and provenance fields used by the TUI and its trust check."""
    cwd = Path(cwd)

    def source(layer):
        name = layer['name']
        if name['type'] == 'project':
            folder = Path(name['dotCodexFolder'])
            if folder.name != '.codex' or not project_path(str(folder.parent), cwd):
                return None
        return {'name': name, 'version': layer['version']}

    def config(raw):
        result = {key: value for key, value in raw.items()
                  if key in CONFIG_FIELDS and (value is None or type(value) in (str, bool, int)
                                               or key == 'approval_policy')}
        projects = raw.get('projects')
        if isinstance(projects, dict):
            result['projects'] = {
                path: {'trust_level': entry['trust_level']} for path, entry in projects.items()
                if project_path(path, cwd) and isinstance(entry, dict)
                and entry.get('trust_level') in ('trusted', 'untrusted')
            }
        sandbox = raw.get('sandbox_workspace_write')
        if isinstance(sandbox, dict):
            result['sandbox_workspace_write'] = {
                key: value for key, value in sandbox.items()
                if key in ('network_access', 'exclude_slash_tmp', 'exclude_tmpdir_env_var')
                and type(value) is bool
            }
        return result

    effective = config(response['config'])
    layers = response.get('layers')
    if layers is not None:
        filtered = []
        for layer in layers:
            metadata = source(layer)
            if metadata is None:
                continue
            entry = {**metadata, 'config': config(layer['config'])}
            # The server generates this text from the project trust
            # decision and paths. Presence matters to Codex's trust check.
            if metadata['name']['type'] == 'project' and layer.get('disabledReason') is not None:
                entry['disabledReason'] = layer['disabledReason']
            filtered.append(entry)
        layers = filtered
    origins = {key: metadata for key, layer in response['origins'].items()
               if key in effective and (metadata := source(layer)) is not None}
    return {'config': effective, 'origins': origins, 'layers': layers}


def transport_module():
    try:
        from websockets.sync.server import unix_serve
    except ImportError:
        raise AppServerError('App-server requires Python websockets with sync Unix support') from None
    return unix_serve


def identifier(value):
    try:
        if str(uuid.UUID(value)) == value:
            return value
    except (ValueError, TypeError, AttributeError):
        pass
    raise AppServerError('Invalid app-server identifier')


def policy_for(mode, root, binding, profile, protected=(), *, digest=None):
    if mode not in ('read-only', 'workspace-write') or (mode == 'workspace-write' and binding is None):
        raise Refused('App-server requires a supported sandbox and bound workspace storage')
    roots = managed_write_dirs(mode, binding)
    if mode == 'workspace-write':
        grants = [root, *roots, *(profile.get('write_dirs', ()) if profile else ())]
        denials = [Path(path) for path in (profile.get('deny_paths', ()) if profile else ())]
        for name in grants:
            path = Path(name)
            for value in protected:
                target = Path(value).resolve()
                if (path == target or path in target.parents or target in path.parents) and not any(
                        denied == target or denied in target.parents for denied in denials):
                    raise Refused('App-server writable scope overlaps protected local state')
    if profile is not None:
        try:
            options = profile_options(mode, root, root, profile, digest, binding)
            config = tomllib.loads('\n'.join(options[i + 1] for i, arg in enumerate(options) if arg == '-c'))
        except (OSError, RuntimeError, TypeError, ValueError):
            raise Refused('App-server cannot enforce the approved named filesystem profile') from None
        name = config['default_permissions']
        definition = config['permissions'][name]
        return {'type': 'named', 'mode': mode, 'networkAccess': profile['network'],
                'name': name, 'definition': definition}
    if mode == 'read-only':
        return {'type': 'readOnly', 'networkAccess': False}
    return {'type': 'workspaceWrite', 'networkAccess': False, 'writableRoots': roots,
            'excludeSlashTmp': True, 'excludeTmpdirEnvVar': True}


def outcome(turn):
    error = turn.get('error')
    info = error.get('codexErrorInfo') if isinstance(error, dict) else None
    status = turn.get('status')
    if status == 'interrupted':
        return 'interrupted'
    if status == 'failed' and info == 'usageLimitExceeded':
        return 'waiting_limit'
    if status == 'failed' and info == 'rateLimitExceeded':
        return 'waiting_rate'
    return status


def final_answers(items):
    for phase in ('final_answer', None):
        for item in reversed(items):
            if (isinstance(item, dict) and item.get('type') == 'agentMessage'
                    and item.get('phase') == phase and isinstance(item.get('text'), str)
                    and item['text']):
                yield item['text']


class Session:
    """RPC policy and job lifecycle. The transport only supplies call and events.

    checkpoint persists non-text metadata before any turn/start crosses the
    transport. An ambiguous call leaves pending set for recovery without replay.
    """
    def __init__(self, rpc, cwd, sandbox, schema, checkpoint, report, *, saved=None,
                 admit=None, launch_lease=contextlib.nullcontext):
        self.rpc = rpc
        self.cwd = cwd
        self.sandbox = sandbox
        self.schema = schema
        self.checkpoint = checkpoint
        self.report = report
        self.admit = admit or (lambda origin: None)
        self.launch_lease = launch_lease
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.state = copy.deepcopy(saved) if saved else {
            'thread': None, 'turns': [], 'active': None, 'pending': False,
            'outcome': None, 'operator_actions': 0}
        self.observed_state = copy.deepcopy(self.state)
        self.manual = False
        self.manual_release = None
        self.last_text = None
        self.closed = False
        self.lost = False
        self.init_result = None
        self.thread_settings = None
        self.active_turn = None
        self.started_event = None

    def save(self):
        snapshot = copy.deepcopy(self.state)
        self.checkpoint(snapshot)
        if not self.closed:
            self.observed_state = snapshot
        self.changed.notify_all()

    def initialize(self):
        self.init_result = initialize(self.rpc)

    @property
    def mode(self):
        if self.sandbox['type'] == 'named':
            return self.sandbox['mode']
        return 'workspace-write' if self.sandbox['type'] == 'workspaceWrite' else 'read-only'

    def thread_policy(self):
        params = {'cwd': self.cwd, 'modelProvider': 'openai', 'approvalPolicy': 'never',
                  'approvalsReviewer': 'user'}
        if self.sandbox['type'] == 'named':
            name = self.sandbox['name']
            params.update(permissions=name, runtimeWorkspaceRoots=[self.cwd],
                          config={'permissions': {name: self.sandbox['definition']}})
        else:
            params['sandbox'] = self.mode
            if self.mode == 'workspace-write':
                params['config'] = {'sandbox_workspace_write': {
                    'writable_roots': self.sandbox['writableRoots'], 'network_access': False,
                    'exclude_slash_tmp': True, 'exclude_tmpdir_env_var': True}}
        return params

    def new_thread(self):
        with self.lock:
            if self.state['thread']:
                raise Refused('Queue thread already exists')
            result = self.rpc.call('thread/start', {**self.thread_policy(), 'ephemeral': False})
            self.state['thread'] = self.verify_thread(result, 'thread/start')
            self.thread_settings = {k: v for k, v in result.items() if k != 'thread'}
            self.save()

    def verify_thread(self, result, method='thread/start'):
        policy = result.get('sandbox')
        if not isinstance(policy, dict):
            raise Refused(f'App-server {method}: missing effective sandbox policy')
        network = policy.get('networkAccess', False)
        if type(network) is not bool or network is not self.sandbox['networkAccess']:
            raise Refused(f'App-server {method}: effective sandbox network access differs')
        if self.sandbox['type'] == 'named':
            active = result.get('activePermissionProfile')
            if (not isinstance(active, dict) or active.get('id') != self.sandbox['name']
                    or active.get('extends') != self.sandbox['definition']['extends']
                    or result.get('runtimeWorkspaceRoots') != [self.cwd]):
                raise Refused(f'App-server {method}: effective filesystem permission profile or roots differ')
            sandbox_type = {'read-only': 'readOnly', 'workspace-write': 'workspaceWrite'}[self.mode]
            matches = policy.get('type') == sandbox_type
        else:
            matches = all(
                policy.get(key) is value if type(value) is bool else policy.get(key) == value
                for key, value in self.sandbox.items() if key != 'networkAccess')
        if policy.get('type') == 'readOnly' and policy.get('writableRoots', []) != []:
            matches = False
        if not matches:
            raise Refused(f'App-server {method}: effective sandbox or filesystem roots differ')
        thread = result.get('thread')
        if not isinstance(thread, dict):
            raise ProtocolError(f'App-server {method}: missing thread')
        if (result.get('cwd') != self.cwd or thread.get('cwd') != self.cwd
                or result.get('approvalPolicy') != 'never' or result.get('modelProvider') != 'openai'
                or result.get('approvalsReviewer') != 'user'):
            raise Refused(f'App-server {method}: effective project, provider or approval policy differs')
        try:
            return identifier(thread.get('id'))
        except AppServerError:
            raise ProtocolError(f'App-server {method}: invalid thread ID') from None

    def start(self, inputs, *, origin, model=None, effort=None, client_message_id=None):
        with self.lock, self.launch_lease():
            if (self.lost or not self.state['thread'] or self.state['active'] or self.state['pending']
                    or (origin != 'queue' and not self.closed and self.state['outcome'] not in WAITING)
                    or (origin == 'queue' and (self.state['turns'] or self.state['outcome']))):
                raise Refused('A turn already owns this project or continuation is unavailable')
            if len(self.state['turns']) >= 128:
                raise Refused('Queue thread reached its turn history limit')
            before = copy.deepcopy(self.state)
            self.manual = self.closed
            self.manual_release = self.admit(origin)
            self.state.update(pending=True, outcome=None, error_info=None, rejected=False)
            if origin != 'queue':
                self.state['operator_actions'] += 1
            try:
                self.save()
            except Exception:
                self.state = before
                self.release_manual()
                raise
            self.last_text = None
            params = {'threadId': self.state['thread'], 'input': inputs,
                      'cwd': self.cwd, 'approvalPolicy': 'never', 'approvalsReviewer': 'user'}
            if self.sandbox['type'] == 'named':
                params.update(permissions=self.sandbox['name'], runtimeWorkspaceRoots=[self.cwd])
            else:
                params['sandboxPolicy'] = self.sandbox
            if not self.closed and self.schema is not None:
                params['outputSchema'] = self.schema
            if model is not None:
                params['model'] = model
            if effort is not None:
                params['effort'] = effort
            if client_message_id is not None:
                params['clientUserMessageId'] = client_message_id
            try:
                result = self.rpc.call('turn/start', params)
                started = result.get('turn')
                if not isinstance(started, dict) or started.get('status') not in (*TERMINAL, 'inProgress'):
                    raise ProtocolError('App-server turn/start: missing turn or unsupported turn status')
                try:
                    turn = identifier(started.get('id'))
                except AppServerError:
                    raise ProtocolError('App-server turn/start: invalid turn ID') from None
            except RpcRejected as exc:
                waiting = {'usageLimitExceeded': 'waiting_limit',
                           'rateLimitExceeded': 'waiting_rate'}.get(exc.info if isinstance(exc.info, str) else '')
                self.state.update(pending=False, outcome=waiting or 'failed', rejected=True)
                self.save()
                self.release_manual()
                raise
            except (OSError, AppServerError, KeyError, TypeError):
                self.disconnected()
                raise
            self.state.update(active=turn, pending=False)
            self.active_turn = started
            if self.thread_settings is not None:
                if model is not None:
                    self.thread_settings['model'] = model
                if effort is not None:
                    self.thread_settings['reasoningEffort'] = effort
            self.state['turns'].append({'id': turn, 'origin': origin})
            try:
                self.save()
            except Exception:
                self.disconnected()
                raise
            if not self.manual:
                # The durable running claim now reserves the project slot.
                self.release_manual()
            if started['status'] in TERMINAL:
                try:
                    self.finish(started)
                except Exception:
                    self.disconnected()
                    raise
            return result

    def release_manual(self):
        if self.manual_release is not None:
            release = self.manual_release
            self.manual_release = None
            release()

    def finish(self, turn):
        if turn.get('status') == 'failed' and not turn.get('error') and self.state.get('error_info'):
            turn = {**turn, 'error': {'codexErrorInfo': self.state['error_info']}}
        value = outcome(turn)
        if value == 'completed' and not self.manual and self.schema is not None:
            self.save_report(turn)
        self.state['turns'][-1]['outcome'] = value
        self.state.update(active=None, outcome=value)
        self.active_turn = None
        self.started_event = None
        self.save()
        self.release_manual()

    def save_report(self, turn):
        attempted = set()

        def accepted(answers):
            for answer in answers:
                if answer and answer not in attempted:
                    attempted.add(answer)
                    if self.report(answer):
                        return True
            return False

        if accepted(final_answers(turn.get('items') or [])) or accepted((self.last_text,)):
            return
        # A terminal notification can omit items or contain a different
        # message. Check the bound turn in committed history even if we
        # already saw an answer that failed report validation.
        try:
            history = self.read_thread({
                'threadId': self.state['thread'], 'includeTurns': True})['thread']
        except (ProtocolError, Refused) as exc:
            print(f'APP_ENDPOINT: {exc}', file=sys.stderr, flush=True)
        except (KeyError, OSError) as exc:
            print(f'APP_ENDPOINT: report history {type(exc).__name__}', file=sys.stderr, flush=True)
        else:
            for row in history['turns']:
                if (row.get('id') == turn['id'] and row.get('status') == 'completed'
                        and isinstance(row.get('items'), list)):
                    if accepted(final_answers(row['items'])):
                        return
                    break
        if not attempted:
            self.report(None)

    def event(self, message):
        params = message.get('params', {})
        method = message.get('method')
        with self.lock:
            if (not isinstance(params, dict) or params.get('threadId') != self.state['thread']
                    or not self.state['active']):
                return
            if method in ('turn/started', 'turn/completed'):
                turn = params.get('turn')
                if not isinstance(turn, dict) or not isinstance(turn.get('id'), str):
                    raise ProtocolError(f'App-server {method}: missing turn identity')
                if turn['id'] != self.state['active']:
                    return
                if method == 'turn/started':
                    self.active_turn = turn
                    self.started_event = message
                elif turn.get('status') in TERMINAL:
                    if turn.get('items') is not None and not isinstance(turn['items'], list):
                        raise ProtocolError('App-server turn/completed: invalid turn items')
                    self.finish(turn)
                else:
                    raise ProtocolError('App-server turn/completed: unsupported terminal status')
            if method == 'item/completed' and params.get('turnId') == self.state['active']:
                self.last_text = next(final_answers([params.get('item')]), self.last_text)
            if method == 'error' and params.get('turnId') == self.state['active'] and params.get('willRetry') is False:
                info = (params.get('error') or {}).get('codexErrorInfo')
                if info in ('usageLimitExceeded', 'rateLimitExceeded'):
                    self.state['error_info'] = info
                    self.save()

    def wait(self):
        with self.changed:
            self.changed.wait_for(lambda: self.state['outcome'] or self.lost)
            if self.state['outcome'] is None:
                raise AppServerError('App-server observation disconnected')
            return self.state['outcome']

    def disconnected(self):
        with self.changed:
            self.lost = True
            if not self.manual or not (self.state['active'] or self.state['pending']):
                self.release_manual()
            self.changed.notify_all()

    def recover(self, *, observe_live=False):
        """Read exact saved evidence. Never start, infer an ID or replay a turn."""
        with self.lock:
            if self.state['outcome'] is not None:
                return self.state['outcome']
            thread, active = self.state['thread'], self.state['active']
            if not thread or not active or self.state['pending']:
                return None
            history = self.read_thread({'threadId': thread, 'includeTurns': True})['thread']
            for turn in history.get('turns', []):
                if turn.get('id') != active:
                    continue
                if turn.get('status') in TERMINAL:
                    self.finish(turn)
                    return self.state['outcome']
                if observe_live and turn.get('status') == 'inProgress':
                    return 'inProgress'
            return None

    def read_thread(self, params, *, scheduling_observer=False):
        options = {'timeout': 2, 'trace_success': False} if scheduling_observer else {}
        result = self.rpc.call('thread/read', params, **options)
        thread = result.get('thread')
        if not isinstance(thread, dict) or (thread.get('id'), thread.get('cwd')) != (
                self.state['thread'], self.cwd):
            raise Refused('App-server thread/read: thread identity or project differs')
        if params.get('includeTurns'):
            turns = thread.get('turns')
            if not isinstance(turns, list) or not all(isinstance(turn, dict) for turn in turns):
                raise ProtocolError('App-server thread/read: invalid or missing turn history')
        return result

    def operator(self, method, params):
        if not isinstance(params, dict):
            raise Refused('RPC parameters must be an object')
        with self.lock:
            if self.lost:
                raise Refused('Queue app-server observation is unavailable')
            thread = self.state['thread']
            if method in READ_LOCAL:
                self.only(params, READ_LOCAL[method])
                if method == 'experimentalFeature/list' and params.get('threadId') not in (None, thread):
                    raise Refused('RPC is outside the bound Queue thread')
                if method == 'model/list' and params.get('modelProvider') not in (None, 'openai'):
                    raise Refused('Model provider differs from Queue policy')
                if method == 'account/rateLimits/read':
                    # Usage display must not opt in to a reserve experiment.
                    params = {**params, 'supportsLunaReserve': False}
                result = self.rpc.call(method, params)
                if method == 'configRequirements/read' and result.get('requirements') is not None:
                    result = {**result, 'requirements': {
                        key: value for key, value in result['requirements'].items()
                        if key in REQUIREMENT_FIELDS}}
                return result
            if method == 'account/read':
                self.only(params, {'refreshToken'})
                if params.get('refreshToken') not in (None, False):
                    raise Refused('TUI account refresh denied')
                return self.rpc.call(method, {'refreshToken': False})
            if method == 'skills/list':
                self.only(params, {'cwds', 'forceReload'})
                if params.get('cwds') not in (None, [], [self.cwd]):
                    raise Refused('TUI skills read is limited to the Queue project')
                result = self.rpc.call(method, {'cwds': [self.cwd], 'forceReload': False})
                return {'data': [row for row in result['data'] if row.get('cwd') == self.cwd]}
            if method == 'config/read':
                self.only(params, {'cwd', 'includeLayers'})
                self.same_cwd(params)
                include_layers = params.get('includeLayers', False)
                if type(include_layers) is not bool:
                    raise Refused('includeLayers must be a boolean')
                return tui_config(self.rpc.call(method, {'cwd': self.cwd, 'includeLayers': include_layers}),
                                  self.cwd)
            if method == 'thread/list':
                if params.get('cwd') not in (None, self.cwd, [self.cwd]):
                    raise Refused('TUI thread listing is limited to the Queue project')
                included = params.get('includedThreadIds')
                if included is not None and not isinstance(included, list):
                    raise Refused('Invalid thread listing filter')
                if any(params.get(key) not in (None, thread)
                       for key in ('ancestorThreadId', 'attachedToThreadId', 'parentThreadId')):
                    raise Refused('RPC is outside the bound Queue thread')
                visible = [thread] if thread and (included is None or thread in included) else []
                # Sorting, visibility and attached-thread filters still belong to Codex.
                result = self.rpc.call(method, {**params, 'cwd': self.cwd, 'includedThreadIds': visible})
                return {'data': [row for row in result['data']
                                 if (row.get('id'), row.get('cwd')) == (thread, self.cwd)],
                        'nextCursor': result.get('nextCursor')}
            if method == 'thread/loaded/list':
                self.only(params, {'cursor', 'limit'})
                if params.get('cursor') is not None:
                    raise Refused('Invalid cursor for the bound Queue thread')
                row = self.operator('thread/read', {'threadId': thread})['thread']
                loaded = row.get('status', {}).get('type') in ('idle', 'active', 'systemError')
                return {'data': [thread] if loaded and params.get('limit') != 0 else [], 'nextCursor': None}
            if method not in READ_THREAD and method not in (
                    'thread/resume', 'thread/unsubscribe', 'turn/start', 'turn/steer', 'turn/interrupt'):
                raise Refused('RPC is not in the Queue TUI allowlist')
            if not thread or params.get('threadId') != thread:
                raise Refused('RPC is outside the bound Queue thread')
            if method in READ_THREAD:
                self.only(params, READ_THREAD[method] | {'threadId'})
                return self.read_thread(params) if method == 'thread/read' else self.rpc.call(method, params)
            if method == 'thread/unsubscribe':
                self.only(params, {'threadId'})
                return  # Subscription belongs to the downstream transport.
            if method == 'thread/resume':
                self.only(params, {'threadId', 'cwd', 'excludeTurns', 'initialTurnsPage',
                                   'approvalPolicy', 'approvalsReviewer', 'modelProvider', 'sandbox', 'permissions'})
                self.same_cwd(params)
                if (params.get('approvalPolicy') not in (None, 'never')
                        or params.get('approvalsReviewer') not in (None, 'user')
                        or params.get('modelProvider') not in (None, 'openai')
                        or params.get('sandbox') not in (None, self.mode)
                        or params.get('permissions') not in (None, self.sandbox.get('name'))):
                    raise Refused('TUI resume policy override denied')
                # This Session already loaded and verified the thread on the
                # same upstream. Resume only subscribes and reads its settings.
                options = self.thread_policy() if self.thread_settings is None and not self.state['active'] else {}
                result = self.rpc.call(method, {**options, 'threadId': thread,
                                                'excludeTurns': params.get('excludeTurns', False),
                                                'initialTurnsPage': params.get('initialTurnsPage')})
                try:
                    if self.verify_thread(result, method) != thread:
                        raise Refused('App-server thread/resume: thread identity differs')
                except (Refused, ProtocolError):
                    self.disconnected()
                    raise
                self.thread_settings = {k: v for k, v in result.items() if k != 'thread'}
                return result
            if method == 'turn/start':
                self.only(params, {'threadId', 'cwd', 'input', 'model', 'effort', 'clientUserMessageId',
                                   'approvalPolicy', 'approvalsReviewer', 'sandboxPolicy', 'permissions', 'runtimeWorkspaceRoots',
                                   'collaborationMode', 'turnTrigger', 'serviceTier', 'cyberAccessProgram',
                                   'summary'})
                self.same_cwd(params)
                self.verify_turn_options(params)
                # Codex 0.174 TUI sends its resolved summary setting. Keep the
                # upstream thread's setting when rebuilding the turn request.
                if params.get('summary') not in (None, 'auto', 'concise', 'detailed', 'none'):
                    raise Refused('Unsupported TUI reasoning summary')
                if params.get('turnTrigger') not in (None, 'user'):
                    raise Refused('TUI turn trigger denied')
                if params.get('cyberAccessProgram') not in (None, 'standard'):
                    raise Refused('TUI cyber program override denied')
                tier = (self.thread_settings or {}).get('serviceTier') or 'default'
                if params.get('serviceTier') not in (None, tier):
                    raise Refused('TUI service tier override denied')
                model, effort = self.model_settings(params)
                inputs = self.text_input(params)
                client = self.client_message(params)
                if self.state['active']:
                    effective = self.thread_settings or {}
                    if (model not in (None, effective.get('model'))
                            or effort not in (None, effective.get('reasoningEffort'))):
                        raise Refused('Model changes require a new turn')
                    turn = self.state['active']
                    if self.active_turn is None:
                        raise Refused('Use turn/steer for the active turn')
                    self.control('turn/steer', {'threadId': thread, 'expectedTurnId': turn,
                                                'input': inputs, **client}, turn)
                    return {'turn': self.active_turn}
                if model is not None and model != (self.thread_settings or {}).get('model'):
                    selected = self.rpc.call('model/list', {'limit': 100, 'includeHidden': False})
                    if not any(row.get('model') == model for row in selected.get('data', [])):
                        raise Refused('Requested model is unavailable under the local provider')
                return self.start(inputs, origin='operator', model=model, effort=effort,
                                  client_message_id=client.get('clientUserMessageId'))
            if method == 'turn/steer':
                self.only(params, {'threadId', 'expectedTurnId', 'input', 'clientUserMessageId'})
                return self.control(method, {'threadId': thread, 'expectedTurnId': params.get('expectedTurnId'),
                                             'input': self.text_input(params),
                                             **self.client_message(params)}, params.get('expectedTurnId'))
            if method == 'turn/interrupt':
                self.only(params, {'threadId', 'turnId'})
                return self.control(method, params, params.get('turnId'))

    def verify_turn_options(self, params):
        if (params.get('approvalPolicy') not in (None, 'never')
                or params.get('approvalsReviewer') not in (None, 'user')
                or params.get('permissions') not in (None, self.sandbox.get('name'))
                or params.get('runtimeWorkspaceRoots') not in (None, [self.cwd])):
            raise Refused('TUI turn policy override denied')
        requested = params.get('sandboxPolicy')
        if requested is not None:
            if self.sandbox['type'] == 'named' or not isinstance(requested, dict):
                raise Refused('TUI sandbox override denied')
            if 'networkAccess' not in requested:
                requested = {**requested, 'networkAccess': False}
            if requested != self.sandbox:
                raise Refused('TUI sandbox override denied')

    @staticmethod
    def model_settings(params):
        model, effort = params.get('model'), params.get('effort')
        collaboration = params.get('collaborationMode')
        if collaboration is not None:
            if not isinstance(collaboration, dict) or collaboration.get('mode') != 'default':
                raise Refused('TUI collaboration mode override denied')
            settings = collaboration.get('settings')
            if not isinstance(settings, dict) or settings.get('developer_instructions') is not None:
                raise Refused('TUI developer instructions override denied')
            Session.only(collaboration, {'mode', 'settings'})
            Session.only(settings, {'model', 'reasoning_effort', 'developer_instructions'})
            if (model not in (None, settings.get('model'))
                    or effort not in (None, settings.get('reasoning_effort'))):
                raise Refused('Conflicting TUI model settings')
            model, effort = settings.get('model'), settings.get('reasoning_effort')
        if model is not None and (not isinstance(model, str)
                or not re.fullmatch(r'[A-Za-z0-9._-]{1,80}', model)):
            raise Refused('Invalid model identifier')
        if effort not in (None, 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'):
            raise Refused('Unsupported reasoning effort')
        return model, effort

    def control(self, method, params, turn):
        if not turn or turn != self.state['active']:
            raise Refused('RPC target is not the active Queue turn')
        self.save()  # Revalidate the durable binding before forwarding.
        result = self.rpc.call(method, params)
        if method == 'turn/steer' and result.get('turnId') != turn:
            raise ProtocolError('App-server turn/steer: acknowledged turn ID differs')
        self.state['operator_actions'] += 1
        self.save()
        return result

    def same_cwd(self, params):
        if params.get('cwd') not in (None, self.cwd):
            raise Refused('Working directory differs from Queue policy')

    @staticmethod
    def only(params, allowed):
        if any(value is not None for key, value in params.items() if key not in allowed):
            raise Refused('Unsupported TUI options or policy override denied')

    @staticmethod
    def client_message(params):
        value = params.get('clientUserMessageId')
        if value is None:
            return {}
        if not isinstance(value, str) or not 1 <= len(value) <= 128:
            raise Refused('Invalid TUI message identifier')
        return {'clientUserMessageId': value}

    @staticmethod
    def text_input(params):
        values = params.get('input')
        if not isinstance(values, list) or not 1 <= len(values) <= 32:
            raise Refused('TUI input requires bounded text')
        texts = []
        for value in values:
            if (not isinstance(value, dict) or value.get('type') != 'text'
                    or not isinstance(value.get('text'), str) or len(value['text']) > 64000
                    or set(value) - {'type', 'text', 'text_elements'}):
                raise Refused('TUI input attachments, mentions and tools are denied')
            texts.append({'type': 'text', 'text': value['text']})
        return texts


def initialize(rpc):
    result = rpc.call('initialize', INIT)
    if not isinstance(result.get('userAgent'), str) or not result['userAgent'].strip():
        raise ProtocolError('App-server initialize: missing userAgent')
    rpc.notify('initialized', {})
    response = rpc.call('account/read', {'refreshToken': False})
    account = response.get('account')
    if not isinstance(account, dict) or account.get('type') != 'chatgpt':
        raise Refused('App-server account/read: requires an existing ChatGPT account')
    return result


def server_request_error(message):
    return {'id': message['id'], 'error': {'code': -32601,
                                          'message': 'Queue does not grant server requests'}}


class StdioRpc:
    """One private upstream. Neither the child nor the TUI receives an RPC credential."""
    def __init__(self, process, trace=None):
        self.process = process
        self.trace = trace
        self.events = queue.Queue(maxsize=2048)
        self.lock = threading.Lock()
        self.pending = {}
        self.serial = 0
        self.dead = False
        threading.Thread(target=self.read, daemon=True).start()

    def send(self, message):
        frame = (json.dumps(message, ensure_ascii=True) + '\n').encode()
        with self.lock:
            self.process.stdin.write(frame)
            self.process.stdin.flush()

    def call(self, method, params, *, timeout=60, trace_success=True):
        response = queue.Queue(maxsize=1)
        with self.lock:
            if self.dead:
                raise ProtocolError(f'App-server {method}: stdio disconnected')
            self.serial += 1
            id_ = self.serial
            self.pending[id_] = response
        try:
            try:
                self.send({'id': id_, 'method': method, 'params': params})
            except OSError:
                raise ProtocolError(f'App-server {method}: request pipe closed') from None
            try:
                message = response.get(timeout=timeout)
            except queue.Empty:
                raise ProtocolError(f'App-server {method}: response timed out') from None
        finally:
            with self.lock:
                self.pending.pop(id_, None)
        if message is None:
            raise ProtocolError(f'App-server {method}: stdio disconnected')
        if 'error' in message:
            if not isinstance(message['error'], dict) or 'result' in message:
                raise ProtocolError(f'App-server {method}: invalid RPC error response')
            error = RpcRejected(message['error'], method)
            if self.trace:
                self.trace.record('upstream', method, 'error', code=error.code)
            raise error
        if not isinstance(message.get('result'), dict):
            raise ProtocolError(f'App-server {method}: invalid RPC result')
        if self.trace and trace_success:
            self.trace.record('upstream', method, 'ok')
        return message['result']

    def notify(self, method, params):
        try:
            self.send({'method': method, 'params': params})
        except OSError:
            raise ProtocolError(f'App-server {method}: notification pipe closed') from None

    def read(self):
        try:
            while raw := self.process.stdout.readline(MAX_FRAME + 1):
                if len(raw) > MAX_FRAME:
                    break
                msg = json.loads(raw)
                if not isinstance(msg, dict):
                    break
                if 'id' in msg and 'method' in msg:
                    self.send(server_request_error(msg))
                    if self.trace:
                        self.trace.record('server-request', msg['method'], 'denied', code=-32601)
                elif 'id' in msg:
                    if type(msg['id']) is not int:
                        continue
                    with self.lock:
                        reply = self.pending.get(msg['id'])
                        if reply is not None:
                            reply.put_nowait(msg)
                else:
                    if self.trace and msg.get('method') == 'turn/completed':
                        self.trace.record('upstream', 'turn/completed', 'received')
                    self.events.put_nowait(msg)
        except (OSError, ValueError, TypeError, queue.Full):
            pass
        finally:
            with self.lock:
                self.dead = True
                for response in self.pending.values():
                    try:
                        response.put_nowait(None)
                    except queue.Full:
                        pass


def tui_argv(codex, path, cwd, thread):
    return [str(codex), '--remote', f'unix://{path}', '--cd', cwd, 'resume', identifier(thread)]


def process_matches(record):
    try:
        identify = endpoint_generation if 'exe' in record else generation
        return identify(record['pid']) == record
    except (OSError, RuntimeError, KeyError, ValueError):
        return False


def inode(info):
    return [info.st_dev, info.st_ino]


def endpoint_generation(pid):
    proc = Path('/proc') / str(pid)
    before = generation(pid)
    fields = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
    if fields[0] in ('Z', 'X') or int(fields[19]) != before['ticks']:
        raise ProcessLookupError(pid)
    record = {**before, 'host': os.uname().nodename, 'uid': proc.stat().st_uid,
              'pid_namespace': inode((proc / 'ns/pid').stat()),
              'user_namespace': inode((proc / 'ns/user').stat()),
              'exe': inode((proc / 'exe').stat())}
    if generation(pid) != before:
        raise ProcessLookupError(pid)
    return record


def binding_ok(record, directory):
    path = Path(record['socket'])
    if (path.name != 'rpc.sock' or path.parent.parent != directory
            or not re.fullmatch(r'app-[A-Za-z0-9_]+', path.parent.name)):
        return False
    parent, sock = path.parent.lstat(), path.lstat()
    owner = record.get('endpoint')
    if owner is not None and ('exe' not in owner or 'exe' not in record['server']):
        return False
    return (stat.S_ISDIR(parent.st_mode) and parent.st_uid == os.getuid()
            and stat.S_IMODE(parent.st_mode) == 0o700
            and stat.S_ISSOCK(sock.st_mode) and sock.st_uid == os.getuid()
            and stat.S_IMODE(sock.st_mode) == 0o600
            and record['inode'] == [sock.st_dev, sock.st_ino]
            and process_matches(owner if owner is not None else record['worker'])
            and process_matches(record['server']))


def observe_endpoint(record, directory, claim, *, active_turn=None):
    """Read the exact project session through its existing native TUI listener."""
    from websockets.sync.client import unix_connect
    from websockets.exceptions import WebSocketException
    if 'endpoint' not in record or not binding_ok(record, directory):
        raise Refused('Original endpoint identity does not match')
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(3)
        peer.connect(record['socket'])
        credentials = struct.unpack('3i', peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if credentials[:2] != (record['endpoint']['pid'], os.getuid()) or not binding_ok(record, directory):
            raise Refused('Original endpoint peer does not match')
        try:
            with unix_connect(sock=peer, uri='ws://localhost/', open_timeout=3,
                              close_timeout=1, compression=None, max_size=MAX_FRAME) as conn:
                conn.send(json.dumps({'id': 1, 'method': 'queue/observe', 'params': {'claim': claim}}))
                reply = json.loads(conn.recv(timeout=3))
                if active_turn is not None:
                    thread_id, turn_id, cwd = active_turn
                    result = reply.get('result') if isinstance(reply, dict) else None
                    if (not isinstance(result, dict) or reply.get('id') != 1 or result.get('thread') != thread_id
                            or result.get('active') != turn_id or result.get('pending')
                            or result.get('outcome') is not None):
                        raise Refused('Original endpoint has no matching active turn')
                    # The existing TUI read works with detached endpoints
                    # launched by older Workers. No subscription or resume.
                    conn.send(json.dumps({'id': 2, 'method': 'initialize', 'params': INIT}))
                    initialized = json.loads(conn.recv(timeout=3))
                    if (not isinstance(initialized, dict) or initialized.get('id') != 2
                            or not isinstance(initialized.get('result'), dict)):
                        raise Refused('Original endpoint initialization refused')
                    conn.send(json.dumps({'id': 3, 'method': 'thread/read',
                                          'params': {'threadId': thread_id, 'includeTurns': True}}))
                    current = json.loads(conn.recv(timeout=3))
                    result = current.get('result') if isinstance(current, dict) and current.get('id') == 3 else None
                    thread = result.get('thread') if isinstance(result, dict) else None
                    if not isinstance(thread, dict) or (thread.get('id'), thread.get('cwd')) != (thread_id, cwd):
                        raise Refused('Original thread identity changed')
                    turns = thread.get('turns')
                    matches = [turn for turn in turns if isinstance(turn, dict) and turn.get('id') == turn_id
                               ] if isinstance(turns, list) else []
                    if len(matches) != 1 or matches[0].get('status') != 'inProgress':
                        raise Refused('Original turn is no longer verifiably active')
        except WebSocketException:
            raise Refused('Original endpoint observation disconnected') from None
    if not isinstance(reply, dict):
        raise Refused('Invalid endpoint observation')
    result = reply.get('result')
    if (reply.get('id') != 1 or not isinstance(result, dict)
            or not binding_ok(record, directory)):
        raise Refused('Original endpoint observation was refused')
    return result


class TuiProxy:
    def __init__(self, unix_serve, directory, endpoint, get_session, trace=None):
        from websockets.exceptions import ConnectionClosed

        self.clients = set()
        self.connections = set()
        self.closing = False
        self.lock = threading.Lock()
        self.get_session = get_session
        self.trace = trace
        # A terminated native client can leave without a WebSocket close frame.
        self.closed_errors = (ConnectionClosed, ValueError)
        self.listener = unix_serve(self.handle, path=str(endpoint), compression=None,
                                   open_timeout=3, close_timeout=1, max_size=MAX_FRAME,
                                   origins=[None])
        os.chmod(endpoint, 0o600)
        self.endpoint = endpoint
        self.directory = directory
        threading.Thread(target=self.listener.serve_forever, daemon=True).start()

    def handle(self, conn):
        pid, uid, _ = struct.unpack('3i', conn.socket.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.getuid() or pid <= 0:
            return
        with self.lock:
            if self.closing:
                return
            self.connections.add(conn)
        subscribed = None
        initialized = False
        observer = False
        lock = threading.RLock()

        def respond(message):
            with lock:
                conn.send(json.dumps(message, ensure_ascii=True))

        # Events are queued independently for each client. A slow or detached
        # terminal must never stall upstream observation or another client.
        events = queue.Queue(maxsize=256)
        entry = (conn, events)
        stop = threading.Event()

        def deliver():
            try:
                while not stop.is_set():
                    try:
                        owner, message = events.get(timeout=0.25)
                    except queue.Empty:
                        continue
                    with lock:
                        if subscribed is not owner or stop.is_set():
                            continue
                        respond(message)
                        if self.trace and message.get('method') in ('turn/started', 'turn/completed', 'item/started'):
                            self.trace.record('notification', message['method'], 'sent', peer=pid)
            except Exception:
                pass

        threading.Thread(target=deliver, daemon=True).start()
        try:
            for raw in conn:
                session = self.get_session()
                request = json.loads(raw)
                if not isinstance(request, dict) or session is None:
                    return
                method, id_ = request.get('method'), request.get('id')
                if method == 'initialized' and id_ is None and initialized:
                    if self.trace:
                        self.trace.record('downstream', method, 'ok', peer=pid)
                    continue
                if type(id_) not in (str, int) or not isinstance(method, str):
                    return  # Includes unsolicited responses to server requests.
                with lock:  # Send resume before any notifications for this subscription.
                    try:
                        quiet = False
                        if method == 'queue/observe' and not initialized:
                            if (session.lost or not getattr(session, 'claim', None)
                                    or request.get('params') != {'claim': session.claim}):
                                raise Refused('Queue observer claim does not match')
                            # A checkpoint publishes a fresh snapshot after it
                            # is durable. Observation cannot stall behind RPCs.
                            result = session.observed_state
                            observer = True
                            quiet = True
                        elif method == 'initialize' and not initialized:
                            result = session.init_result
                            initialized = True
                            quiet = observer
                        elif initialized and (subscribed is None or subscribed is session):
                            params = request.get('params')
                            with session.lock:
                                if method.startswith('turn/') and subscribed is not session:
                                    raise Refused('Resume the bound Queue thread before controlling a turn')
                                if (observer and method == 'thread/read' and not session.lost
                                        and session.state['thread'] and params == {
                                            'threadId': session.state['thread'], 'includeTurns': True}):
                                    result = session.read_thread(params, scheduling_observer=True)
                                    quiet = True
                                else:
                                    result = session.operator(method, {} if params is None else params)
                                with self.lock:
                                    if method == 'thread/resume':
                                        rejoining = (subscribed, entry) not in self.clients
                                        subscribed = session
                                        self.clients.add((subscribed, entry))
                                        # The Worker and client share the same upstream subscription.
                                        # A new client missed the real start notification for this turn.
                                        if rejoining and session.started_event is not None:
                                            events.put_nowait((session, session.started_event))
                                    elif method == 'thread/unsubscribe':
                                        result = {'status': 'unsubscribed' if subscribed is session
                                                  else 'notSubscribed'}
                                        self.clients.discard((subscribed, entry))
                                        subscribed = None
                        else:
                            raise Refused('TUI initialization or thread binding required')
                        respond({'id': id_, 'result': result})
                        if self.trace and not quiet:
                            self.trace.record('downstream', method, 'ok', peer=pid)
                    except (AppServerError, OSError, KeyError, TypeError, ValueError) as exc:
                        code = exc.code if isinstance(exc, RpcRejected) and exc.code is not None else -32602
                        reason = str(exc) if isinstance(exc, (Refused, ProtocolError)) else (
                            f'App-server {method}: unexpected response' if method in TRACE_METHODS else
                            'Queue app-server RPC unavailable')
                        if self.trace:
                            status = 'denied' if isinstance(exc, Refused) else 'error'
                            self.trace.record('downstream', method, status, code=code, peer=pid)
                        respond({'id': id_, 'error': {'code': code, 'message': reason}})
        except self.closed_errors:
            pass
        finally:
            stop.set()
            with self.lock:
                self.connections.discard(conn)
                self.clients.discard((subscribed, entry))
            if self.trace and initialized and not observer:
                self.trace.record('downstream', 'connection', 'closed', peer=pid)

    def publish(self, session, message):
        params = message.get('params')
        if not isinstance(params, dict) or params.get('threadId') != session.state['thread']:
            return
        with self.lock:
            for attached, entry in tuple(self.clients):
                if session is not attached:
                    continue
                _, events = entry
                try:
                    events.put_nowait((session, message))
                except queue.Full:
                    self.clients.remove((attached, entry))
                    # Discard queued output and let the display reconnect.
                    threading.Thread(target=entry[0].close, daemon=True).start()

    def close(self):
        with self.lock:
            self.closing = True
            sockets = [conn.socket for conn in self.connections]
        self.listener.shutdown()
        for client in sockets:
            with contextlib.suppress(OSError):
                client.shutdown(socket.SHUT_RDWR)
        self.endpoint.unlink()
        self.directory.rmdir()


class ProjectServer:
    def __init__(self, codex, cwd, tmp, log, *, serve=True, env=None, extra_config=(),
                 trace_methods=(), independent=False):
        self.cwd = cwd
        self.codex = str(codex)
        self.lock = threading.Lock()
        self.session = None
        self.proxy = None
        self.process = None
        self.record = None
        self.lease = None
        self.closed = False
        env = clean_env() if env is None else env
        self.trace = RpcTrace(log, trace_methods)
        try:
            if serve:
                unix_serve = transport_module()
                directory = Path(tempfile.mkdtemp(prefix='app-', dir=tmp))
                endpoint = directory / 'rpc.sock'
                try:
                    if len(os.fsencode(endpoint)) >= 108:
                        raise Refused('Queue app-server Unix socket path is too long')
                    self.proxy = TuiProxy(unix_serve, directory, endpoint, lambda: self.session, self.trace)
                except BaseException:
                    directory.rmdir()
                    raise
            self.process = subprocess.Popen(
                [self.codex, 'app-server', '--listen', 'stdio://',
                 '-c', 'approval_policy="never"', '-c', 'model_provider="openai"', *extra_config],
                cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, start_new_session=True)
            self.rpc = StdioRpc(self.process, self.trace)
            self.init_result = initialize(self.rpc)
            if self.proxy:
                sock = self.proxy.endpoint.lstat()
                identify = endpoint_generation if independent else generation
                owner = 'endpoint' if independent else 'worker'
                self.record = {'socket': str(self.proxy.endpoint), 'inode': inode(sock),
                               owner: identify(os.getpid()), 'server': identify(self.process.pid)}
            threading.Thread(target=self.observe, daemon=True).start()
        except BaseException:
            self.close()
            raise

    def attach(self, session):
        with self.lock:
            session.init_result = self.init_result
            self.session = session

    def observe(self):
        while True:
            session = self.session
            try:
                event = self.rpc.events.get(timeout=0.25)
            except queue.Empty:
                if not self.rpc.dead:
                    continue
                if session:
                    session.disconnected()
                    # EOF can precede child exit. Keep an ambiguous post-job
                    # turn reserved until this exact child really exits.
                    self.process.wait()
                    with session.lock:
                        session.release_manual()
                return
            if session and not session.lost:
                try:
                    with session.lock:
                        session.event(event)
                        if self.proxy:
                            self.proxy.publish(session, event)
                except ProtocolError as exc:
                    print(f'APP_ENDPOINT: {exc}', file=sys.stderr, flush=True)
                    session.disconnected()
                except Exception:
                    session.disconnected()

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            if self.proxy is not None:
                self.proxy.close()
        finally:
            self.close_upstream()

    def close_upstream(self):
        try:
            if self.session is not None:
                self.session.disconnected()
            if self.process is not None:
                with contextlib.suppress(BrokenPipeError):
                    self.process.stdin.close()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait()
                if self.session is not None:
                    with self.session.lock:
                        self.session.release_manual()
        finally:
            if self.lease is not None:
                self.lease.__exit__(None, None, None)
