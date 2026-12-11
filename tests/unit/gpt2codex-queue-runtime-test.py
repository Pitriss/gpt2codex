"""Offline Queue runtime and generic artifact tests. No service, network or Codex."""
import base64
from concurrent.futures import ThreadPoolExecutor
import contextlib
import hashlib
import io
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location('queue_runtime_fixture', ROOT / 'gpt2codex-github-queue.py')
queue = importlib.util.module_from_spec(spec)
spec.loader.exec_module(queue)
runtime, documents = queue.runtime, queue.documents
import gpt2codex_queue_project as project
import gpt2codex_queue_screen as slots

STAMP = '2026-01-02T03:04:05Z'
ACTOR = {'login': 'Operator', 'id': 87}


def detail(name, body, number=1, actor=ACTOR):
    return {'artifact': {'number': number, 'id': 100 + number, 'type': 'generic',
                         'name': name, 'body': body, 'creator': actor,
                         'updated_by_actor': actor, 'created_at': STAMP, 'updated_at': STAMP},
            'versions': [{'version': 1, 'name': name, 'body': body, 'actor': actor}],
            'total_count': 1, 'has_next_page': False}


class Remote:
    def __init__(self, issue):
        self.payload = issue
        self.repo = 'fixture/queue'
        self.rows = []
        self.comments = []
        self.posts = 0
        self.failure = None
        self.comments_error = False

    def validate_repo(self):
        pass

    def issues(self):
        return [self.payload]

    def issue(self, number):
        return self.payload

    def actor_id(self):
        return ACTOR['id']

    def document_source(self, issue, kind, number):
        assert issue == self.payload['number'] and kind == 'artifact'
        return self.rows[number - 1]

    def issue_artifacts(self, number):
        return [row['artifact'] for row in self.rows]

    def post_artifact(self, number, name, body):
        self.posts += 1
        if self.failure == 'rejected':
            raise queue.PostRejected('Issue Artifact preview rejected')
        if self.failure == 'timeout-before':
            raise queue.QueueError('Write outcome unknown')
        self.rows.append(detail(name, body, len(self.rows) + 1))
        if self.failure == 'timeout-after':
            raise queue.QueueError('Write outcome unknown')
        return self.rows[-1]['artifact']

    def issue_comments(self, number):
        return self.comments

    def comment(self, number, body):
        self.comments.append({'user': ACTOR, 'body': body})
        if self.comments_error:
            raise queue.QueueError('Comment outcome unknown')

    def close(self, number):
        self.payload['state'] = 'closed'


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        self.config = self.root / 'config.json'
        self.cfg = {'version': 1, 'repository': 'fixture/queue', 'worker_hostname': queue.socket.gethostname(),
                    'allowed_authors': ['Operator'], 'project_roots': {'gpt2codex': str(self.workspace)},
                    'token_file': str(self.root / 'token.txt'), 'codex_bin': '/bin/true', 'execution_backend': 'exec'}
        home = mock.patch.object(Path, 'home', return_value=self.root)
        home.start()
        self.addCleanup(home.stop)

    def store(self):
        return queue.Store(self.workspace)

    def write_config(self):
        self.config.write_text(json.dumps(self.cfg))
        self.config.chmod(0o600)
        return hashlib.sha256(self.config.read_bytes()).hexdigest()

    def issue(self, section=''):
        return {'number': 14, 'id': 123, 'title': '[g2c] Read', 'state': 'open', 'user': ACTOR,
                'repository_url': queue.API + '/repos/' + self.cfg['repository'],
                'body': '### Projekt\ngpt2codex\n### Rezim\nread-only\n' + section + '### Zadani\nRead fixture'}


    def variant(self, mode):
        bundle = self.root / mode
        code = bundle / 'share/gpt2codex'
        code.mkdir(parents=True)
        for file in runtime.MODULES:
            (code / file).write_text('# fixture\n')
        bridge = bundle / 'bridge'
        gui = bundle / 'gui'
        for file in (bridge, gui):
            file.write_text('#!/bin/sh\nprintf "gpt2codex-runtime-ui-1\\n"\n')
            file.chmod(0o700)
        paths = {'bridge_cli': str(bridge), 'queue_dir': str(code), 'gui': str(gui)}
        if mode == 'prod':
            for name in ('share/applications/gpt2codex.desktop', 'share/gpt2codex/backends.json',
                         'bin/gpt2codex-open',
                         *(f'lib/fixture/gpt2codex/backends/libgpt2codex-backend-{b}.so' for b in runtime.BACKENDS)):
                file = bundle / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text('fixture\n')
                file.chmod(0o700)
            self.seal(paths)
        return paths

    def seal(self, paths, revision='a' * 64):
        manifest = runtime.production_manifest(runtime.production_files(paths), revision, '1.2.3')
        (Path(paths['queue_dir']) / runtime.MANIFEST).write_bytes(runtime.manifest_bytes(manifest))


class RuntimeTests(Fixture):
    def configure(self):
        self.cfg['runtime_mode'] = 'prod'
        self.cfg['runtime_paths'] = {mode: self.variant(mode) for mode in ('prod', 'dev')}
        self.cfg['bridge_cli'] = '/legacy/bridge'
        self.cfg['preapproved_projects'] = {'gpt2codex': {'enabled': False}}
        return self.write_config()

    def test_legacy_and_prod_default(self):
        self.cfg['bridge_cli'] = '/legacy/bridge'
        self.assertIsNone(runtime.selection(self.cfg))
        self.assertEqual(project.bridge_executable(self.cfg), '/legacy/bridge')
        self.assertEqual(queue.config_default('fixture/queue')['runtime_mode'], 'prod')
        self.assertEqual(queue.config_default('fixture/queue')['runtime_paths']['prod'],
                         {'bridge_cli': '/usr/bin/gpt2codex', 'gui': '/usr/bin/gpt2codex-gui',
                          'queue_dir': '/usr/share/gpt2codex'})
        with self.assertRaisesRegex(runtime.RuntimeError, 'Incomplete.*dev'):
            runtime.selection(self.cfg, 'dev')

    def test_complete_real_argv_same_root_and_no_mixed_modules(self):
        self.configure()
        programs = []
        for mode in ('prod', 'dev'):
            selected = runtime.selection(self.cfg, mode)
            root = runtime.workspace(self.cfg, None)
            worker = runtime.worker_argv(selected, self.config, root, ['watch', '--interval', '29'])
            gui = runtime.gui_argv(selected, self.config, root, [])
            self.assertEqual(worker[worker.index('--repo-root') + 1], str(self.workspace))
            self.assertEqual(gui[gui.index('--queue-repo-root') + 1], str(self.workspace))
            self.assertEqual(worker[-3:], ['watch', '--interval', '29'])
            self.assertIn(str(Path(selected['queue_dir']) / runtime.SCREEN), gui)
            programs.append((worker[4], gui[0]))
            with self.assertRaisesRegex(queue.QueueError, 'Wrong Queue runtime'):
                queue.bind_runtime({**self.cfg, 'runtime_mode': mode})
        self.assertNotEqual(*programs)
        helper = Path(self.cfg['runtime_paths']['dev']['queue_dir']) / runtime.SCREEN
        helper.unlink()
        helper.symlink_to(Path(self.cfg['runtime_paths']['prod']['queue_dir']) / runtime.SCREEN)
        with self.assertRaisesRegex(runtime.RuntimeError, 'DEV runtime missing'):
            runtime.selection(self.cfg, 'dev')

    def test_partial_prod_and_upgrade_rollback_generation(self):
        self.configure()
        paths = self.cfg['runtime_paths']['prod']
        directory = Path(paths['queue_dir'])
        helper = directory / runtime.APP_SERVER
        original = helper.read_bytes()
        manifest = directory / runtime.MANIFEST
        old_manifest = manifest.read_bytes()
        old = runtime.selection(self.cfg)
        helper.unlink()
        with self.assertRaisesRegex(runtime.RuntimeError, 'PROD runtime missing.*app_server'):
            runtime.selection(self.cfg)
        helper.write_bytes(b'# upgraded\n')
        with self.assertRaisesRegex(runtime.RuntimeError, 'PROD generation mismatch.*app_server'):
            runtime.selection(self.cfg)
        self.seal(paths, 'b' * 64)
        self.assertNotEqual(runtime.selection(self.cfg)['generation'], old['generation'])
        helper.write_bytes(original)
        manifest.write_bytes(old_manifest)
        self.assertEqual(runtime.selection(self.cfg), old)
        manifest.unlink()
        with self.assertRaisesRegex(runtime.RuntimeError, 'missing its runtime manifest'):
            runtime.selection(self.cfg)
        self.assertEqual(runtime.selection(self.cfg, 'dev')['mode'], 'dev')

    def test_managed_gui_launch_binds_generation_and_arguments(self):
        self.configure()
        self.cfg['runtime_mode'] = 'dev'
        self.write_config()
        selected = runtime.selection(self.cfg)
        argv = [runtime.__file__, '--config', str(self.config), '--expect-generation',
                selected['generation'], 'gui', '--queue-only']
        with mock.patch.object(sys, 'argv', argv), mock.patch.object(os, 'execve') as execute:
            runtime.main()
            binary, args, env = execute.call_args.args
            self.assertEqual(binary, selected['gui'])
            self.assertEqual(args, runtime.gui_argv(selected, self.config, self.workspace, ['--queue-only']))
            self.assertEqual(json.loads(env['G2C_GUI_RUNTIME']), {**selected, 'managed': True})
        Path(selected['gui']).write_text('#!/bin/sh\nexit 0\n')
        with mock.patch.object(sys, 'argv', argv), mock.patch.object(os, 'execve') as execute:
            with contextlib.redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit):
                runtime.main()
            self.assertIn('generation changed', errors.getvalue())
            execute.assert_not_called()
        with self.assertRaisesRegex(runtime.RuntimeError, 'DEV GUI cannot show'):
            runtime.verify_gui_ui(runtime.selection(self.cfg))

    def test_switch_refuses_live_app_server_even_after_job_finishes(self):
        revision = self.configure()
        store = self.store()
        with mock.patch.object(queue, 'service_command', return_value=123) as systemd, \
                mock.patch.object(queue, 'service_runtime', return_value={'launcher': True}):
            lock = store.state_dir / 'project-gpt2codex.app-server.lock'
            with queue._queue_file_lock(lock, queue.fcntl.LOCK_EX, 'fixture'):
                with self.assertRaisesRegex(queue.QueueError, 'Live app-server session'):
                    queue.switch_runtime(self.config, store, 'dev', revision)
            systemd.assert_called_once_with('show')
            systemd.reset_mock()
            store.save({'version': 1, 'jobs': {'1': {'status': 'done', 'backend': queue.app_server.BACKEND,
                          'app_console': {'server': {'pid': 321, 'ticks': 12, 'boot': 'fixture'}}}}})
            with mock.patch.object(queue.app_server, 'process_matches', return_value=True):
                with self.assertRaisesRegex(queue.QueueError, 'live or unverified app-server'):
                    queue.switch_runtime(self.config, store, 'dev', revision)
            systemd.assert_called_once_with('show')

    def switched(self, revision, jobs=None, fail=False, target='dev'):
        store = self.store()
        with store.lock():
            store.save({'version': 1, 'jobs': jobs or {}})
        selected = runtime.selection(self.cfg)
        with mock.patch.object(queue, 'service_command', return_value=123) as systemd, \
                mock.patch.object(queue, 'service_runtime', return_value={'launcher': True, 'runtime': selected}), \
                mock.patch.object(queue, 'require_worker_process_stop'), \
                mock.patch.object(queue, 'wait_runtime',
                                  side_effect=[queue.QueueError('fixture'), None] if fail else None) as wait:
            if fail:
                with self.assertRaisesRegex(queue.QueueError, 'Previous Worker restored'):
                    queue.switch_runtime(self.config, store, target, revision)
            else:
                queue.switch_runtime(self.config, store, target, revision)
            expected = [mock.call(store, self.config, runtime.selection(self.cfg, target))]
            if fail:
                expected.append(mock.call(store, self.config, selected))
            self.assertEqual(wait.call_args_list, expected)
        self.assertEqual(store.load()['jobs'], jobs or {})
        return [call.args[0] for call in systemd.call_args_list]

    def test_dev_cannot_reuse_a_prod_component(self):
        self.configure()
        self.cfg['runtime_paths']['dev']['bridge_cli'] = self.cfg['runtime_paths']['prod']['bridge_cli']
        with self.assertRaisesRegex(runtime.RuntimeError, 'shares PROD component'):
            runtime.selection(self.cfg, 'dev')
        self.assertEqual(runtime.selection(self.cfg, 'prod')['mode'], 'prod')

    def test_switch_changes_only_mode(self):
        revision = self.configure()
        self.assertEqual(self.switched(revision, {'1': {'status': 'pending'}}), ['show', 'stop', 'start'])
        self.assertEqual(queue.load_config(self.config), {**self.cfg, 'runtime_mode': 'dev'})

    def legacy_job(self, number=14):
        return {'number': number, 'backend': 'screen', 'status': 'done',
                'screen_slot': f'q{number}-123456789abc', 'thread_id': '12345678-1234-1234-1234-123456789abc'}

    def test_removed_legacy_slots_allow_prod_switch(self):
        self.configure()
        self.cfg['runtime_mode'] = 'dev'
        revision = self.write_config()
        store = self.store()
        (store.log_dir / 'screens').mkdir(mode=0o700)
        jobs = {str(n): self.legacy_job(n) for n in (8, 14, 34)}
        removed = store.log_dir / 'screens' / jobs['14']['screen_slot']
        removed.mkdir(mode=0o700)
        removed.rmdir()
        with mock.patch.object(Path, 'iterdir', return_value=[]):
            self.assertEqual(self.switched(revision, jobs, target='prod'), ['show', 'stop', 'start'])
        self.assertEqual(queue.load_config(self.config), {**self.cfg, 'runtime_mode': 'prod'})

    def test_runtime_switch_rolls_back_after_failed_start(self):
        self.configure()
        self.cfg['runtime_mode'] = 'dev'
        revision = self.write_config()
        job = self.legacy_job()
        contents = self.config.read_bytes()
        with mock.patch.object(slots, 'legacy_slot_process_present', return_value=False):
            self.assertEqual(self.switched(revision, {'14': job}, fail=True, target='prod'),
                             ['show', 'stop', 'start', 'stop', 'start'])
        self.assertEqual(self.config.read_bytes(), contents)

    def test_busy_or_unresolved_or_revision_race_cannot_stop_worker(self):
        revision = self.configure()
        store = self.store()
        with queue.project_execution_lock(store, 'gpt2codex'):
            with self.assertRaisesRegex(queue.QueueError, 'execution is active'):
                queue.switch_runtime(self.config, store, 'dev', revision)
        with self.assertRaises(queue.PermissionConflict):
            queue.switch_runtime(self.config, store, 'dev', 'stale-revision')
        for status in ('running', 'unknown', 'stale', *queue.APPROVED_STATES):
            with self.subTest(status=status):
                store.save({'version': 1, 'jobs': {'1': {'status': status, 'started_at': 1}}})
                with mock.patch.object(queue, 'service_command', return_value=123) as command, \
                        mock.patch.object(queue, 'service_runtime', return_value={'launcher': True}):
                    with self.assertRaisesRegex(queue.QueueError, 'unresolved claim'):
                        queue.switch_runtime(self.config, store, 'dev', revision)
                    command.assert_called_once_with('show')

    def test_launcher_uses_stable_control_even_if_selected_build_missing(self):
        self.configure()
        self.cfg['runtime_mode'] = 'dev'
        self.cfg['runtime_paths']['dev']['gui'] = str(self.root / 'missing')
        self.write_config()
        with mock.patch.object(sys, 'argv', [runtime.__file__, '--config', str(self.config),
                                             'queue', 'runtime-status']), \
                mock.patch.object(os, 'execve') as execute:
            runtime.main()
        _, argv, env = execute.call_args.args
        self.assertEqual(argv[4], str(ROOT / runtime.WORKER))
        self.assertEqual(argv[-1], 'runtime-status')
        self.assertNotIn('G2C_QUEUE_LAUNCHER', env)

    def test_checkout_control_uses_its_own_helper_with_prod_selected(self):
        revision = self.configure()
        command = ['runtime-switch', 'dev', '--revision', revision]
        with mock.patch.object(sys, 'argv', [runtime.__file__, '--config', str(self.config), 'queue', *command]), \
                mock.patch.object(os, 'execve') as execute:
            runtime.main()
        _, argv, env = execute.call_args.args
        self.assertEqual(argv[4], str(ROOT / runtime.WORKER))
        self.assertEqual(argv[-len(command):], command)
        self.assertNotIn('G2C_QUEUE_LAUNCHER', env)

    def test_changed_running_dev_requires_restart_before_switch(self):
        self.configure()
        self.cfg['runtime_mode'] = 'dev'
        revision = self.write_config()
        active = runtime.selection(self.cfg)
        (Path(active['queue_dir']) / runtime.WORKER).write_text('# patched fixture\n')
        with mock.patch.object(queue, 'service_command', return_value=123) as systemd, \
                mock.patch.object(queue, 'service_runtime', return_value={'launcher': True, 'runtime': active}):
            with self.assertRaisesRegex(queue.QueueError, 'rollback cannot be guaranteed'):
                queue.switch_runtime(self.config, self.store(), 'prod', revision)
        systemd.assert_called_once_with('show')

    def test_cgroup_safety(self):
        revision = self.configure()
        store = self.store()
        selected = runtime.selection(self.cfg)
        with mock.patch.object(queue, 'service_command', return_value=123) as systemd, \
                mock.patch.object(queue, 'service_runtime', return_value={'launcher': True, 'runtime': selected}), \
                mock.patch.object(runtime, 'verify_gui_ui'), \
                mock.patch.object(queue.subprocess, 'run', return_value=mock.Mock(returncode=0, stdout='control-group')):
            with self.assertRaisesRegex(queue.QueueError, 'KillMode=process'):
                queue.switch_runtime(self.config, store, 'dev', revision)
            systemd.assert_called_once_with('show')

    def test_removed_slot_process_evidence(self):
        store = self.store()
        job = self.legacy_job()
        name = job['screen_slot'].encode()
        proc = self.root / 'proc'
        child = proc / '123'
        child.mkdir(parents=True)
        (child / 'status').write_text(f'Uid:\t{os.getuid()}\t{os.getuid()}\n')
        with mock.patch.object(Path, 'iterdir', return_value=[child]):
            for comm, argv, pending in (
                    (b'screen', b'SCREEN -D -m -S g2c-manual\0', False),
                    (b'screen', b'SCREEN -D -m -S g2c' + name + b'\0', True),
                    (b'screen', b'SCREEN\0' + b'123.g2c' + name + b'\0', True),
                    (b'python3', b'python3\0/dev/gpt2codex_queue_screen.py\0runner\0' + name + b'\0', True),
                    (b'python3', b'python3\0/dev/gpt2codex_queue_screen.py\0runner\0' + name + b'0\0', False)):
                with self.subTest(comm=comm, pending=pending):
                    (child / 'comm').write_bytes(comm)
                    (child / 'cmdline').write_bytes(argv)
                    self.assertIs(queue.legacy_resume_pending(store, job), pending)
            (child / 'cmdline').unlink()
            self.assertTrue(queue.legacy_resume_pending(store, job))

    def test_slot_absence_requires_valid_path_and_process_access(self):
        store = self.store()
        job = self.legacy_job()
        root = store.log_dir / 'screens'
        slot = root / job['screen_slot']
        with mock.patch.object(slots, 'legacy_slot_process_present', return_value=False) as probe:
            for number, name in ((15, slot.name), (14, 'q14-bad'), (14, ''), (True, slot.name)):
                self.assertTrue(queue.legacy_resume_pending(store, {**job, 'number': number, 'screen_slot': name}))
            root.symlink_to(self.root / 'missing-root')
            self.assertTrue(queue.legacy_resume_pending(store, job))
            root.unlink()
            root.mkdir(mode=0o700)
            slot.symlink_to(self.root / 'missing-slot')
            self.assertTrue(queue.legacy_resume_pending(store, job))
            slot.unlink()
            slot.touch(mode=0o600)
            self.assertTrue(queue.legacy_resume_pending(store, job))
            probe.assert_not_called()
        with mock.patch.object(slots, 'private', side_effect=PermissionError):
            self.assertTrue(queue.legacy_resume_pending(store, job))
        slot.unlink()
        with mock.patch.object(slots, 'legacy_slot_process_present', side_effect=PermissionError):
            self.assertTrue(queue.legacy_resume_pending(store, job))

    def test_existing_slot_lifecycle(self):
        store = self.store()
        job = self.legacy_job()
        root = store.log_dir / 'screens'
        root.mkdir(mode=0o700)
        slot = root / job['screen_slot']
        slot.mkdir(mode=0o700)
        with mock.patch.object(slots, 'legacy_slot_process_present') as probe:
            self.assertTrue(queue.legacy_resume_pending(store, job))
            probe.assert_not_called()
        result = {'phase': 'turn_finished', 'thread_id': job['thread_id'], 'exit_code': 0,
                  'finished_at': 1, 'turns_started': 1, 'turns_completed': 1}
        slots.write(slot / 'result.json', result)
        for stage, pending in (('turn_finished', True), ('tui_starting', True), ('tui_exited', False),
                               ('tui_failed', False), ('tui_ready', True), ('unrecognized', True)):
            with self.subTest(stage=stage):
                slots.write(slot / 'phase.json', {**result, 'phase': stage})
                self.assertIs(queue.legacy_resume_pending(store, job), pending)
        slots.write(slot / 'phase.json', {**result, 'phase': 'tui_ready'})
        slots.write(slot / 'identity.json', {'full_id': '123.g2cwrong-slot', 'pid': 123})
        self.assertTrue(queue.legacy_resume_pending(store, job))
        with mock.patch.object(slots, 'identity', side_effect=PermissionError):
            self.assertTrue(queue.legacy_resume_pending(store, job))
        with mock.patch.object(slots, 'identity', return_value={'full_id': '123.g2c' + slot.name}):
            self.assertFalse(queue.legacy_resume_pending(store, job))
        result['automatic_resume'] = False
        slots.write(slot / 'result.json', result)
        slots.write(slot / 'phase.json', result)
        self.assertFalse(queue.legacy_resume_pending(store, job))

    def test_rebuilt_runtime_invalidates_approval(self):
        self.configure()
        self.cfg['runtime_mode'] = 'dev'
        cfg = queue.bind_runtime(self.cfg, require_local=False)
        job = {}
        queue.bind_approval(cfg, job)
        self.assertTrue(queue.same_runtime(cfg, job))
        Path(cfg['_runtime']['gui']).write_text('rebuilt')
        changed = queue.bind_runtime(self.cfg, require_local=False)
        self.assertFalse(queue.same_runtime(changed, job))


class AppServerReapprovalTests(Fixture):
    def setUp(self):
        super().setUp()
        self.cfg.update(runtime_mode='dev', execution_backend='app-server',
                        runtime_paths={'dev': self.variant('dev')})
        self.write_config()
        selected = runtime.selection(self.cfg)
        helper = Path(selected['queue_dir']) / runtime.WORKER
        self.enterContext(mock.patch.object(queue, '__file__', str(helper)))
        self.bound = {**queue.bind_runtime(self.cfg), '_preapproval_config_path': str(self.config)}
        self.generation = selected['generation']
        self.store = self.store()
        self.api = Remote({**self.issue(), 'number': 89})
        self.api.payload['body'] = self.api.payload['body'].replace('read-only', 'workspace-write')
        self.binding = {'root': str(self.workspace), 'directories': {'tmp': ['fixture', 1, 2]}}
        self.enterContext(mock.patch.object(queue, 'workspace_for_approval', return_value=self.binding))
        self.service = self.enterContext(mock.patch.object(queue, 'service_command', return_value=os.getpid()))
        queue.record_runtime(self.store, self.bound, self.workspace)
        self.job = {
            **queue.compact(queue.remote_item(self.api, self.api.payload, self.bound)),
            'status': 'approved-app-server', 'backend': 'app-server',
            'worker_host': self.cfg['worker_hostname'], 'runtime_generation': '0' * 64,
            'workspace_binding': self.binding,
            'block': {'code': 'preflight_refused', 'message': 'Fixture', 'at': 42},
        }
        self.digest = self.job['digest']
        self.save(self.job)

    def save(self, job):
        with self.store.lock():
            self.store.save({'version': 1, 'jobs': {'89': job}})

    def reapprove(self, *, digest=None, generation=None, confirmation='REAPPROVE 89'):
        queue.gui_reapprove_app_server(
            self.api, self.store, self.bound, 89, digest if digest is not None else self.digest,
            generation if generation is not None else self.generation, confirmation)

    def test_issue_89_cli_renews_only_runtime_binding_and_removes_block(self):
        args = ['--config', str(self.config), '--repo-root', str(self.workspace),
                'gui-reapprove-app-server', '89', '--digest', self.digest,
                '--generation', self.generation, '--confirmation', 'REAPPROVE 89']
        with mock.patch.object(queue, 'read_token', return_value='fixture'), \
                mock.patch.object(queue, 'GitHub', return_value=self.api), \
                mock.patch.object(queue, 'run_one') as launch:
            self.assertEqual(queue.main(args), 0)
            with self.assertRaises(queue.QueueError):
                queue.main(args)
            launch.assert_not_called()
        expected = {**self.job, 'runtime_generation': self.generation}
        del expected['block']
        self.assertEqual(queue._approved_jobs(self.store), [(89, expected)])
        self.assertTrue(queue.same_runtime(self.bound, expected))
        self.assertEqual(self.service.call_args_list, [mock.call('show')])

    def test_detail_only_offers_reapproval_for_eligible_open_issue(self):
        def generation():
            with contextlib.redirect_stdout(io.StringIO()) as output:
                queue.gui_detail(self.api, self.store, self.bound, 89)
            return json.loads(output.getvalue())['reapproval_generation']

        self.assertEqual(generation(), self.generation)
        self.api.payload['state'] = 'closed'
        self.assertIsNone(generation())
        self.api.payload['state'] = 'open'
        self.save({**self.job, 'thread_id': 'thread-7'})
        self.assertIsNone(generation())

    def test_changed_digest_closed_issue_and_foreign_identity(self):
        original = self.api.payload
        for changes in ({'body': original['body'] + ' edited'}, {'state': 'closed'},
                        {'id': original['id'] + 1}, {'number': 90},
                        {'repository_url': queue.API + '/repos/foreign/queue'}):
            with self.subTest(changes=changes):
                self.api.payload = {**original, **changes}
                with self.assertRaises(queue.QueueError):
                    self.reapprove()
                self.assertEqual(self.store.load()['jobs']['89'], self.job)
        self.api.payload = original
        for digest in (self.digest[:12], 'f' * 64):
            with self.subTest(digest=digest), self.assertRaises(queue.QueueError):
                self.reapprove(digest=digest)

    def test_refuses_wrong_generation_and_missing_confirmation(self):
        with self.assertRaisesRegex(queue.QueueError, 'confirmation'):
            self.reapprove(confirmation='SCHVALUJI 89')
        with self.assertRaisesRegex(queue.QueueError, 'Selected DEV'):
            self.reapprove(generation='0' * 64)
        queue.record_runtime(self.store, {**self.bound, '_runtime': {
            **self.bound['_runtime'], 'generation': '0' * 64}}, self.workspace)
        with self.assertRaisesRegex(queue.QueueError, 'Running Worker'):
            self.reapprove()
        self.assertEqual(self.store.load()['jobs']['89'], self.job)

    def test_refuses_rebuilt_selection_and_changed_workspace_binding(self):
        with mock.patch.object(queue, 'workspace_for_approval', return_value={'root': 'another root'}):
            with self.assertRaisesRegex(queue.QueueError, 'workspace storage changed'):
                self.reapprove()
        Path(self.bound['_runtime']['gui']).write_text('#!/bin/sh\n# rebuilt fixture\nexit 1\n')
        with self.assertRaisesRegex(queue.QueueError, 'Runtime build changed'):
            self.reapprove()
        self.assertEqual(self.store.load()['jobs']['89'], self.job)

    def test_refuses_claim_evidence_and_ineligible_jobs(self):
        for changes in ({'status': 'running'}, {'status': 'unknown'}, {'started_at': 7},
                        {'claim': {'id': 7}}, {'thread_id': 'thread-7'},
                        {'app_turn_state': {'active': 'turn-7'}}, {'backend': 'project-screen'},
                        {'mode': 'read-only'}, {'block': None}):
            with self.subTest(changes=changes):
                job = {**self.job, **changes}
                self.save(job)
                with self.assertRaisesRegex(queue.QueueError, 'never-claimed'):
                    self.reapprove()
                self.assertEqual(self.store.load()['jobs']['89'], job)

    def test_refuses_a_claim_published_during_remote_validation(self):
        claimed = {**self.job, 'status': 'running', 'started_at': 7}

        def claim(_number):
            self.save(claimed)
            return self.api.payload

        with mock.patch.object(self.api, 'issue', side_effect=claim):
            with self.assertRaisesRegex(queue.QueueError, 'Local approval changed'):
                self.reapprove()
        self.assertEqual(self.store.load()['jobs']['89'], claimed)

    def test_concurrent_reapproval_has_one_winner(self):
        ready = threading.Barrier(2)

        def fetch(_number):
            ready.wait(timeout=5)
            return self.api.payload

        def submit():
            try:
                self.reapprove()
                return 'approved'
            except queue.QueueError as exc:
                return str(exc)

        with mock.patch.object(self.api, 'issue', side_effect=fetch), ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: submit(), range(2)))
        self.assertCountEqual(results, ['approved', 'Local approval changed; refresh Queue'])
        self.assertNotIn('block', self.store.load()['jobs']['89'])


class DocumentTests(Fixture):
    def setUp(self):
        super().setUp()
        managed = self.root / 'managed'
        managed.mkdir()
        directories = {}
        for kind in ('tmp', 'log'):
            target = managed / kind
            target.mkdir()
            (self.workspace / ('.' + kind)).symlink_to(target)
            st = target.stat()
            directories[kind] = [str(target), st.st_dev, st.st_ino]
        self.binding = {'root': str(self.workspace), 'directories': directories}
        self.store = self.store()
        patch = mock.patch.object(project, 'workspace_binding', return_value=self.binding)
        patch.start()
        self.addCleanup(patch.stop)
        self.text = 'Příliš žluťoučký kůň\n' * 2400
        self.digest = hashlib.sha256(self.text.encode()).hexdigest()

    def request(self):
        api = Remote(self.issue(f'### Dokumenty\nartifact:1 {self.digest}\n'))
        api.rows.append(detail('notes.md', self.text))
        return api

    def register_output(self):
        lease = mock.patch.object(project, 'registry_lease')
        self.addCleanup(lease.stop)
        lease.start()
        metadata = mock.patch.object(project, 'registered_metadata')
        self.addCleanup(metadata.stop)
        metadata.start()

    def test_document_approval_claim_prompt_read_only(self):
        self.cfg['preapproved_projects'] = {'gpt2codex': {'enabled': True}}
        api = self.request()
        api.payload['body'] = api.payload['body'].replace('### Dokumenty', '### Schvaleni\npreapproved\n### Dokumenty')
        queue.scan(api, self.store, self.cfg)
        job = self.store.load()['jobs']['14']
        self.assertEqual(job['status'], 'preapproved')
        self.assertNotIn('workspace_binding', job['preapproval'])
        def run(cmd, project_dir, env, item, *_):
            self.assertTrue(any('extends=":read-only"' in arg for arg in cmd))
            self.assertFalse(any('="write"' in arg for arg in cmd))
            self.assertNotIn('--add-dir', cmd)
            self.assertIn(self.digest, queue.prompt_for(item))
            path = self.workspace / '.tmp/issue-14/documents/notes.md'
            self.assertEqual(path.read_bytes(), self.text.encode())
            return 0
        with mock.patch.object(queue.rules, 'launch_check'), mock.patch.object(queue, 'run_exec', side_effect=run):
            self.assertEqual(queue.run_one(api, self.store, self.cfg, 14), 0)

    def test_modified_artifact_and_cross_issue_comment_rejected(self):
        api = self.request()
        api.rows[0]['versions'][0]['version'] = 2
        with self.assertRaisesRegex(queue.QueueError, 'immutable'):
            queue.remote_item(api, api.payload, self.cfg)
        api.payload = self.issue(f'### Dokumenty\ncomment:1 {self.digest}\n')
        body = 'g2c-document-v1 notes.md\n' + base64.b64encode(self.text.encode()).decode()
        with mock.patch.object(api, 'document_source', return_value={
            'id': 1, 'issue_url': queue.API + '/repos/fixture/queue/issues/15',
            'user': ACTOR, 'updated_at': STAMP, 'created_at': STAMP, 'body': body
        }):
            with self.assertRaisesRegex(queue.QueueError, 'different repository or Issue'):
                queue.remote_item(api, api.payload, self.cfg)

    def test_unicode_size_sha_and_patch_disguise(self):
        for text, reason in [('č' * (documents.MAX_FILE // 2 + 1), 'size'),
                             ('\x00', 'size'),
                             ('diff --git a/a b/a\n', 'patch manifest')]:
            with self.subTest(reason=reason):
                api = self.request()
                digest = hashlib.sha256(text.encode()).hexdigest()
                api.payload['body'] = api.payload['body'].replace(self.digest, digest)
                api.rows[0] = detail('notes.md', text)
                with self.assertRaisesRegex(queue.QueueError, reason):
                    queue.remote_item(api, api.payload, self.cfg)
        api = self.request()
        api.rows[0] = detail('notes.md', self.text + '.')
        with self.assertRaisesRegex(queue.QueueError, 'SHA256'):
            queue.remote_item(api, api.payload, self.cfg)

    def test_install_refuses_modified_bytes_and_symlink(self):
        api = self.request()
        item = queue.remote_item(api, api.payload, self.cfg)
        docs, payloads = item['documents'], item['_document_payloads']
        documents.install(self.binding, 14, docs, payloads)
        documents.install(self.binding, 14, docs, payloads)
        pathname = self.workspace / documents.relative_document(14, 'notes.md')
        pathname.write_text('changed')
        with self.assertRaisesRegex(documents.DocumentError, 'identity changed'):
            documents.verify_installed(self.binding, 14, docs)
        pathname.unlink()
        pathname.symlink_to(self.root / 'foreign.md')
        with self.assertRaises(OSError):
            documents.install(self.binding, 14, docs, payloads)

    def publication(self, failure=None, closed=False):
        self.register_output()
        (self.workspace / 'report.md').write_text(self.text)
        api = Remote(self.issue())
        queue.scan(api, self.store, self.cfg)
        if closed:
            api.close(14)
        api.failure = failure
        return api

    def test_publish_large_once_closed_and_link_notice(self):
        api = self.publication(closed=True)
        self.assertTrue(queue.publish_artifacts(api, self.store, self.cfg, 14, 'report.md'))
        self.assertTrue(queue.publish_artifacts(api, self.store, self.cfg, 14))
        self.assertEqual(api.posts, 1)
        self.assertEqual(len(api.comments), 1)
        body = api.comments[0]['body']
        self.assertIn(self.digest, body)
        self.assertIn('artifact:1', body)
        self.assertNotIn(self.text, body)
        self.assertEqual(api.rows[0]['artifact']['body'], self.text)

    def test_timeout_after_post_reconciles_without_local_file_or_second_post(self):
        api = self.publication('timeout-after')
        self.assertFalse(queue.publish_artifacts(api, self.store, self.cfg, 14, 'report.md'))
        (self.workspace / 'report.md').unlink()
        api.failure = None
        self.assertTrue(queue.publish_artifacts(api, self.store, self.cfg, 14))
        self.assertEqual(api.posts, 1)

    def test_timeout_before_post_is_never_reposted(self):
        api = self.publication('timeout-before')
        self.assertFalse(queue.publish_artifacts(api, self.store, self.cfg, 14, 'report.md'))
        api.failure = None
        self.assertFalse(queue.publish_artifacts(api, self.store, self.cfg, 14))
        self.assertEqual(api.posts, 1)

    def test_rejection_retry_and_foreign_readback_conflict(self):
        api = self.publication('rejected')
        self.assertFalse(queue.publish_artifacts(api, self.store, self.cfg, 14, 'report.md'))
        job = self.store.load()['jobs']['14']
        name = job['artifact_outbox'][0]['remote_name']
        api.rows.append(detail(name, self.text, actor={'login': 'Other', 'id': 88}))
        api.failure = None
        self.assertFalse(queue.publish_artifacts(api, self.store, self.cfg, 14))
        self.assertEqual(api.posts, 1)
        api.rows.clear()
        self.assertTrue(queue.publish_artifacts(api, self.store, self.cfg, 14))
        self.assertEqual(api.posts, 2)

    def test_outbox_from_structured_read_only_report(self):
        api = self.publication()
        with mock.patch.object(queue.sys.stdin, 'isatty', return_value=True), \
                mock.patch('builtins.input', return_value='SCHVALUJI 14'):
            queue.approve(api, self.store, self.cfg, 14, self.store.load()['jobs']['14']['digest'][:12])

        def run(_cmd, _cwd, _env, item, *_):
            report = {'issue': 14, 'request_sha256': item['digest'], 'run_nonce': item['_handoff_nonce'],
                      'implemented': ['Přečten testovací dokument.'], 'files': [], 'tests': [],
                      'limitations': [], 'next_step': [], 'artifacts': ['report.md']}
            item['_handoff_report_path'].write_text(json.dumps(report))
            return 0

        with mock.patch.object(queue.rules, 'launch_check'), mock.patch.object(queue, 'run_exec', side_effect=run):
            self.assertEqual(queue.run_one(api, self.store, self.cfg, 14), 0)
        job = self.store.load()['jobs']['14']
        self.assertEqual(job['status'], 'done')
        self.assertEqual(job['handoff']['report_diagnostic'], 'structured_report')
        self.assertEqual(job['artifact_outbox'][0]['phase'], 'published')
        self.assertEqual(api.posts, 1)
        self.assertEqual(api.payload['state'], 'closed')

    def test_edited_issue_never_reuses_existing_publication(self):
        api = self.publication('timeout-after')
        self.assertFalse(queue.publish_artifacts(api, self.store, self.cfg, 14, 'report.md'))
        api.payload['body'] += ' modified'
        with self.assertRaisesRegex(queue.QueueError, 'Issue request changed'):
            queue.publish_artifacts(api, self.store, self.cfg, 14)
        self.assertEqual(api.posts, 1)
        self.assertFalse(api.comments)

    def test_notice_retry_after_lost_ack_and_wrong_issue(self):
        api = self.publication()
        api.comments_error = True
        self.assertFalse(queue.publish_artifacts(api, self.store, self.cfg, 14, 'report.md'))
        api.payload['id'] += 1
        with self.assertRaisesRegex(queue.QueueError, 'Issue identity'):
            queue.publish_artifacts(api, self.store, self.cfg, 14)
        api.payload['id'] -= 1
        self.assertTrue(queue.publish_artifacts(api, self.store, self.cfg, 14))
        self.assertEqual((api.posts, len(api.comments)), (1, 1))

    def test_selection_rejects_traversal_internal_paths_symlink_and_denied_profile(self):
        self.publication()
        job = self.store.load()['jobs']['14']
        (self.workspace / 'symlink.md').symlink_to(self.workspace / 'report.md')
        for path in ('../report.md', 'symlink.md', '.log/github-queue/report.md',
                     '.patches/issue-3/report.patch', '.codex/private.json', 'auth.json'):
            with self.subTest(path=path):
                with self.assertRaises((documents.DocumentError, OSError)):
                    documents.output_file(self.cfg, job, path)
        self.cfg['preapproved_projects'] = {'gpt2codex': {'sandbox': {'deny_paths': [str(self.workspace / 'report.md')]}}}
        with self.assertRaisesRegex(documents.DocumentError, 'denied'):
            documents.output_file(self.cfg, job, 'report.md')

    def test_preview_http_transport_and_post_shape(self):
        requests = []
        def request(req, timeout):
            requests.append(req)
            return io.BytesIO(b'[]' if req.method == 'GET' and 'page=' in req.full_url else b'{}')

        github = queue.GitHub('fixture-token', 'fixture/queue')
        with mock.patch.object(queue.urllib.request, 'build_opener') as opener, \
                mock.patch.object(queue.urllib.request, 'urlopen') as legacy:
            opener.return_value.open.side_effect = request
            self.assertEqual(list(github.issue_artifacts(14)), [])
            github.document_source(14, 'artifact', 3)
            github.post_artifact(14, 'report.md', self.text)
            self.assertIsInstance(opener.call_args.args[0], queue.NoRedirect)
            legacy.assert_not_called()
        self.assertTrue(all(req.get_header('X-github-api-version') == '2026-03-10' for req in requests))
        self.assertTrue(requests[1].full_url.endswith('/issues/14/artifacts/3?per_page=1'))
        self.assertEqual(requests[2].method, 'POST')
        self.assertEqual(json.loads(requests[2].data),
                         {'type': 'generic', 'name': 'report.md', 'body': self.text})

    def test_publication_schema_and_cli_help_offline(self):
        schema = queue.handoff.schema({'number': 14, 'digest': self.digest, '_handoff_nonce': 'fixture',
                                      '_artifact_report': True})
        self.assertIn('artifacts', schema['required'])
        self.assertEqual(documents.selections({'artifacts': ['report.md']}), ['report.md'])
        for report in ({'artifacts': 'report.md'}, {'artifacts': ['report.md'] * 2}):
            with self.assertRaises(documents.DocumentError):
                documents.selections(report)
        options = [sys.executable, '-E', '-s', '-B', str(ROOT / runtime.WORKER), '--help']
        output = subprocess.check_output(options, text=True)
        for verb in ('publish-artifact', 'publish-artifacts', 'runtime-switch', 'runtime-status'):
            self.assertIn(verb, output)


if __name__ == '__main__':
    unittest.main(verbosity=2)
