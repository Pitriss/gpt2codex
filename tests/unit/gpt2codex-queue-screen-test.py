#!/usr/bin/env python3
"""Targeted offline regressions plus optional own-screen fixture (no real Codex)."""
import importlib.util
import json
import os
import pty
import signal
import socket
import subprocess
import time
from pathlib import Path

# Repository imports remain explicit when this test is run directly.
import sys as _g2c_sys
_G2C_REPO = Path(__file__).resolve().parents[2]
if str(_G2C_REPO) not in _g2c_sys.path:
    _g2c_sys.path.insert(0, str(_G2C_REPO))
import tempfile
import unittest
from unittest import mock
import gpt2codex_queue_screen as screen
import gpt2codex_queue_project as project

spec = importlib.util.spec_from_file_location('queue_tests', Path(__file__).with_name('gpt2codex-github-queue-test.py'))
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
queue = base.module
THREAD = '0199a213-81c0-7800-8aa1-bbab2a035a53'


class EventTests(unittest.TestCase):
    def test_exactly_one_completed_turn(self):
        events = screen.Events()
        for value in ({'type':'thread.started', 'thread_id':THREAD}, {'type':'turn.started'}, {'type':'turn.completed'}):
            events.accept(value)
        self.assertTrue(events.success(0))
        self.assertFalse(events.success(1))
        with self.assertRaises(RuntimeError):
            events.accept({'type':'turn.started'})

    def test_ambiguous_and_missing_completion(self):
        events = screen.Events()
        events.accept({'type':'thread.started', 'thread_id':THREAD})
        with self.assertRaises(RuntimeError):
            events.accept({'type':'thread.started', 'thread_id':THREAD})
        events.accept({'type':'turn.started'})
        self.assertFalse(events.success(0))
        events.accept({'type':'turn.completed'})
        events.accept({'type':'turn.failed'})
        self.assertFalse(events.success(0))

    def test_completion_before_start_and_bad_uuid(self):
        with self.assertRaises(RuntimeError):
            screen.Events().accept({'type':'turn.completed'})
        with self.assertRaises(ValueError):
            screen.Events().accept({'type':'thread.started', 'thread_id':'not-a-uuid'})

    def test_environment_and_policy(self):
        with mock.patch.dict(os.environ, {'OPENAI_API_KEY':'test', 'CODEX_API_KEY':'test', 'STY':'test', 'TMUX':'test', 'XDG_STATE_HOME':'/tmp/dirty', 'SCREENDIR':'/tmp/dirty'}):
            env = screen.clean_env()
        self.assertNotIn('OPENAI_API_KEY', env)
        self.assertNotIn('STY', env)
        self.assertNotIn('TMUX', env)
        self.assertNotIn('SCREENDIR', env)
        self.assertEqual(env['XDG_STATE_HOME'], str(Path.home() / '.local/state'))
        self.assertIn('read-only', screen.codex_options('read-only', '/work'))
        with self.assertRaises(RuntimeError):
            screen.codex_options('danger-full-access', '/work')

    def test_console_formats_native_messages_commands_and_errors(self):
        def event(kind, **item):
            return screen.console_event({'type': kind, 'item': item})
        self.assertEqual(event('item.completed', type='agent_message', text='Fixture message'), 'Fixture message')
        self.assertEqual(event('item.started', type='command_execution', command='printf hello'), '$ printf hello')
        self.assertEqual(event('item.completed', type='command_execution',
                               aggregated_output='hello\n', exit_code=0), 'hello\n[exit 0]')
        self.assertEqual(screen.console_event({'type': 'turn.failed', 'error': {'message': 'failed'}}), 'failed')
        self.assertEqual(screen.console_text('hello\x1b[2J\r\x07\n'), 'hello[2J\n')

    def test_console_binds_exact_project_window_and_legacy_slot(self):
        import gpt2codex_queue_project as project
        title = 'q27-aaaaaaaaaaaa'
        with tempfile.TemporaryDirectory() as temp:
            slot = Path(temp) / title
            slot.mkdir(mode=0o700)
            view = {'full_id': '42.g2c-alpha', 'directory': '/fixture/s', 'pid': 42,
                    'project': 'alpha', 'root': temp}
            spec = {'backend': 'project-screen', 'project': 'alpha', 'cwd': temp,
                    'project_session': view['full_id'], 'project_window_title': title,
                    'project_anchor': {'number': 0, 'view': view}}
            binding = {'runner': {'pid': 43, 'ticks': 100}, 'number': 3}
            screen.write(slot / 'window.json', binding)
            with mock.patch.object(project, 'session', return_value=view), \
                    mock.patch.object(project, 'windows', return_value=['0:g2c-anchor', f'3:{title}']) as windows, \
                    mock.patch.object(project, '_children', return_value=[43]), \
                    mock.patch.object(screen, 'generation', return_value=binding['runner']):
                self.assertEqual(screen.console_target(slot, spec, 'turn_running'),
                                 ('/fixture/s', ['screen', '-x', '42.g2c-alpha', '-p', title]))
                windows.return_value = ['0:g2c-anchor', f'4:{title}']
                with self.assertRaisesRegex(RuntimeError, 'Generace'):
                    screen.console_target(slot, spec, 'turn_running')
                windows.return_value = ['0:g2c-anchor']
                with self.assertRaisesRegex(RuntimeError, 'okno úlohy'):
                    screen.console_target(slot, spec, 'turn_running')
            saved = {'full_id': '44.g2c' + title}
            (slot / 's').mkdir(mode=0o700)
            result = mock.Mock(returncode=0, stdout=f'0:{title} '.encode())
            with mock.patch.object(screen, 'identity', return_value=saved), \
                    mock.patch.object(screen.subprocess, 'run', return_value=result) as probe:
                self.assertEqual(screen.console_target(slot, {'legacy_window_title': title}, 'tui_starting'),
                                 (str((slot / 's').resolve()), ['screen', '-r', saved['full_id'], '-p', title]))
                self.assertEqual(probe.call_args.kwargs['env']['SCREENDIR'], str((slot / 's').resolve()))
                self.assertEqual(probe.call_args.args[0],
                                 ['/usr/bin/screen', '-S', saved['full_id'], '-Q', 'windows', '%n:%t '])
                for historical in (b'0:python3 ', b' 0: python3\r\n', b'0 python3', b'0* python3'):
                    result.stdout = historical
                    self.assertEqual(screen.console_target(slot, {}, 'tui_starting')[1],
                                     ['screen', '-r', saved['full_id'], '-p', 'python3'])
                for invalid in (b'0:g2c-anchor', b'0* g2c-anchor', b'0Z python3',
                                b'0:python3 1:other', b'1:python3', b'0:'):
                    result.stdout = invalid
                    with self.assertRaises(RuntimeError):
                        screen.console_target(slot, {}, 'turn_running')
                result.stdout = b'0:python3'
                with mock.patch.object(screen, 'identity', side_effect=[saved, {}]):
                    with self.assertRaises(RuntimeError):
                        screen.console_target(slot, {}, 'tui_starting')

    @unittest.skipUnless(os.environ.get('G2C_QUEUE_SCREEN_FIXTURE') == '1', 'Host GNU screen fixture')
    def test_real_screen_inventory_and_detach(self):
        with tempfile.TemporaryDirectory(prefix='i77-') as scratch:
            with socket.socket(socket.AF_UNIX) as probe:
                try:
                    probe.bind(str(Path(scratch) / 'probe'))
                except PermissionError as exc:
                    self.skipTest(f'AF_UNIX bind unavailable: {exc.strerror}')
            slot = Path(scratch).resolve() / 'q70-0123456789ab'
            directory = slot / 's'
            slot.mkdir(mode=0o700)
            directory.mkdir(mode=0o700)
            env = {**screen.clean_env(), 'SCREENDIR': str(directory), 'LC_ALL': 'C', 'TERM': 'xterm'}
            name = 'g2c' + slot.name
            with subprocess.Popen(['/usr/bin/screen', '-D', '-m', '-c', '/dev/null', '-S', name,
                                   '-t', 'python3', '/usr/bin/sleep', '30'],
                                  env=env, stdin=subprocess.DEVNULL, start_new_session=True,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as server:
                try:
                    full = f'{server.pid}.{name}'
                    socket_path = directory / full
                    deadline = time.monotonic() + 3
                    while not socket_path.exists() and server.poll() is None and time.monotonic() < deadline:
                        time.sleep(.02)
                    self.assertTrue(socket_path.exists(), 'No socket for the owned synthetic screen')
                    sock = socket_path.stat()
                    screen.write(slot / 'identity.json', {**screen.generation(server.pid), 'full_id': full,
                                                          'socket': [sock.st_dev, sock.st_ino]})

                    def check():
                        raw = subprocess.check_output(
                            ['/usr/bin/screen', '-S', full, '-Q', 'windows', '%n:%t '],
                            stdin=subprocess.DEVNULL, env=env, timeout=6)
                        print(f'GNU screen formatted fixture: {raw!r}')
                        return screen.console_target(slot, {}, 'tui_starting')[1]

                    def attach_and_close(args, verified_target):
                        client, master = pty.fork()
                        if client == 0:
                            try:
                                os.execve('/usr/bin/screen', args, env)
                            finally:
                                os._exit(127)
                        try:
                            deadline = time.monotonic() + 3
                            while not (socket_path.stat().st_mode & 0o100) and time.monotonic() < deadline:
                                time.sleep(.02)
                            # Attached sockets have the owner's execute bit set.
                            self.assertTrue(socket_path.stat().st_mode & 0o100)
                            self.assertEqual(verified_target(), args)
                        finally:
                            os.close(master)
                            deadline = time.monotonic() + 3
                            while not os.waitpid(client, os.WNOHANG)[0]:
                                if time.monotonic() >= deadline:
                                    os.kill(client, signal.SIGKILL)
                                    os.waitpid(client, 0)
                                    self.fail('Owned display client failed to detach after PTY close')
                                time.sleep(.02)
                        self.assertIsNone(server.poll())
                    for _ in range(2):
                        attach_and_close(check(), check)
                    check()
                    # The other Queue backend uses a shared screen with an
                    # anchor and a precisely bound runner window. Both sleeps
                    # belong to this same disposable screen fixture.
                    def change_fixture(*args):
                        subprocess.run(['/usr/bin/screen', '-S', full, '-X', *args], env=env,
                                       stdin=subprocess.DEVNULL, check=True, timeout=6)

                    anchor_pid, = project._children(server.pid)
                    change_fixture('title', 'g2c-anchor')
                    change_fixture('screen', '-t', slot.name, '/usr/bin/sleep', '30')
                    deadline = time.monotonic() + 3
                    while len(project._children(server.pid)) != 2 and time.monotonic() < deadline:
                        time.sleep(.02)
                    runner_pid, = set(project._children(server.pid)) - {anchor_pid}
                    screen.write(slot / 'window.json', {'number': 1, 'runner': screen.generation(runner_pid)})
                    view = {'pid': server.pid, 'root': str(slot), 'directory': str(directory), 'full_id': full}
                    spec = {'backend': 'project-screen', 'project': 'fixture', 'cwd': str(slot),
                            'project_session': full, 'project_window_title': slot.name,
                            'project_anchor': {'number': 0, 'view': view}, 'console_window_binding': 1}
                    view['project'] = spec['project']

                    def fixture_session(*_):
                        screen.identity(slot)
                        project._peer(socket_path, server.pid)
                        return view

                    def check_project():
                        return screen.console_target(slot, spec, 'turn_running')[1]

                    with mock.patch.object(project, 'session', side_effect=fixture_session):
                        for _ in range(2):
                            attach_and_close(check_project(), check_project)
                        self.assertEqual(set(project._children(server.pid)), {anchor_pid, runner_pid})
                finally:
                    if server.poll() is None:
                        server.terminate()
                    server.wait(timeout=5)

    def test_api_auth_refused(self):
        with mock.patch.object(screen.subprocess, 'run', return_value=mock.Mock(returncode=0, stdout=b'', stderr=b'Logged in using an API key')):
            with self.assertRaises(RuntimeError):
                screen.require_chatgpt('/mock', {})

    def test_slot_path_validation(self):
        for bad in ('../project', 'bridge', 'q1-abc', '/tmp/other'):
            with self.assertRaises(RuntimeError):
                screen.find_slot(Path.cwd(), bad)


class QueueScreenTests(base.QueueTests):
    def recovery_fixture(self, original=True):
        issue = base.make_issue(76)
        item = queue.parse_issue(issue, self.cfg)
        issue['state'] = 'closed'
        api = base.FakeGitHub([issue])
        api.actor_id = lambda: 10
        api.issue_comments = lambda n: ({'body': body, 'user': {'id': 10}}
                                        for number, body in api.comments if number == n)
        now = int(time.time())
        job = {**queue.compact(item), 'status': 'unknown', 'backend': 'project-screen',
               'started_at': now - 20, 'finished_at': now - 10, 'exit_code': 127,
               'worker_host': self.cfg['worker_hostname'], 'thread_id': THREAD,
               'screen_slot': 'q76-0123456789ab'}
        if original:
            job.update(handoff_version=1, handoff_nonce='b' * 32,
                       handoff={'phase': 'published', 'body': 'original UNKNOWN'})
            api.comments.append((76, 'original UNKNOWN'))
        self.store.save({'version': 1, 'jobs': {'76': job}})
        slot = self.store.log_dir / 'screens' / job['screen_slot']
        slot.parent.mkdir(mode=0o700)
        slot.mkdir(mode=0o700)
        def generation(pid):
            return {'pid': pid, 'ticks': pid, 'boot': 'fixture'}
        view = {'pid': 100, 'project': job['project'], 'root': str(self.project),
                'full_id': '100.g2c-kencoder', 'generation': generation(100),
                'directory': str(slot), 'socket': [12, 34]}
        anchor = {'number': 0, 'pid': 110, 'generation': generation(110), 'view': view}
        screen.write(slot / 'spec.json', {**job, 'cwd': str(self.project), 'issue_id': job['id'],
                     'project_window_title': slot.name, 'project_session': view['full_id'],
                     'project_anchor': anchor})
        screen.write(slot / 'window.json', {'number': 1, 'runner': generation(120)})
        (slot / 'runner.claim').touch(mode=0o600)
        result = {'phase': 'turn_finished', 'exit_code': 0, 'finished_at': now,
                  'thread_id': THREAD, 'turns_started': 1, 'turns_completed': 1}
        for name in ('phase.json', 'result.json'):
            screen.write(slot / name, result)
        for path in slot.iterdir():
            os.utime(path, (now, now))
        return api, job, slot, (view, anchor), result

    def test_explicit_recovery_after_unknown_never_replays_and_is_idempotent(self):
        api, job, slot, binding, result = self.recovery_fixture()
        with mock.patch.object(project, '_old_process_gone', side_effect=lambda pid, _: pid == 120), \
                mock.patch.object(project, 'anchor_ready', return_value=binding), \
                mock.patch.object(project, 'launch') as launch, mock.patch.object(screen, 'runner') as runner:
            argv = ['--repo-root', str(self.root), 'recover-result', '76', '--expect-digest', job['digest']]
            with mock.patch.object(queue, 'load_config', return_value=self.cfg), \
                    mock.patch.object(queue, 'read_token') as token, \
                    mock.patch.object(queue, 'GitHub', return_value=api):
                self.assertEqual(queue.main(argv), 0)
                self.assertEqual(self.store.load()['jobs']['76'], job)
                token.assert_not_called()
                self.assertEqual(queue.main([*argv, '--apply']), 0)
                self.assertEqual(queue.main([*argv, '--apply']), 0)
        launch.assert_not_called()
        runner.assert_not_called()
        recovered = self.store.load()['jobs']['76']
        self.assertEqual((recovered['status'], recovered['exit_code'], recovered['finished_at']),
                         ('done', 0, result['finished_at']))
        self.assertEqual(recovered['previous_unknown']['handoff'], job['handoff'])
        self.assertEqual(recovered['previous_unknown']['exit_code'], 127)
        self.assertEqual(len(api.comments), 2)
        self.assertIn('Oprava původního UNKNOWN', api.comments[-1][1])
        self.assertEqual(api.closed, [])

    def test_recovery_refuses_stale_result_changed_thread_live_runner_and_edited_issue(self):
        api, job, slot, binding, result = self.recovery_fixture(original=False)
        with mock.patch.object(project, '_old_process_gone', side_effect=lambda pid, _: pid == 120), \
                mock.patch.object(project, 'anchor_ready', return_value=binding):
            wrong_thread = '0199a213-81c0-7800-8aa1-bbab2a035a54'
            for bad, message in (({**result, 'thread_id': wrong_thread}, 'claim thread'),
                                 ({**result, 'finished_at': job['started_at'] - 1}, 'stale'),
                                 ({**result, 'turns_completed': True}, 'turn counts')):
                for name in ('phase.json', 'result.json'):
                    screen.write(slot / name, bad)
                with self.assertRaisesRegex(queue.QueueError, message):
                    queue.recover_result(None, self.store, self.cfg, 76, job['digest'])
            for name in ('phase.json', 'result.json'):
                screen.write(slot / name, result)
                os.utime(slot / name, (result['finished_at'], result['finished_at']))
            with mock.patch.object(project, '_old_process_gone', return_value=False), \
                    self.assertRaisesRegex(queue.QueueError, 'runner is still alive'):
                queue.recover_result(None, self.store, self.cfg, 76, job['digest'])
            api.values[76]['body'] += ' changed'
            with self.assertRaisesRegex(queue.QueueError, 'request changed'):
                queue.recover_result(api, self.store, self.cfg, 76, job['digest'])
            self.assertEqual(self.store.load()['jobs']['76'], job)
            self.assertEqual(api.comments, [])

    def test_recovery_reconciles_lost_ack_and_accepts_a_closed_old_server(self):
        api, job, slot, _, result = self.recovery_fixture(original=False)
        old_socket = slot / '100.g2c-kencoder'
        old_socket.touch()
        comment = api.comment

        def lost_reply(number, body):
            comment(number, body)
            raise queue.QueueError('synthetic dropped response')

        with mock.patch.object(project, '_old_process_gone', return_value=True), \
                mock.patch.object(project, '_socket_directory', return_value=slot), \
                mock.patch.object(api, 'comment', side_effect=lost_reply) as post:
            with self.assertRaisesRegex(queue.QueueError, 'socket still exists'):
                queue.recover_result(None, self.store, self.cfg, 76, job['digest'])
            old_socket.unlink()
            self.assertFalse(queue.recover_result(api, self.store, self.cfg, 76, job['digest']))
            self.assertEqual(self.store.load()['jobs']['76']['handoff']['phase'], 'uncertain')
            self.assertTrue(queue.recover_result(api, self.store, self.cfg, 76, job['digest']))
            post.assert_called_once()
        self.assertEqual(self.store.load()['jobs']['76']['finished_at'], result['finished_at'])

    def prepare_screen(self):
        api = base.FakeGitHub([base.make_issue()])
        queue.scan(api, self.store, self.cfg)
        with mock.patch.object(queue.sys.stdin, 'isatty', return_value=True), mock.patch('builtins.input', return_value='SCHVALUJI 1'):
            digest = self.store.load()['jobs']['1']['digest']
            queue.approve(api, self.store, self.cfg, 1, digest[:12], 'screen')
        return api

    def test_screen_approval_consumed_by_poll_worker(self):
        api = self.prepare_screen()
        slot = Path('q1-0123456789ab')
        result = {'exit_code':0, 'thread_id':THREAD, 'turns_started':1, 'turns_completed':1}
        with mock.patch.object(screen, 'launch', return_value=slot) as launch, \
                mock.patch.object(screen, 'wait_turn', return_value=result), \
                mock.patch.object(queue, 'run_exec') as execute:
            queue.run_approved(api, self.store, self.cfg)
            queue.scan(api, self.store, self.cfg)
            queue.run_approved(api, self.store, self.cfg)
        launch.assert_called_once()
        execute.assert_not_called()
        job = self.store.load()['jobs']['1']
        self.assertEqual((job['status'], job['backend'], job['thread_id']), ('done', 'screen', THREAD))

    def test_watch_automatically_dispatches_approved_screen(self):
        api = self.prepare_screen()
        result = {'exit_code':0, 'thread_id':THREAD, 'turns_started':1, 'turns_completed':1}
        with mock.patch.object(queue, 'load_config', return_value=self.cfg), \
                mock.patch.object(queue, 'read_token', return_value='synthetic'), \
                mock.patch.object(queue, 'GitHub', return_value=api), \
                mock.patch.object(queue, 'Store', return_value=self.store), \
                mock.patch.object(queue.time, 'sleep', side_effect=KeyboardInterrupt), \
                mock.patch.object(screen, 'launch', return_value=Path('q1-0123456789ab')) as launch, \
                mock.patch.object(screen, 'wait_turn', return_value=result):
            with self.assertRaises(KeyboardInterrupt):
                queue.main(['--repo-root', str(self.root), 'watch'])
        launch.assert_called_once()
        self.assertEqual(self.store.load()['jobs']['1']['status'], 'done')

    def test_offline_readiness_missing_screen_and_config_legacy(self):
        import io
        cfg_path = self.root / 'queue.json'
        cfg = queue.config_default('Pitriss/gpt2codex-queue')
        self.assertEqual(cfg.pop('execution_backend'), 'project-screen')
        with mock.patch.object(queue.Path, 'is_file', return_value=True):
            queue.require_runnable_backend('project-screen', cfg)
            with self.assertRaises(queue.QueueError):
                queue.require_runnable_backend('project-screen', {**cfg, 'project_screen_canary': False})
        cfg_path.write_text(json.dumps(cfg))
        cfg_path.chmod(0o600)
        self.assertEqual(queue.execution_backend(queue.load_config(cfg_path)), 'project-screen')
        self.cfg['execution_backend'] = 'screen'
        output = io.StringIO()
        with mock.patch.object(queue.shutil, 'which', return_value=None), \
                mock.patch.object(queue, 'read_token') as credentials, \
                mock.patch.object(queue.sys, 'stdout', output):
            self.assertEqual(queue.worker_ready(self.cfg, self.store), 2)
        credentials.assert_not_called()
        self.assertIn('WORKER_READY=NO', output.getvalue())
        self.assertIn('IDLE=YES', output.getvalue())

    def test_approval_binds_config_default_and_exec_override(self):
        self.assertEqual(queue.execution_backend(self.cfg), 'exec')
        with self.assertRaises(queue.QueueError):
            queue.execution_backend({'execution_backend':'auto'})
        api = base.FakeGitHub([base.make_issue()])
        queue.scan(api, self.store, self.cfg)
        self.cfg['execution_backend'] = 'screen'
        with mock.patch.object(queue.sys.stdin, 'isatty', return_value=True), mock.patch('builtins.input', return_value='SCHVALUJI 1'):
            queue.approve(api, self.store, self.cfg, 1, self.store.load()['jobs']['1']['digest'][:12])
        self.cfg['execution_backend'] = 'exec'
        self.assertEqual(self.store.load()['jobs']['1']['backend'], 'screen')
        with self.assertRaises(queue.QueueError):
            queue.run_one(api, self.store, self.cfg, 1, 'exec')
        api.values[2] = base.make_issue(number=2)
        queue.scan(api, self.store, self.cfg)
        self.cfg['execution_backend'] = 'screen'
        with mock.patch.object(queue.sys.stdin, 'isatty', return_value=True), mock.patch('builtins.input', return_value='SCHVALUJI 2'):
            queue.approve(api, self.store, self.cfg, 2, self.store.load()['jobs']['2']['digest'][:12], 'exec')
        self.assertEqual(self.store.load()['jobs']['2']['backend'], 'exec')

    def test_shared_execution_lock_and_restart_no_replay(self):
        api = self.prepare_screen()
        with queue.execution_lock(self.store), mock.patch.object(screen, 'launch') as launch:
            with self.assertRaises(queue.QueueError):
                queue.run_one(api, self.store, self.cfg, 1, 'screen')
        launch.assert_not_called()
        with mock.patch.object(screen, 'launch', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                queue.run_one(api, self.store, self.cfg, 1, 'screen')
        restarted = queue.Store(self.root)
        with mock.patch.object(screen, 'launch') as launch:
            queue.scan(api, restarted, self.cfg)
            queue.run_approved(api, restarted, self.cfg)
        launch.assert_not_called()
        self.assertEqual(restarted.load()['jobs']['1']['status'], 'running')

    def test_slot_binding_precedes_launch_and_ignores_project_registry(self):
        api = self.prepare_screen()
        sentinel = self.project / 'project-session.json'
        sentinel.write_text('UNCHANGED')
        def cannot_spawn(*args, **kwargs):
            job = self.store.load()['jobs']['1']
            spec = screen.read(self.store.log_dir / 'screens' / job['screen_slot'] / 'spec.json')
            self.assertEqual((spec['issue_id'], spec['digest'], spec['project']),
                             (job['id'], job['digest'], job['project']))
            self.assertEqual(spec['worker_host'], job['worker_host'])
            self.assertNotEqual(kwargs['env']['SCREENDIR'], '/tmp/dirty')
            raise OSError('synthetic launch failure')
        with mock.patch.object(screen, 'require_chatgpt'), \
                mock.patch.object(screen.subprocess, 'Popen', side_effect=cannot_spawn) as spawn:
            self.assertEqual(queue.run_one(api, self.store, self.cfg, 1, 'screen'), 127)
        spawn.assert_called_once()
        self.assertEqual(self.store.load()['jobs']['1']['status'], 'unknown')
        self.assertEqual(sentinel.read_text(), 'UNCHANGED')

    def test_listing_and_attach_only_synthetic_slot(self):
        root = self.store.log_dir / 'screens'
        root.mkdir(mode=0o700)
        slot = root / 'q1-0123456789ab'
        slot.mkdir(mode=0o700)
        (slot / 's').mkdir(mode=0o700)
        screen.write(slot / 'spec.json', {'number':1, 'project':'kencoder'})
        screen.write(slot / 'phase.json', {'phase':'tui_starting', 'thread_id':THREAD})
        with mock.patch.object(screen, 'identity', return_value={'full_id':'synthetic'}) as identity:
            rows = screen.listing(self.root)
            self.assertEqual((rows[0]['thread_id'], rows[0]['attachable']), (THREAD, True))
            with mock.patch.object(screen.sys, 'argv', ['helper', '--repo-root', str(self.root), 'attach', slot.name]), \
                    mock.patch.object(screen.subprocess, 'run', return_value=mock.Mock(
                        returncode=0, stdout=b'0:python3 ')), \
                    mock.patch.object(screen.os, 'execve') as attach:
                screen.main()
            attach.assert_called_once()
            self.assertEqual(attach.call_args.args[1], ['screen', '-r', 'synthetic', '-p', 'python3'])
            self.assertEqual(attach.call_args.args[2]['SCREENDIR'], str(slot.resolve() / 's'))
        self.assertTrue(all(call.args[0].resolve() == slot.resolve() for call in identity.call_args_list))

    def test_screen_waits_result_not_server_and_never_replays(self):
        api = self.prepare_screen()
        slot = Path('q1-0123456789ab')
        with mock.patch.object(screen, 'launch', return_value=slot), mock.patch.object(screen, 'wait_turn', return_value={'exit_code':0, 'thread_id':THREAD, 'turns_started':1, 'turns_completed':1}) as wait:
            self.assertEqual(queue.run_one(api, self.store, self.cfg, 1, 'screen'), 0)
        wait.assert_called_once_with(slot)
        self.assertEqual(self.store.load()['jobs']['1']['status'], 'done')
        with mock.patch.object(screen, 'launch') as launch:
            with self.assertRaises(queue.QueueError):
                queue.run_one(api, self.store, self.cfg, 1, 'screen')
        launch.assert_not_called()

    def test_closed_tui_preserves_durable_turn_without_rewriting_history(self):
        root = self.store.log_dir / 'screens'
        root.mkdir(mode=0o700)
        slot = root / 'q1-0123456789ab'
        slot.mkdir(mode=0o700)
        screen.write(slot / 'spec.json', {'number':1, 'project':'kencoder'})
        result = {'phase':'turn_finished', 'thread_id':THREAD, 'exit_code':0,
                  'finished_at':123, 'turns_started':1, 'turns_completed':1}
        screen.write(slot / 'result.json', result)
        for old in ('tui_starting', 'tui_ready', 'interrupted_unknown'):
            phase = {**result, 'phase':old}
            if old == 'interrupted_unknown':
                phase['last_phase'] = 'tui_starting'
            screen.write(slot / 'phase.json', phase)
            before = {p.name:p.read_bytes() for p in slot.iterdir()}
            with mock.patch.object(screen, 'identity', side_effect=RuntimeError('gone')), \
                    mock.patch.object(screen.subprocess, 'Popen') as launch:
                row = screen.listing(self.root)[0]
                self.assertEqual((row['phase'], row['tui_state'], row['turn_done']),
                                 ('turn_done', 'tui_closed', True))
                self.assertEqual(row['thread_id'], THREAD)
                self.assertFalse(row['attachable'])
                launch.assert_not_called()
            self.assertEqual(before, {p.name:p.read_bytes() for p in slot.iterdir()})

    def test_lost_screen_without_consistent_completion_stays_unknown(self):
        root = self.store.log_dir / 'screens'
        root.mkdir(mode=0o700)
        slot = root / 'q1-0123456789ab'
        slot.mkdir(mode=0o700)
        screen.write(slot / 'spec.json', {'number':1, 'project':'kencoder'})
        good = {'phase':'turn_finished', 'thread_id':THREAD, 'exit_code':0,
                'finished_at':123, 'turns_started':1, 'turns_completed':1}
        for bad in (None, {}, {**good, 'turns_completed':0}, {**good, 'exit_code':125},
                    {**good, 'finished_at':None}, {**good, 'thread_id':'bad'},
                    {**good, 'thread_id':'0199a213-81c0-7800-8aa1-bbab2a035a54'},
                    {**good, 'turns_completed':True}):
            if bad is not None:
                screen.write(slot / 'result.json', bad)
            screen.write(slot / 'phase.json', {**good, 'phase':'tui_starting'})
            with mock.patch.object(screen, 'identity', side_effect=RuntimeError('gone')):
                row = screen.listing(self.root)[0]
                self.assertEqual(row['phase'], 'interrupted_unknown')
                self.assertFalse(row['turn_done'])
        screen.write(slot / 'result.json', good)
        screen.write(slot / 'phase.json', {'phase':'turn_running', 'thread_id':THREAD})
        with mock.patch.object(screen, 'identity', side_effect=RuntimeError('gone')):
            self.assertEqual(screen.listing(self.root)[0]['phase'], 'interrupted_unknown')

    def test_screen_launch_uncertainty_is_not_completion(self):
        api = self.prepare_screen()
        with mock.patch.object(screen, 'launch', side_effect=RuntimeError('unknown')):
            self.assertEqual(queue.run_one(api, self.store, self.cfg, 1, 'screen'), 127)
        self.assertEqual(self.store.load()['jobs']['1']['status'], 'unknown')

    def test_attach_refuses_running_exec(self):
        with mock.patch.object(screen.sys, 'argv', ['helper', 'attach', 'q1-0123456789ab']), \
                mock.patch.object(screen, 'find_slot', return_value=self.root), \
                mock.patch.object(screen, 'identity', return_value={'full_id':'synthetic'}), \
                mock.patch.object(screen, 'read', return_value={'phase':'turn_running'}), \
                mock.patch.object(screen.os, 'execve') as attach:
            with self.assertRaises(RuntimeError):
                screen.main()
        attach.assert_not_called()

    def test_identity_cannot_select_other_slot(self):
        slot = self.root / 'q1-0123456789ab'
        slot.mkdir(mode=0o700)
        screen.write(slot / 'identity.json', {'pid':123, 'full_id':'123.g2c-project'})
        with mock.patch.object(screen, 'generation') as procfs:
            with self.assertRaises(RuntimeError):
                screen.identity(slot)
        procfs.assert_not_called()

    def test_failed_turn_with_exit_zero_never_resumes(self):
        slot = self.store.log_dir / 'failed-runner'
        slot.mkdir(mode=0o700)
        prompt = self.store.tmp_dir / 'failed-prompt'
        prompt.write_text('APPROVED_TEST')
        prompt.chmod(0o600)
        self.bin.write_text("#!/bin/sh\nif [ \"$1\" = login ]; then echo 'Logged in using ChatGPT'; elif [ \"$1\" = exec ]; then echo '{\"type\":\"turn.failed\"}'; else exit 99; fi\n")
        screen.write(slot / 'spec.json', {'number':1, 'codex':str(self.bin), 'prompt':str(prompt), 'mode':'read-only', 'cwd':str(self.project)})
        self.assertEqual(screen.runner(slot), 125)
        self.assertFalse((slot / 'resume.json').exists())
        self.assertEqual(screen.read(slot / 'result.json')['turns_completed'], 0)

    def test_completed_legacy_dispatches_next_job_and_preserves_explicit_resume(self):
        api = self.prepare_screen()
        api.values[2] = base.make_issue(2)
        queue.scan(api, self.store, self.cfg)
        with mock.patch.object(queue.sys.stdin, 'isatty', return_value=True), \
                mock.patch('builtins.input', return_value='SCHVALUJI 2'):
            digest = self.store.load()['jobs']['2']['digest']
            queue.approve(api, self.store, self.cfg, 2, digest[:12], 'screen')
        calls = self.root / 'calls.jsonl'
        self.bin.write_text('''#!/usr/bin/env python3
import json, sys
from pathlib import Path
with Path(%r).open('a') as f: f.write(json.dumps(sys.argv[1:])+'\\n')
if sys.argv[1:]==['login','status']:
 print('Logged in using ChatGPT', file=sys.stderr)
elif sys.argv[1]=='exec':
 assert sys.argv[-1]=='-' and 'PRIVATE_PROMPT_NOT_ARGV' in sys.stdin.read()
 for e in [{'type':'thread.started','thread_id':%r},{'type':'turn.started'},{'type':'turn.completed'}]: print(json.dumps(e))
elif sys.argv[1]=='resume':
 assert sys.argv[2:]==[%r]
''' % (str(calls), THREAD, THREAD))
        slots = []

        def finish_before_socket_seen(*args, **kwargs):
            self.assertEqual(Path(kwargs['cwd']), self.project)
            slot = screen.find_slot(self.root, args[0][-1])
            slots.append(slot)
            self.assertEqual(screen.runner(slot), 0)
            return mock.Mock(pid=1234, poll=lambda: 0)

        popen = subprocess.Popen
        with mock.patch.object(queue, 'prompt_for', return_value='PRIVATE_PROMPT_NOT_ARGV'), \
                mock.patch.object(screen.subprocess, 'Popen',
                                  side_effect=lambda *a, **kw: finish_before_socket_seen(*a, **kw)
                                  if a[0][0] == 'screen' else popen(*a, **kw)):
            queue.run_approved(api, self.store, self.cfg)

        jobs = self.store.load()['jobs']
        self.assertEqual([jobs[str(n)]['status'] for n in (1, 2)], ['done', 'done'])
        self.assertFalse(queue.legacy_resume_pending(self.store, jobs['1']))
        self.assertTrue(queue.legacy_resume_pending(self.store, {**jobs['1'], 'thread_id': None}))
        argv = [json.loads(x) for x in calls.read_text().splitlines()]
        self.assertEqual(sum(x[0] == 'exec' for x in argv), 2)
        self.assertNotIn('resume', [x[0] for x in argv])
        first, _ = screen.listing(self.root)
        self.assertTrue(first['turn_done'])
        self.assertFalse(first['screen_alive'])
        self.assertFalse(first['attachable'])
        self.assertEqual(first['thread_id'], jobs['1']['thread_id'])
        self.assertTrue((slots[0] / 'events.jsonl').is_file())
        with self.assertRaises(RuntimeError):
            screen.console_target(slots[0], {}, first['phase'])
        subprocess.run([str(self.bin), 'resume', first['thread_id']], cwd=self.project, check=True)
        self.assertEqual(json.loads(calls.read_text().splitlines()[-1]), ['resume', THREAD])
        with self.assertRaises(FileExistsError):
            screen.runner(slots[0])


if __name__ == '__main__':
    os.umask(0o077)
    unittest.main(verbosity=2)
