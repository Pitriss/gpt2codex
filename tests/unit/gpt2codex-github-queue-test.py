#!/usr/bin/env python3
"""Offline queue regression tests. No real GitHub, Git, Codex, or sessions."""
import base64
import contextlib
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess

# Repository imports remain explicit when this test is run directly.
import sys as _g2c_sys
_G2C_REPO = Path(__file__).resolve().parents[2]
if str(_G2C_REPO) not in _g2c_sys.path:
    _g2c_sys.path.insert(0, str(_G2C_REPO))
import tempfile
import threading
import tomllib
import unittest
from unittest import mock
import gpt2codex_queue_project as project_backend

SCRIPT = (_G2C_REPO / 'gpt2codex-github-queue.py')
spec = importlib.util.spec_from_file_location("g2c_github_queue", SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class FakeGitHub:
    def __init__(self, issues):
        self.values = {x["number"]: x for x in issues}
        self.comments = []
        self.closed = []
        self.private = True

    def validate_repo(self):
        if not self.private:
            raise module.QueueError("public repository")

    def issues(self):
        return iter(self.values.values())

    def issue(self, number):
        return self.values[number]

    def comment(self, number, body):
        self.comments.append((number, body))

    def close(self, number):
        self.closed.append(number)


def make_issue(number=1, login="Pitriss", project="kencoder", mode="read-only", task="List files"):
    return {
        "id": number + 10000,
        "number": number,
        "state": "open",
        "title": f"[g2c] task {number}",
        "body": f"### Projekt\n\n{project}\n\n### Rezim\n\n{mode}\n\n### Zadani\n\n{task}\n",
        "user": {"login": login},
    }


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        # Match the canonical roots returned by the real bridge even when
        # the fixture is created through a managed scratch symlink.
        self.root = Path(self.temp.name).resolve()
        # Tests must never write approvals into the real user's state home.
        self.patch_home = mock.patch.dict(os.environ, {"HOME": str(self.root)})
        self.patch_home.start()
        self.addCleanup(self.patch_home.stop)
        self.patch_state = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "persist")})
        self.patch_state.start()
        self.addCleanup(self.patch_state.stop)
        (self.root / ".tmp").mkdir(mode=0o700)
        (self.root / ".log").mkdir(mode=0o700)
        self.project = self.root / "work"
        self.project.mkdir()
        self.bin = self.root / "mock-codex"
        self.bin.write_text('#!/bin/sh\nprintf "MOCK RESULT\\n"\nexit 0\n')
        self.bin.chmod(0o700)
        self.cfg = {
            "repository": "Pitriss/gpt2codex-queue",
            "execution_backend": "exec",
            "allowed_authors": ["Pitriss"],
            "project_roots": {"kencoder": str(self.project)},
            "codex_bin": str(self.bin),
            "worker_hostname": "test-worker",
        }
        self.store = module.Store(self.root)
        self.workspace_binding = {
            'root': str(self.project), 'directories': {},
        }
        for kind in ('tmp', 'log'):
            target = self.root / 'storage/kencoder' / kind
            target.mkdir(parents=True)
            (self.project / ('.' + kind)).symlink_to(target)
            info = target.stat()
            self.workspace_binding['directories'][kind] = [str(target), info.st_dev, info.st_ino]
        bridge = mock.patch.object(project_backend, 'workspace_binding', return_value=self.workspace_binding)
        self.storage_probe = bridge.start()
        self.addCleanup(bridge.stop)

    def test_watch_poll_interval(self):
        watch = ['--repo-root', str(self.root), 'watch']
        for flags, seconds in (([], 20), (['--interval', '20'], 20),
                               (['--interval', '19'], None), (['--interval', '60'], 60)):
            with self.subTest(flags=flags), \
                    mock.patch.object(module, 'load_config', return_value=self.cfg), \
                    mock.patch.object(module, 'read_token', return_value='unused-fixture'), \
                    mock.patch.object(module, 'GitHub'), \
                    mock.patch.object(module, 'worker_event'), \
                    mock.patch.object(module, 'scan', return_value=[]) as scan, \
                    mock.patch.object(module, 'run_approved') as dispatch, \
                    mock.patch.object(module.time, 'sleep', side_effect=KeyboardInterrupt) as sleep:
                if seconds is None:
                    with self.assertRaisesRegex(module.QueueError, 'Minimum poll interval is 20 seconds'):
                        module.main(watch + flags)
                    scan.assert_not_called()
                    dispatch.assert_not_called()
                    sleep.assert_not_called()
                else:
                    with self.assertRaises(KeyboardInterrupt):
                        module.main(watch + flags)
                    scan.assert_called_once()
                    dispatch.assert_called_once()
                    sleep.assert_called_once_with(seconds)

    def test_watch_notifies_new_jobs_by_saved_approval_status(self):
        self.enable_preapproval()
        self.cfg['preapproved_projects']['kencoder']['sandbox'] = {'mode': 'read-only'}
        approved = self.marked_issue()
        approved['title'] = '[g2c]  task\t' + 'x' * 200
        api = FakeGitHub([
            approved,
            make_issue(number=2),
            self.marked_issue(number=3, mode='workspace-write'),
        ])
        watch = ['--repo-root', str(self.root), 'watch']
        with mock.patch.object(module, 'load_config', return_value=self.cfg), \
                mock.patch.object(module, 'read_token', return_value='unused-fixture'), \
                mock.patch.object(module, 'GitHub', return_value=api), \
                mock.patch.object(module, 'worker_event'), \
                mock.patch.object(module, 'run_approved'), \
                mock.patch.object(module.time, 'sleep', side_effect=[None, KeyboardInterrupt]), \
                mock.patch.object(module.shutil, 'which', return_value='/fixture/notify-send'), \
                mock.patch.object(module.subprocess, 'run') as notify:
            with self.assertRaises(KeyboardInterrupt):
                module.main(watch)

        self.assertEqual([self.job(number)['status'] for number in (1, 2, 3)],
                         ['preapproved', 'pending', 'pending'])
        self.assertTrue(self.job(3)['preapproved_requested'])
        self.assertEqual(notify.call_args_list, [
            mock.call(['notify-send', '--app-name=g2c queue', 'Změna queue – PREAPPROVED',
                       'Byla načtena úloha číslo 1 - [g2c] task ' + 'x' * 149
                       + '\nÚloha byla předběžně schválena a nevyžaduje ruční potvrzení.'],
                      timeout=5, check=False),
            mock.call(['notify-send', '--app-name=g2c queue', 'Změna queue',
                       'Byla načtena úloha číslo 2 - [g2c] task 2'], timeout=5, check=False),
            mock.call(['notify-send', '--app-name=g2c queue', 'Změna queue',
                       'Byla načtena úloha číslo 3 - [g2c] task 3'], timeout=5, check=False),
        ])

    def test_watch_ingests_and_notifies_while_any_backend_is_busy(self):
        other = self.root / 'other'
        other.mkdir()
        self.cfg['project_roots']['other'] = str(other)
        self.enable_preapproval()
        self.cfg['preapproved_projects']['kencoder']['sandbox'] = {'mode': 'read-only'}
        for backend, parallel in (('exec', True), ('screen', True),
                                  ('project-screen', True), ('project-screen', False)):
            with self.subTest(backend=backend, parallel=parallel):
                self.cfg.update(execution_backend=backend, project_parallel_canary=parallel,
                                project_parallel_capacity=1)
                api = FakeGitHub([self.marked_issue()])
                entered = threading.Event()
                finish = threading.Event()
                inflight = {}
                with self.store.lock():
                    self.store.save({'version': 1, 'jobs': {}})

                def run(_api, store, _cfg, number, actual):
                    with store.lock():
                        state = store.load()
                        state['jobs'][str(number)]['status'] = 'running'
                        store.save(state)
                    self.assertEqual(actual, backend)
                    entered.set()
                    self.assertTrue(finish.wait(5))

                with mock.patch.object(module, 'run_one', side_effect=run), \
                        mock.patch.object(module, 'worker_event'), \
                        mock.patch.object(module.shutil, 'which', return_value='/fixture/notify-send'), \
                        mock.patch.object(module.subprocess, 'run') as notify, \
                        ThreadPoolExecutor(max_workers=1) as pool:
                    try:
                        module.watch_poll(api, self.store, self.cfg, pool, inflight)
                        self.assertTrue(entered.wait(2))
                        api.values[2] = make_issue(number=2, project='other')
                        api.values[3] = self.marked_issue(number=3)
                        module.watch_poll(api, self.store, self.cfg, pool, inflight)
                        self.assertEqual(self.job(2)['status'], 'pending')
                        self.assertEqual(self.job(3)['status'], 'preapproved')
                        self.assertEqual(len(inflight), 1)
                        self.assertFalse(next(iter(inflight.values()))[1].done())
                        self.assertIn('PREAPPROVED', notify.call_args.args[0][2])
                        self.assertIn('číslo 2', notify.call_args_list[-2].args[0][3])
                    finally:
                        finish.set()

    def test_exec_console_follows_bound_local_output_until_completion(self):
        import gpt2codex_queue_screen as screen

        api = FakeGitHub([make_issue()])
        module.scan(api, self.store, self.cfg)
        with self.store.lock():
            state = self.store.load()
            state['jobs']['1'].update(status='running', backend='exec')
            self.store.save(state)
        paths = [self.store.log_dir / f'issue-1.{label}.log' for label in ('stdout', 'stderr')]
        with contextlib.ExitStack() as stack:
            sources = [stack.enter_context(os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                                                               0o600), 'wb')) for path in paths]
            module.bind_exec_console(self.store, self.job(), sources)
            snapshot = self.job()
            received = []
            output_ready = threading.Event()

            def receive(text, *, newline):
                received.append(text)
                if len(received) == 2:
                    output_ready.set()

            with mock.patch.object(screen, 'show_console', side_effect=receive), \
                    ThreadPoolExecutor(max_workers=1) as pool:
                follow = pool.submit(module.follow_exec_console, self.store, snapshot)
                try:
                    for source, data in zip(sources, (b'local output\n', b'diagnostic\n')):
                        source.write(data)
                        source.flush()
                    self.assertTrue(output_ready.wait(2))
                finally:
                    with self.store.lock():
                        state = self.store.load()
                        state['jobs']['1']['status'] = 'done'
                        self.store.save(state)
                with self.assertRaisesRegex(module.QueueError, 'skončilo'):
                    follow.result(2)
            self.assertCountEqual(received, ['local output\n', 'diagnostic\n'])
            paths[0].rename(self.store.log_dir / 'prior-output.log')
            os.close(os.open(paths[0], os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            with self.assertRaisesRegex(module.QueueError, 'Identita souboru'):
                module.follow_exec_console(self.store, snapshot)

    def test_poll_marks_edited_running_request_stale_without_closing_it(self):
        api = FakeGitHub([make_issue()])
        module.scan(api, self.store, self.cfg)
        with mock.patch.object(module.sys.stdin, 'isatty', return_value=True), \
                mock.patch('builtins.input', return_value='SCHVALUJI 1'):
            module.approve(api, self.store, self.cfg, 1, self.job()['digest'][:12])

        def finish(*_):
            api.values[1] = make_issue(task='Edited during execution')
            module.scan(api, self.store, self.cfg)
            return 0

        with mock.patch.object(module, 'run_exec', side_effect=finish):
            self.assertEqual(module.run_one(api, self.store, self.cfg, 1), 0)
        self.assertEqual(self.job()['status'], 'stale')
        self.assertTrue(module.unresolved_claim(self.job()))
        self.assertEqual(api.closed, [])
        self.assertEqual(api.comments, [])

    def test_publication_does_not_hold_scan_lock_or_overwrite_new_issue(self):
        api = FakeGitHub([make_issue()])
        module.scan(api, self.store, self.cfg)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with module.publication(self.store, 1) as (job, save):
                job['local_publication_fixture'] = True
                api.values[2] = make_issue(number=2)
                self.assertEqual(pool.submit(module.scan, api, self.store, self.cfg).result(3), ['2'])
                save()
        self.assertTrue(self.job(1)['local_publication_fixture'])
        self.assertEqual(self.job(2)['status'], 'pending')

    def test_state_ignores_codex_temporary_xdg_state_home(self):
        stable = self.root / ".local/state/gpt2codex/github-queue"
        self.assertEqual(self.store.state_dir, stable)
        with self.store.lock():
            obj = self.store.load()
            obj["jobs"]["2"] = {"number": 2, "status": "pending"}
            self.store.save(obj)
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "other-sandbox")}):
            second = module.Store(self.root)
            self.assertEqual(second.state_dir, stable)
            with second.lock():
                self.assertEqual(second.load()["jobs"]["2"]["status"], "pending")
        self.assertFalse((self.root / "persist/gpt2codex/github-queue/state.json").exists())

    def test_init_config_preserves_existing_config_parent_permissions(self):
        parent = self.root / ".config" / "gpt2codex"
        parent.mkdir(parents=True, mode=0o755)
        parent.chmod(0o755)
        with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
            path = module.default_config_path()
            self.assertEqual(path, parent / "github-queue" / "config.json")
            module.init_config(path, "Pitriss/gpt2codex-queue")
            cfg = module.load_config(path)
        self.assertEqual(cfg["repository"], "Pitriss/gpt2codex-queue")
        self.assertEqual(parent.stat().st_mode & 0o777, 0o755)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_form_contract_and_deterministic_digest(self):
        issue = make_issue()
        a = module.parse_issue(issue, self.cfg)
        b = module.parse_issue(issue, self.cfg)
        self.assertIsNotNone(a)
        self.assertEqual(a["digest"], b["digest"])
        self.assertEqual(a["project"], "kencoder")
        self.assertEqual(a["mode"], "read-only")
        accented = issue.copy()
        accented["body"] = issue["body"].replace("Rezim", "Re\u017eim").replace("Zadani", "Zad\u00e1n\u00ed")
        self.assertIsNotNone(module.parse_issue(accented, self.cfg))

    def test_untrusted_author_and_bad_mode_ignored(self):
        self.assertIsNone(module.parse_issue(make_issue(login="random"), self.cfg))
        self.assertIsNone(module.parse_issue(make_issue(mode="danger-full-access"), self.cfg))
        self.assertIsNone(module.parse_issue(make_issue(project="../kencoder"), self.cfg))
        self.assertIsNone(module.parse_issue(make_issue(task="No response"), self.cfg))
        self.assertIsNone(module.parse_issue({**make_issue(), "title": "plain request"}, self.cfg))
        self.assertIsNone(module.parse_issue({**make_issue(), "state": "closed"}, self.cfg))

    def test_poll_does_not_approve_and_mutation_blocks_execution(self):
        gh = FakeGitHub([make_issue()])
        self.assertEqual(module.scan(gh, self.store, self.cfg), ["1"])
        self.assertEqual(module.scan(gh, self.store, self.cfg), [])
        with self.store.lock():
            state = self.store.load()
            self.assertEqual(state["jobs"]["1"]["status"], "pending")
        gh.values[1]["body"] = gh.values[1]["body"].replace("List files", "Delete everything")
        with self.assertRaises(module.QueueError):
            module.validated_remote(gh, self.store, self.cfg, 1, ("pending",))
        module.scan(gh, self.store, self.cfg)
        with self.store.lock():
            self.assertEqual(self.store.load()["jobs"]["1"]["status"], "pending")

    def marked_issue(self, number=1, **kwargs):
        issue = make_issue(number=number, **kwargs)
        issue['body'] = issue['body'].replace('### Zadani', '### Schvaleni\n\npreapproved\n\n### Zadani', 1)
        return issue

    def enable_preapproval(self):
        self.cfg['preapproved_projects'] = {'kencoder': {'enabled': True}}

    def job(self, number=1):
        with self.store.lock():
            return dict(self.store.load()['jobs'][str(number)])

    @contextlib.contextmanager
    def mock_project_admission(self):
        import gpt2codex_queue_screen as screen

        proof = {'cli': '/fixture/bridge', 'config': '/fixture/registry', 'cli_stamp': []}
        with mock.patch.object(module, 'require_runnable_backend'), \
                mock.patch.object(project_backend, 'registry_lease', return_value=contextlib.nullcontext()), \
                mock.patch.object(project_backend, 'preclaim', return_value=proof), \
                mock.patch.object(project_backend, 'validate_start'), \
                mock.patch.object(screen, 'require_chatgpt'), \
                mock.patch.object(project_backend, 'launch') as launch:
            yield launch

    def test_project_screen_poll_waits_and_then_claims_manual_and_preapproved(self):
        import gpt2codex_queue_recovery as recovery

        self.cfg['execution_backend'] = 'project-screen'
        self.enable_preapproval()
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                self.store.save({'version': module.VERSION, 'jobs': {}})
                issue = self.marked_issue() if automatic else make_issue()
                gh = FakeGitHub([issue])
                state = {'busy': True, 'started': False, 'prepared': False}
                view = {'full_id': '42.g2c-kencoder'}
                anchor = {'number': 0}

                def ready(*args):
                    if not state['prepared']:
                        raise FileNotFoundError
                    return view, anchor

                def status(*args):
                    if state['started']:
                        return {'state': 'detached', 'session_id': view['full_id']}
                    return {'state': 'not_registered', 'session_id': '-'}

                def check_process(*args):
                    if state['busy']:
                        raise project_backend.ProjectBusy('project_busy: Codex already running in workspace')

                def start(_proof, _project, verb, *flags):
                    self.assertEqual(verb, 'start')
                    self.assertIn('--anchor-only', flags)
                    self.assertNotIn('started_at', self.job())
                    state['started'] = True

                def register(*args, expected_session):
                    self.assertEqual(expected_session, view['full_id'])
                    self.assertNotIn('started_at', self.job())
                    state['prepared'] = True

                with self.mock_project_admission() as launch, \
                        mock.patch.object(recovery, '_status', side_effect=status), \
                        mock.patch.object(recovery, '_cli', side_effect=start) as cli, \
                        mock.patch.object(project_backend, 'anchor_ready', side_effect=ready), \
                        mock.patch.object(project_backend, '_no_external_codex', side_effect=check_process), \
                        mock.patch.object(project_backend, 'prepare_anchor', side_effect=register) as prepare, \
                        mock.patch.object(project_backend, 'wait_turn', return_value={
                            'exit_code': 0, 'thread_id': 'fixture',
                            'turns_started': 1, 'turns_completed': 1}):
                    module.scan(gh, self.store, self.cfg)
                    launch.return_value = (self.root / 'slot', view, anchor, 'q1')
                    if not automatic:
                        module.run_approved(gh, self.store, self.cfg)
                        cli.assert_not_called()
                        module.gui_approve(gh, self.store, self.cfg, 1, self.job()['digest'], 'SCHVALUJI 1')
                    module.run_approved(gh, self.store, self.cfg)
                    self.assertEqual(self.job()['block']['code'], 'project_busy')
                    self.assertNotIn('started_at', self.job())
                    cli.assert_not_called()
                    launch.assert_not_called()
                    state['busy'] = False
                    module.run_approved(gh, self.store, self.cfg)
                    module.run_approved(gh, self.store, self.cfg)
                    self.assertEqual(self.job()['status'], 'done')
                    self.assertNotIn('block', self.job())
                    cli.assert_called_once()
                    prepare.assert_called_once()
                    launch.assert_called_once()
                    item = launch.call_args.args[1]
                    self.assertEqual(item.get('_preapproved', False), automatic)
                    self.assertEqual(item['_project_anchor'], (view, anchor))

    def test_project_screen_rechecks_approval_changes_before_and_after_preparation(self):
        import gpt2codex_queue_recovery as recovery

        self.cfg['execution_backend'] = 'project-screen'
        other_root = self.root / 'other'
        other_root.mkdir()
        changes = {
            'revoked': lambda gh: self.cfg['preapproved_projects']['kencoder'].update(enabled=False),
            'profile': lambda gh: self.cfg['preapproved_projects']['kencoder'].update(sandbox={'network': True}),
            'root': lambda gh: self.cfg['project_roots'].update(kencoder=str(other_root)),
            'digest': lambda gh: gh.values[1].update(body=make_issue(task='Changed task')['body']),
        }
        for after_preparation in (False, True):
            for change, mutate in changes.items():
                with self.subTest(change=change, after_preparation=after_preparation):
                    self.store.save({'version': module.VERSION, 'jobs': {}})
                    self.cfg['project_roots']['kencoder'] = str(self.project)
                    self.enable_preapproval()
                    gh = FakeGitHub([self.marked_issue()])
                    with mock.patch.object(module, 'require_runnable_backend'):
                        module.scan(gh, self.store, self.cfg)
                    self.assertEqual(self.job()['status'], 'preapproved')
                    bootstrap = mock.Mock()

                    def prepare(*args, recheck):
                        if not after_preparation:
                            mutate(gh)
                        recheck()
                        bootstrap()
                        if after_preparation:
                            mutate(gh)
                        return {}, {}, 'anchor_prepared'

                    with self.mock_project_admission() as launch, \
                            mock.patch.object(recovery, 'ensure_anchor', side_effect=prepare), \
                            self.assertRaises(module.QueueError):
                        module.run_one(gh, self.store, self.cfg, 1, 'project-screen')
                    self.assertEqual(bootstrap.call_count, int(after_preparation))
                    launch.assert_not_called()
                    self.assertNotIn('started_at', self.job())

    def test_parallel_project_lock_and_fifo_enclose_anchor_preparation(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        import gpt2codex_queue_recovery as recovery

        self.cfg['project_parallel_canary'] = True
        gh = FakeGitHub([make_issue(), make_issue(number=2)])
        module.scan(gh, self.store, self.cfg)
        entered, release = Event(), Event()

        def prepare(*args, recheck):
            recheck()
            entered.set()
            if not release.wait(timeout=5):
                raise AssertionError('dispatcher did not release fixture')
            return {}, {}, 'anchor_prepared'

        with self.mock_project_admission() as launch, \
                mock.patch.object(recovery, 'ensure_anchor', side_effect=prepare) as ensure, \
                mock.patch.object(project_backend, 'anchor_ready', return_value=({}, {})), \
                mock.patch.object(project_backend, 'wait_turn', return_value={
                    'exit_code': 0, 'thread_id': 'fixture',
                    'turns_started': 1, 'turns_completed': 1}):
            for number in (1, 2):
                module.gui_approve(gh, self.store, self.cfg, number, self.job(number)['digest'],
                                   f'SCHVALUJI {number}')
            with self.assertRaisesRegex(module.QueueError, 'FIFO'):
                module.run_one(gh, self.store, self.cfg, 2, 'project-screen')
            ensure.assert_not_called()
            launch.return_value = (self.root / 'slot', {}, {}, 'q1')
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(module.run_one, gh, self.store, self.cfg, 1, 'project-screen')
                try:
                    self.assertTrue(entered.wait(timeout=5))
                    for number in (1, 2):
                        with self.assertRaisesRegex(module.QueueError, 'project_busy'):
                            module.run_one(gh, self.store, self.cfg, number, 'project-screen')
                    launch.assert_not_called()
                finally:
                    release.set()
                self.assertEqual(future.result(timeout=5), 0)
            ensure.assert_called_once()
            launch.assert_called_once()
            self.assertEqual(self.job(1)['status'], 'done')
            self.assertEqual(self.job(2)['status'], 'approved-project-screen')

    def test_preapproved_requires_local_opt_in_and_explicit_header(self):
        marked = self.marked_issue()
        plain = make_issue(number=2, task='Text only: preapproved')
        self.assertTrue(module.parse_issue(marked, self.cfg)['preapproved_requested'])
        self.assertNotIn('preapproved_requested', module.parse_issue(plain, self.cfg))
        gh = FakeGitHub([marked, plain])
        module.scan(gh, self.store, self.cfg)
        self.assertEqual(self.job()['status'], 'pending')
        self.enable_preapproval()
        module.scan(gh, self.store, self.cfg)
        self.assertEqual(self.job()['status'], 'pending')  # no retroactive approval
        gh.values[3] = self.marked_issue(number=3)
        gh.values[4] = make_issue(number=4)
        gh.values[5] = self.marked_issue(number=5, login='stranger')
        gh.values[6] = self.marked_issue(number=6, mode='danger-full-access')
        module.scan(gh, self.store, self.cfg)
        self.assertEqual(self.job(3)['status'], 'preapproved')
        self.assertIn('preapproval', self.job(3))
        self.assertNotIn(self.job(3)['status'], ('approved', 'approved-screen', 'approved-project-screen'))
        self.assertEqual(module._approved_jobs(self.store)[0][0], 3)
        self.assertEqual(self.job(4)['status'], 'pending')
        self.assertNotIn('5', self.store.load()['jobs'])
        self.assertNotIn('6', self.store.load()['jobs'])

    def test_preapproved_exec_claim_is_digest_bound_and_single_use(self):
        self.enable_preapproval()
        gh = FakeGitHub([self.marked_issue()])
        module.scan(gh, self.store, self.cfg)
        with mock.patch.object(module, 'run_exec', return_value=0) as run:
            self.assertEqual(module.run_one(gh, self.store, self.cfg, 1), 0)
        cmd, _, _, item, _, _ = run.call_args.args
        self.assertIn('approval_policy="never"', cmd)
        self.assertNotIn('--sandbox', cmd)
        self.assertEqual(self.native_profile(cmd)['extends'], ':read-only')
        self.assertFalse(self.native_profile(cmd)['network']['enabled'])
        self.assertTrue(item['_preapproved'])
        self.assertIn('exact digest-bound task', module.prompt_for(item))
        self.assertEqual(self.job()['status'], 'done')
        self.assertEqual(module.scan(gh, self.store, self.cfg), [])
        with self.assertRaises(module.QueueError):
            module.run_one(gh, self.store, self.cfg, 1)

    def test_preapproved_backend_binding(self):
        self.enable_preapproval()
        for number, backend in ((1, 'screen'), (2, 'project-screen')):
            self.cfg['execution_backend'] = backend
            gh = FakeGitHub([self.marked_issue(number=number)])
            # Admission only: actual screen/canary preflight is tested separately.
            with mock.patch.object(module, 'require_runnable_backend'):
                module.scan(gh, self.store, self.cfg)
            self.assertEqual(self.job(number)['status'], 'preapproved')
            self.assertEqual(module.approved_backend(self.job(number)), backend)
            changed_default = {**self.cfg, 'execution_backend': 'exec'}
            self.assertTrue(module.preapproval_matches(changed_default, self.job(number)))
            self.assertEqual(self.job(number)['backend'], backend)
            with self.assertRaises(module.QueueError):
                module.run_one(gh, self.store, self.cfg, number, backend='exec')

    def test_preapproved_screen_dispatch_keeps_approved_scope(self):
        import gpt2codex_queue_screen as screen
        self.enable_preapproval()
        self.cfg['execution_backend'] = 'screen'
        gh = FakeGitHub([self.marked_issue(mode='workspace-write')])
        module.scan(gh, self.store, self.cfg)
        result = {'exit_code': 0, 'thread_id': 'synthetic-thread',
                  'turns_started': 1, 'turns_completed': 1}
        with mock.patch.object(screen, 'launch', return_value=self.root/'synthetic-slot') as launch, \
                mock.patch.object(screen, 'wait_turn', return_value=result):
            self.assertEqual(module.run_one(gh, self.store, self.cfg, 1, backend='screen'), 0)
        _, item, _, _, prompt, _ = launch.call_args.args
        self.assertTrue(item['_preapproved'])
        self.assertEqual(item['mode'], 'workspace-write')
        self.assertIn('exact digest-bound task', prompt)
        self.assertEqual(self.job()['status'], 'done')

    def test_preapproved_project_recovery_obeys_backend_and_fifo(self):
        import gpt2codex_queue_recovery as recovery
        self.enable_preapproval()
        self.cfg['execution_backend'] = 'project-screen'
        gh = FakeGitHub([self.marked_issue(number=2)])
        with mock.patch.object(module, 'require_runnable_backend'):
            module.scan(gh, self.store, self.cfg)
        item = module.parse_issue(gh.issue(2), self.cfg)
        recovery._check_approval(self.store, item)
        gh.values[1] = self.marked_issue(number=1)
        with mock.patch.object(module, 'require_runnable_backend'):
            module.scan(gh, self.store, self.cfg)
        with self.assertRaisesRegex(recovery.RecoveryRefused, 'Earlier approved'):
            recovery._check_approval(self.store, item)
        module.reject(self.store, 1)
        with self.store.lock():
            state = self.store.load()
            state['jobs']['2']['backend'] = 'screen'
            self.store.save(state)
        with self.assertRaises(recovery.RecoveryRefused):
            recovery._check_approval(self.store, item)

    def test_preapproved_remote_edit_during_preclaim(self):
        self.enable_preapproval()
        gh = FakeGitHub([self.marked_issue()])
        module.scan(gh, self.store, self.cfg)
        original = dict(gh.issue(1))
        edited = {**original, 'body': original['body'] + 'Changed during preflight'}
        with mock.patch.object(gh, 'issue', side_effect=[original, edited]), \
                mock.patch.object(module, 'run_exec') as run:
            with self.assertRaises(module.QueueError):
                module.run_one(gh, self.store, self.cfg, 1)
        run.assert_not_called()
        self.assertEqual(self.job()['status'], 'preapproved')
        gh.values[1] = edited
        module.scan(gh, self.store, self.cfg)
        self.assertEqual(self.job()['status'], 'stale')

    def test_preapproved_edited_issue_never_reapproved(self):
        self.enable_preapproval()
        gh = FakeGitHub([self.marked_issue()])
        module.scan(gh, self.store, self.cfg)
        gh.values[1]['body'] += 'Changed after approval'
        with mock.patch.object(module, 'run_exec') as run:
            with self.assertRaises(module.QueueError):
                module.run_one(gh, self.store, self.cfg, 1)
        run.assert_not_called()
        module.scan(gh, self.store, self.cfg)
        self.assertEqual(self.job()['status'], 'stale')

    def test_preapproved_policy_revocation_before_claim(self):
        self.enable_preapproval()
        gh = FakeGitHub([self.marked_issue(), make_issue(number=2)])
        module.scan(gh, self.store, self.cfg)
        with self.store.lock():
            state = self.store.load()
            state['jobs']['2']['status'] = 'approved'
            self.store.save(state)
        self.cfg['preapproved_projects']['kencoder']['enabled'] = False
        with mock.patch.object(module, 'run_exec') as run:
            with self.assertRaisesRegex(module.QueueError, 'Preapproval revoked'):
                module.run_one(gh, self.store, self.cfg, 1)
        run.assert_not_called()
        self.assertEqual(self.job()['status'], 'pending')
        self.assertNotIn('preapproval', self.job())
        self.assertEqual(self.job(2)['status'], 'approved')
        self.enable_preapproval()
        module.scan(gh, self.store, self.cfg)
        self.assertEqual(self.job()['status'], 'pending')

    def test_preapproved_revoked_during_preclaim(self):
        self.enable_preapproval()
        gh = FakeGitHub([self.marked_issue()])
        module.scan(gh, self.store, self.cfg)
        original = gh.issue
        def revoke(number):
            self.cfg['preapproved_projects']['kencoder']['enabled'] = False
            return original(number)
        with mock.patch.object(gh, 'issue', side_effect=revoke), \
                mock.patch.object(module, 'run_exec') as run:
            with self.assertRaisesRegex(module.QueueError, 'Preapproval revoked'):
                module.run_one(gh, self.store, self.cfg, 1)
        run.assert_not_called()
        self.assertEqual(self.job()['status'], 'pending')

    def test_preapproved_live_policy_reload_and_invalid_config(self):
        self.enable_preapproval()
        self.cfg.update(version=1, worker_hostname=module.socket.gethostname(),
                        token_file=str(self.root/'inert-token'))
        filename = self.root/'config.json'
        filename.write_text(json.dumps(self.cfg))
        filename.chmod(0o600)
        runtime = module.load_config(filename)
        runtime['_preapproval_config_path'] = str(filename)
        gh = FakeGitHub([self.marked_issue()])
        module.scan(gh, self.store, runtime)
        self.assertEqual(self.job()['status'], 'preapproved')
        self.cfg['preapproved_projects']['kencoder']['enabled'] = False
        filename.write_text(json.dumps(self.cfg))
        module.scan(gh, self.store, runtime)
        self.assertEqual(self.job()['status'], 'pending')
        self.enable_preapproval()
        filename.write_text(json.dumps(self.cfg))
        gh.values[2] = self.marked_issue(number=2)
        module.scan(gh, self.store, runtime)
        self.assertEqual(self.job(2)['status'], 'preapproved')
        filename.write_text('{invalid')
        with mock.patch.object(module, 'run_exec') as run:
            with self.assertRaises(module.QueueError):
                module.run_one(gh, self.store, runtime, 2)
        run.assert_not_called()
        self.assertEqual(self.job(2)['status'], 'pending')

    def test_preapproved_config_rejects_unknown_projects_and_bad_values(self):
        for policy in ({'other': {'enabled': True}}, {'kencoder': {'enabled': 'yes'}},
                       {'kencoder': {'enabled': True, 'sandbox': 'danger-full-access'}},
                       ['kencoder'], {'kencoder': True}):
            with self.subTest(policy=policy):
                self.cfg['preapproved_projects'] = policy
                with self.assertRaises(module.QueueError):
                    module.validate_preapproved_projects(self.cfg)

    def native_profile(self, argv):
        overrides = [argv[i+1] for i, value in enumerate(argv) if value == '-c']
        config = tomllib.loads('\n'.join(overrides))
        self.assertEqual(config['approval_policy'], 'never')
        return config['permissions'][config['default_permissions']]

    def test_preapproved_sandbox_profile_network_and_exact_paths(self):
        self.enable_preapproval()
        extra = self.root/'build cache s mezerníkem'
        extra.mkdir()
        readonly = self.project/'docs'
        readonly.mkdir()
        self.cfg['preapproved_projects']['kencoder']['sandbox'] = {
            'mode': 'workspace-write', 'network': True,
            'write_dirs': [str(extra)], 'read_dirs': [str(readonly)],
            'deny_paths': [str(self.project/'secret')]}
        gh = FakeGitHub([self.marked_issue(mode='workspace-write')])
        module.scan(gh, self.store, self.cfg)
        with mock.patch.object(module, 'run_exec', return_value=0) as run:
            self.assertEqual(module.run_one(gh, self.store, self.cfg, 1), 0)
        argv, _, _, item, _, _ = run.call_args.args
        self.assertNotIn('--sandbox', argv)
        self.assertIn('--strict-config', argv)
        profile = self.native_profile(argv)
        self.assertEqual(profile['extends'], ':workspace')
        self.assertTrue(profile['network']['enabled'])
        self.assertEqual(profile['filesystem'][str(extra.resolve())], 'write')
        self.assertEqual(profile['filesystem'][str(readonly.resolve())], 'read')
        self.assertEqual(profile['filesystem'][str(self.project/'secret')], 'deny')
        self.assertEqual(profile['filesystem'][str(module.default_config_path())], 'deny')
        self.assertEqual(profile['filesystem'][str(self.store.state_dir)], 'deny')
        self.assertEqual({path for path, access in profile['filesystem'].items() if access == 'write'},
                         {str(extra), *[entry[0] for entry in self.workspace_binding['directories'].values()]})
        self.assertNotIn('--add-dir', argv)
        self.assertEqual(item['_sandbox_profile'], self.job()['preapproval']['sandbox'])

    def test_read_only_request_never_inherits_write_grants(self):
        self.enable_preapproval()
        self.cfg['preapproved_projects']['kencoder']['sandbox'] = {'write_dirs': [str(self.project)]}
        gh = FakeGitHub([self.marked_issue(mode='read-only')])
        module.scan(gh, self.store, self.cfg)
        with mock.patch.object(module, 'run_exec', return_value=0) as run:
            module.run_one(gh, self.store, self.cfg, 1)
        profile = self.native_profile(run.call_args.args[0])
        self.assertEqual(profile['extends'], ':read-only')
        self.assertNotIn('write', profile['filesystem'].values())
        self.storage_probe.assert_not_called()

    def test_manual_exec_grants_exact_storage_bound_by_approval(self):
        gh = FakeGitHub([make_issue(mode='workspace-write')])
        module.scan(gh, self.store, self.cfg)
        with mock.patch.object(module.sys.stdin, 'isatty', return_value=True), \
                mock.patch('builtins.input', return_value='SCHVALUJI 1'):
            module.approve(gh, self.store, self.cfg, 1, self.job()['digest'])
        self.assertEqual(self.job()['workspace_binding'], self.workspace_binding)
        with mock.patch.object(module, 'run_exec', return_value=0) as run:
            self.assertEqual(module.run_one(gh, self.store, self.cfg, 1), 0)
        argv = run.call_args.args[0]
        self.assertEqual([argv[i+1] for i, flag in enumerate(argv) if flag == '--add-dir'],
                         [self.workspace_binding['directories'][kind][0] for kind in ('tmp', 'log')])

    def test_changed_managed_storage_revokes_preapproval(self):
        self.enable_preapproval()
        gh = FakeGitHub([self.marked_issue(mode='workspace-write')])
        module.scan(gh, self.store, self.cfg)
        self.assertEqual(self.job()['status'], 'preapproved')
        self.storage_probe.return_value = {**self.workspace_binding, 'directories': {}}
        with mock.patch.object(module, 'run_exec') as run, \
                self.assertRaisesRegex(module.QueueError, 'Preapproval revoked'):
            module.run_one(gh, self.store, self.cfg, 1)
        run.assert_not_called()
        self.assertEqual(self.job()['status'], 'pending')

    def test_read_only_project_cannot_preapprove_workspace_write(self):
        self.enable_preapproval()
        self.cfg['preapproved_projects']['kencoder']['sandbox'] = {'mode': 'read-only'}
        gh = FakeGitHub([self.marked_issue(mode='workspace-write'), self.marked_issue(number=2)])
        module.scan(gh, self.store, self.cfg)
        self.assertEqual(self.job()['status'], 'pending')
        self.assertEqual(self.job(2)['status'], 'preapproved')

    def test_sandbox_change_revokes_unclaimed_preapproval(self):
        self.enable_preapproval()
        gh = FakeGitHub([self.marked_issue()])
        module.scan(gh, self.store, self.cfg)
        self.cfg['preapproved_projects']['kencoder']['sandbox'] = {'network': True}
        with mock.patch.object(module, 'run_exec') as run:
            with self.assertRaisesRegex(module.QueueError, 'Preapproval revoked'):
                module.run_one(gh, self.store, self.cfg, 1)
        run.assert_not_called()
        self.assertEqual(self.job()['status'], 'pending')

    def test_sandbox_invalid_fields_and_paths(self):
        self.enable_preapproval()
        for raw in ({'mode': 'danger-full-access'}, {'network': 1}, {'write_dirs': 'bad'},
                    {'write_dirs': ['relative']}, {'read_dirs': ['/tmp/*']},
                    {'mode': 'read-only', 'write_dirs': [str(self.project)]},
                    {'extra': True}, {'deny_paths': ['/tmp/line\nbreak']}):
            with self.subTest(raw=raw):
                self.cfg['preapproved_projects']['kencoder']['sandbox'] = raw
                with self.assertRaises(module.QueueError):
                    module.validate_preapproved_projects(self.cfg)
        for n, raw in enumerate(({'write_dirs': [str(self.root/'missing')]},
                                {'write_dirs': [str(self.store.state_dir)]},
                                {'read_dirs': [str(self.project)], 'write_dirs': [str(self.project)]},
                                {'write_dirs': [str(self.project)], 'deny_paths': [str(self.project)]}), 1):
            self.cfg['preapproved_projects']['kencoder']['sandbox'] = raw
            module.validate_preapproved_projects(self.cfg)
            module.scan(FakeGitHub([self.marked_issue(number=n)]), self.store, self.cfg)
            self.assertEqual(self.job(n)['status'], 'pending')

    def test_sandbox_symlink_retarget_revokes(self):
        self.enable_preapproval()
        first, second = self.root/'first', self.root/'second'
        first.mkdir(); second.mkdir()
        link = self.root/'cache'
        link.symlink_to(first)
        self.cfg['preapproved_projects']['kencoder']['sandbox'] = {'write_dirs': [str(link)]}
        gh = FakeGitHub([self.marked_issue(mode='workspace-write')])
        module.scan(gh, self.store, self.cfg)
        link.unlink(); link.symlink_to(second)
        with mock.patch.object(module, 'run_exec') as run:
            with self.assertRaisesRegex(module.QueueError, 'Preapproval revoked'):
                module.run_one(gh, self.store, self.cfg, 1)
        run.assert_not_called()
        self.assertEqual(self.job()['status'], 'pending')

    def test_sandbox_symlink_loop_never_approves(self):
        self.enable_preapproval()
        link = self.root/'loop'
        link.symlink_to(link)
        self.cfg['preapproved_projects']['kencoder']['sandbox'] = {'write_dirs': [str(link)]}
        module.scan(FakeGitHub([self.marked_issue()]), self.store, self.cfg)
        self.assertEqual(self.job()['status'], 'pending')

    def test_sandbox_screen_slot_exec_and_resume_share_profile(self):
        import gpt2codex_queue_screen as screen
        self.enable_preapproval()
        self.cfg['execution_backend'] = 'screen'
        self.cfg['preapproved_projects']['kencoder']['sandbox'] = {'network': True}
        gh = FakeGitHub([self.marked_issue(mode='workspace-write')])
        module.scan(gh, self.store, self.cfg)
        result = {'exit_code': 0, 'thread_id': 'synthetic-thread',
                  'turns_started': 1, 'turns_completed': 1}
        # Actual metadata writer and option generator; no screen process.
        with mock.patch.object(screen, 'launch', side_effect=lambda store, item, codex, cwd, prompt, env:
                               screen.prepare_slot(store, item, codex, cwd, prompt)) as launch, \
                mock.patch.object(screen, 'wait_turn', return_value=result):
            self.assertEqual(module.run_one(gh, self.store, self.cfg, 1, backend='screen'), 0)
        slot = self.store.log_dir/'screens'/self.job()['screen_slot']
        spec = screen.read(slot/'spec.json')
        self.assertEqual(spec['approval_origin'], 'preapproved')
        self.assertEqual(spec['sandbox_profile'], self.job()['preapproval']['sandbox'])
        exec_argv = screen.exec_arguments(spec)
        resume_argv = screen.resume_arguments(spec, 'synthetic-thread')
        self.assertEqual(self.native_profile(exec_argv), self.native_profile(resume_argv))
        self.assertTrue(self.native_profile(exec_argv)['network']['enabled'])
        for argv in (exec_argv, resume_argv):
            self.assertNotIn('--sandbox', argv)
        del spec['sandbox_profile']
        with self.assertRaisesRegex(RuntimeError, 'Missing preapproved sandbox'):
            screen.exec_arguments(spec)

    def test_manual_options_unchanged(self):
        from gpt2codex_queue_codex import codex_options
        project_dir = str(self.project.resolve(strict=True))
        options = codex_options('workspace-write', project_dir, project_dir)
        self.assertIn('--sandbox', options)
        self.assertNotIn('--strict-config', options)
        self.assertNotIn('default_permissions', ' '.join(options))

    def test_approved_edit_becomes_stale(self):
        gh = FakeGitHub([make_issue()])
        module.scan(gh, self.store, self.cfg)
        with self.store.lock():
            state = self.store.load()
            state["jobs"]["1"]["status"] = "approved"
            self.store.save(state)
        gh.values[1]["body"] = gh.values[1]["body"].replace("List files", "Other task")
        module.scan(gh, self.store, self.cfg)
        with self.store.lock():
            self.assertEqual(self.store.load()["jobs"]["1"]["status"], "stale")
        with self.assertRaises(module.QueueError):
            module.run_one(gh, self.store, self.cfg, 1)

    def test_run_requires_approval_and_reports_metadata_only(self):
        gh = FakeGitHub([make_issue(mode="read-only")])
        module.scan(gh, self.store, self.cfg)
        with self.assertRaises(module.QueueError):
            module.run_one(gh, self.store, self.cfg, 1)
        with self.store.lock():
            state = self.store.load()
            state["jobs"]["1"]["status"] = "approved"
            self.store.save(state)
        self.assertEqual(module.run_one(gh, self.store, self.cfg, 1), 0)
        with self.store.lock():
            state = self.store.load()
            self.assertEqual(state["jobs"]["1"]["status"], "done")
            self.assertEqual(state["jobs"]["1"]["exit_code"], 0)
        self.assertEqual(gh.closed, [1])
        self.assertEqual(len(gh.comments), 1)
        self.assertNotIn("List files", gh.comments[0][1])
        self.assertNotIn("MOCK RESULT", gh.comments[0][1])
        self.assertEqual((self.store.log_dir / "issue-1.stdout.log").read_text(), "MOCK RESULT\n")
        self.assertEqual((self.store.log_dir / "issue-1.stdout.log").stat().st_mode & 0o077, 0)
        with self.assertRaises(module.QueueError):
            module.run_one(gh, self.store, self.cfg, 1)

    def test_reject_does_not_run(self):
        gh = FakeGitHub([make_issue()])
        module.scan(gh, self.store, self.cfg)
        module.reject(self.store, 1)
        module.run_approved(gh, self.store, self.cfg)
        self.assertFalse(gh.comments)
        self.assertFalse(gh.closed)

    def test_noninteractive_approval_never_consumes_input_or_launches(self):
        gh = FakeGitHub([make_issue()])
        module.scan(gh, self.store, self.cfg)
        digest = module.parse_issue(gh.issue(1), self.cfg)["digest"]
        with mock.patch.object(module.sys.stdin, "isatty", return_value=False), \
                mock.patch("builtins.input") as answer, \
                mock.patch.object(module.subprocess, "Popen") as launch:
            with self.assertRaises(module.QueueError):
                module.approve(gh, self.store, self.cfg, 1, digest)
            module.run_approved(gh, self.store, self.cfg)
        answer.assert_not_called()
        launch.assert_not_called()
        with self.store.lock():
            self.assertEqual(self.store.load()["jobs"]["1"]["status"], "pending")
        self.assertFalse(gh.comments)

    def test_edit_during_interactive_approval_is_rejected(self):
        gh = FakeGitHub([make_issue()])
        module.scan(gh, self.store, self.cfg)
        digest = module.parse_issue(gh.issue(1), self.cfg)["digest"]

        def edit_then_confirm(_prompt):
            gh.values[1]["body"] += "Changed after display\n"
            return "SCHVALUJI 1"

        with mock.patch.object(module.sys.stdin, "isatty", return_value=True), \
                mock.patch("builtins.input", side_effect=edit_then_confirm):
            with self.assertRaises(module.QueueError):
                module.approve(gh, self.store, self.cfg, 1, digest)
        with self.store.lock():
            self.assertEqual(self.store.load()["jobs"]["1"]["status"], "pending")

    def test_approved_sha_change_blocks_before_claim_without_rescan(self):
        gh = FakeGitHub([make_issue()])
        module.scan(gh, self.store, self.cfg)
        with self.store.lock():
            state = self.store.load()
            state["jobs"]["1"]["status"] = "approved"
            self.store.save(state)
        gh.values[1]["body"] += "Edited before execution\n"
        with mock.patch.object(module.subprocess, "Popen") as launch:
            with self.assertRaises(module.QueueError):
                module.run_one(gh, self.store, self.cfg, 1)
        launch.assert_not_called()
        self.assertFalse(gh.comments)
        self.assertEqual(list(self.store.log_dir.iterdir()), [])

    def test_duplicate_issue_cannot_replace_original_issue_id(self):
        gh = FakeGitHub([make_issue()])
        module.scan(gh, self.store, self.cfg)
        before = self.store.file.read_bytes()
        gh.values[1]["id"] += 1
        with self.assertRaises(module.QueueError):
            module.scan(gh, self.store, self.cfg)
        self.assertEqual(self.store.file.read_bytes(), before)

    def test_worker_crash_after_claim_is_not_replayed_after_restart(self):
        gh = FakeGitHub([make_issue()])
        module.scan(gh, self.store, self.cfg)
        with self.store.lock():
            state = self.store.load()
            state["jobs"]["1"]["status"] = "approved"
            self.store.save(state)

        def crash_after_durable_claim(*_args, **_kwargs):
            with self.store.lock():
                self.assertEqual(self.store.load()["jobs"]["1"]["status"], "running")
            raise KeyboardInterrupt("synthetic worker crash; no process started")

        with mock.patch.object(module.subprocess, "Popen", side_effect=crash_after_durable_claim) as launch:
            with self.assertRaises(KeyboardInterrupt):
                module.run_one(gh, self.store, self.cfg, 1)
            launch.assert_called_once()
        restarted = module.Store(self.root)
        with mock.patch.object(module.subprocess, "Popen") as launch:
            self.assertEqual(module.scan(gh, restarted, self.cfg), [])
            module.run_approved(gh, restarted, self.cfg)
            with self.assertRaises(module.QueueError):
                module.run_one(gh, restarted, self.cfg, 1)
        launch.assert_not_called()
        with restarted.lock():
            self.assertEqual(restarted.load()["jobs"]["1"]["status"], "running")
        self.assertFalse(gh.comments)
        self.assertFalse(gh.closed)


    def test_summary_must_live_in_private_tmp_area(self):
        gh = FakeGitHub([make_issue()])
        module.scan(gh, self.store, self.cfg)
        with self.store.lock():
            state = self.store.load()
            state["jobs"]["1"]["status"] = "done"
            self.store.save(state)
        outside = self.root / "private.md"
        outside.write_text("approved text")
        outside.chmod(0o600)
        with mock.patch.object(module.sys.stdin, "isatty", return_value=True):
            with self.assertRaises(module.QueueError):
                module.publish_summary(gh, self.store, self.cfg, 1, outside)
        self.assertFalse(gh.comments)

    def test_missing_token_permissions(self):
        path = self.root / "token"
        path.write_text("github_pat_FAKE123")
        path.chmod(0o644)
        with self.assertRaises(module.QueueError):
            module.secure_private_file(path)


class ManagedStorageOptionsTests(unittest.TestCase):
    def setUp(self):
        self.root = str(_G2C_REPO)
        self.binding = {
            'root': self.root,
            'directories': {'tmp': ['/fixture/alpha/tmp', 1, 2],
                            'log': ['/fixture/alpha/log', 1, 3]},
        }
        self.targets = ['/fixture/alpha/tmp', '/fixture/alpha/log']

    def test_manual_and_native_options_only_grant_two_managed_paths(self):
        legacy = module.legacy_write_options('workspace-write', self.binding)
        self.assertEqual(legacy, ['--add-dir', self.targets[0], '--add-dir', self.targets[1]])
        self.assertEqual(module.legacy_write_options('read-only', self.binding), [])
        denied = self.targets[0] + '/protected'
        policy = module.sandbox_snapshot({'deny_paths': [denied]})
        for mode in ('read-only', 'workspace-write'):
            opts = module.codex_options(mode, self.root, self.root, policy=policy,
                                        digest='a'*64, binding=self.binding)
            self.assertNotIn('--add-dir', opts)
            self.assertNotIn('--sandbox', opts)
            config = tomllib.loads('\n'.join(opts[i+1] for i, flag in enumerate(opts) if flag == '-c'))
            filesystem = config['permissions'][config['default_permissions']]['filesystem']
            expected = {denied: 'deny'}
            if mode == 'workspace-write':
                expected.update(dict.fromkeys(self.targets, 'write'))
            self.assertEqual(filesystem, expected)

    def test_native_profile_blocks_denied_storage_and_respects_max_mode(self):
        for raw, message in (({'deny_paths': ['/fixture/alpha']}, 'storage is denied'),
                             ({'deny_paths': [self.targets[1]]}, 'storage is denied'),
                             ({'mode': 'read-only'}, 'exceeds approved mode')):
            with self.subTest(raw=raw), self.assertRaisesRegex(RuntimeError, message):
                module.codex_options('workspace-write', self.root, self.root,
                                     policy=module.sandbox_snapshot(raw), digest='a'*64,
                                     binding=self.binding)

    def test_non_git_screen_exec_and_resume_revalidate_the_same_binding(self):
        import gpt2codex_queue_screen as screen

        for backend in ('screen', 'project-screen'):
            spec = {'mode': 'workspace-write', 'project': 'alpha', 'backend': backend,
                    'cwd': self.root, 'codex': 'codex', 'approved_project_root': self.root,
                    'workspace_binding': self.binding}
            with mock.patch.object(project_backend, 'workspace_binding', return_value=self.binding) as current, \
                    mock.patch.object(project_backend, 'validate_start', return_value='non-git'), \
                    mock.patch('gpt2codex_queue_codex.non_git_root', return_value=True):
                exec_argv = screen.exec_arguments(spec)
                self.assertIn('--skip-git-repo-check', exec_argv)
                resume_argv = screen.resume_arguments(spec, 'fixture-thread')
                self.assertNotIn('--skip-git-repo-check', resume_argv)
                for argv in (exec_argv, resume_argv):
                    self.assertEqual([argv[i+1] for i, flag in enumerate(argv) if flag == '--add-dir'],
                                     self.targets)
                current.return_value = {**self.binding, 'directories': {}}
                with self.assertRaisesRegex(RuntimeError, 'changed since approval'):
                    screen.resume_arguments(spec, 'fixture-thread')


class PatchAttachmentTests(unittest.TestCase):
    setUp = QueueTests.setUp
    job = QueueTests.job
    enable_preapproval = QueueTests.enable_preapproval

    def fixture(self, manifest='comment:41', *, mode='workspace-write', preapprove=False):
        issue = make_issue(mode=mode)
        issue['repository_url'] = f"{module.API}/repos/{self.cfg['repository']}"
        approval = '### Schvaleni\n\npreapproved\n\n' if preapprove else ''
        issue['body'] = issue['body'].replace('### Zadani', f'{approval}### Prilohy\n\n{manifest}\n\n### Zadani')
        gh = FakeGitHub([issue])
        gh.repo = self.cfg['repository']
        self.data = b'patch fixture with CRLF\r\n'
        self.comment = {
            'id': 41, 'issue_url': issue['repository_url'] + '/issues/1',
            'created_at': '2026-01-01T00:00:00Z', 'updated_at': '2026-01-01T00:00:00Z',
            'user': {'id': 12, 'login': 'Pitriss'},
            'body': 'g2c-patch-v1 comment.patch\n' + base64.b64encode(self.data).decode(),
        }
        editor = {'id': 13, 'login': 'Pitriss'}
        body = 'artifact fixture\n'
        self.artifact = {'artifact': {'id': 702, 'number': 2, 'type': 'generic',
                         'name': 'artifact.patch', 'body': body, 'creator': self.comment['user'],
                         'updated_by_actor': editor, 'updated_at': '2026-01-01T00:00:05Z'},
                         'versions': [{'version': 2, 'name': 'artifact.patch', 'body': body, 'actor': editor}]}
        gh.patch_source = mock.Mock(side_effect=lambda _, kind, ref:
                                    self.comment if kind == 'comment' else self.artifact)
        self.target = self.root / 'storage/kencoder/patches'
        self.target.mkdir(parents=True, exist_ok=True)
        link = self.project / '.patches'
        if not link.is_symlink():
            link.symlink_to(self.target)
        self.binding = {'root': str(self.project), 'target': str(self.target)}
        bridge = mock.patch.object(module.patches, 'storage_binding', return_value=self.binding)
        self.storage = bridge.start()
        self.addCleanup(bridge.stop)
        return gh

    def approve_patch(self, gh, backend='exec'):
        module.scan(gh, self.store, self.cfg)
        with mock.patch.object(module, 'require_runnable_backend'), \
                mock.patch.object(module.sys.stdin, 'isatty', return_value=True), \
                mock.patch('builtins.input', return_value='SCHVALUJI 1'):
            module.approve(gh, self.store, self.cfg, 1, self.job()['digest'], backend)

    def test_both_sources_pending_then_install_and_prompt(self):
        gh = self.fixture('comment:41\nartifact:2', preapprove=True)
        self.cfg['patch_attachments_projects'] = {'kencoder': True}
        self.enable_preapproval()
        self.approve_patch(gh)  # Unpinned attachments require manual approval.
        with mock.patch.object(module, 'run_exec', return_value=0) as run:
            self.assertEqual(module.run_one(gh, self.store, self.cfg, 1), 0)
        item = run.call_args.args[3]
        self.assertEqual((self.target / 'issue-1/comment.patch').read_bytes(), self.data)
        self.assertEqual((self.target / 'issue-1/artifact.patch').read_bytes(), b'artifact fixture\n')
        prompt = module.prompt_for(item)
        self.assertIn('.patches/issue-1/comment.patch', prompt)
        self.assertIn(hashlib.sha256(self.data).hexdigest(), prompt)
        self.assertNotIn('patch fixture', prompt)
        self.assertNotIn('_patch_payloads', self.job())

    def test_default_deny_is_per_project_and_preapproval_independent(self):
        gh = self.fixture(preapprove=True)
        self.cfg['project_roots']['different'] = str(self.root)
        self.enable_preapproval()
        for policy in ({}, {'different': True}, {'kencoder': False}):
            self.cfg['patch_attachments_projects'] = policy
            module.scan(gh, self.store, self.cfg)
            self.assertEqual(self.job()['status'], 'pending')
            self.assertIn('disabled', self.job()['patch_block'])
        gh.patch_source.assert_not_called()
        self.storage.assert_not_called()
        self.assertFalse((self.target / 'issue-1').exists())
        self.cfg['patch_attachments_projects'] = {'kencoder': True}
        gh.values[1]['body'] = gh.values[1]['body'].replace('workspace-write', 'read-only')
        module.scan(gh, self.store, self.cfg)
        self.assertIn('workspace-write', self.job()['patch_block'])
        gh.patch_source.assert_not_called()

    def test_pinned_preapproval_and_digest_includes_remote_version(self):
        gh = self.fixture('artifact:2 ' + hashlib.sha256(b'artifact fixture\n').hexdigest(), preapprove=True)
        self.cfg['patch_attachments_projects'] = {'kencoder': True}
        self.enable_preapproval()
        module.scan(gh, self.store, self.cfg)
        self.assertEqual(self.job()['status'], 'preapproved')
        self.artifact['versions'][0]['version'] += 1
        with mock.patch.object(module.patches, 'install') as install, \
                self.assertRaisesRegex(module.QueueError, 'edited'):
            module.run_one(gh, self.store, self.cfg, 1)
        install.assert_not_called()

    def test_invalid_source_reference_scope_and_manifest_hash(self):
        gh = self.fixture('comment:41 ' + 'a' * 64)
        self.cfg['patch_attachments_projects'] = {'kencoder': True}
        issue = gh.issue(1)
        with self.assertRaisesRegex(module.QueueError, 'SHA256'):
            module.remote_item(gh, issue, self.cfg)
        issue['body'] = issue['body'].replace(' ' + 'a' * 64, '')
        comment = self.comment.copy()
        cases = (
            ({'issue_url': issue['repository_url'] + '/issues/2'}, 'different'),
            ({'issue_url': module.API + '/repos/wrong/repo/issues/1'}, 'different'),
            ({'user': {'id': 12, 'login': 'stranger'}}, 'allowlist'),
            ({'updated_at': 'edited'}, 'Edited'),
            ({'body': 'g2c-patch-v1 ../x.patch\nYQ=='}, 'format'),
            ({'body': 'g2c-patch-v1 x.patch\n' +
                      base64.b64encode(b'a' * (module.patches.MAX_PATCH + 1)).decode()}, 'size'),
        )
        for change, reason in cases:
            with self.subTest(reason=reason):
                self.comment = {**comment, **change}
                with self.assertRaisesRegex(module.QueueError, reason):
                    module.remote_item(gh, issue, self.cfg)
        self.comment = comment
        gh.patch_source.reset_mock()
        with self.assertRaisesRegex(module.QueueError, 'outside'):
            module.remote_item(gh, {**issue, 'repository_url': 'different'}, self.cfg)
        for value in ('https://example.invalid/file.patch', 'comment:41\ncomment:41', 'artifact:0'):
            modified = {**issue, 'body': issue['body'].replace('comment:41', value)}
            self.assertIsNotNone(module.remote_item(gh, modified, self.cfg, keep_blocked=True)['patch_block'])
        gh.patch_source.assert_not_called()
        self.storage.side_effect = module.patches.PatchError('run workspace ensure')
        with self.assertRaisesRegex(module.QueueError, 'workspace ensure'):
            module.remote_item(gh, issue, self.cfg)
        gh.patch_source.assert_not_called()

    def test_malformed_manifest_never_preapproves(self):
        gh = self.fixture('artifact:0', preapprove=True)
        self.cfg['patch_attachments_projects'] = {'kencoder': True}
        self.enable_preapproval()
        module.scan(gh, self.store, self.cfg)
        self.assertEqual(self.job()['status'], 'pending')
        self.assertIn('Invalid patch references', self.job()['patch_block'])
        gh.patch_source.assert_not_called()

    def test_duplicate_filenames_and_repo_visibility(self):
        gh = self.fixture('comment:41\nartifact:2')
        self.cfg['patch_attachments_projects'] = {'kencoder': True}
        self.artifact['versions'][0]['name'] = self.artifact['artifact']['name'] = 'COMMENT.patch'
        with self.assertRaisesRegex(module.QueueError, 'Duplicate patch filename'):
            module.remote_item(gh, gh.issue(1), self.cfg)
        gh.patch_source.reset_mock()
        gh.private = False
        with self.assertRaisesRegex(module.QueueError, 'public'):
            module.scan(gh, self.store, self.cfg)
        gh.patch_source.assert_not_called()

    def test_manual_claim_rechecks_bytes_and_live_revocation(self):
        gh = self.fixture()
        self.cfg.update(version=1, worker_hostname=module.socket.gethostname(),
                        token_file=str(self.root/'inert-token'),
                        patch_attachments_projects={'kencoder': True})
        filename = self.root / 'fixture-config.json'
        filename.write_text(json.dumps(self.cfg))
        filename.chmod(0o600)
        self.cfg['_preapproval_config_path'] = str(filename)
        self.approve_patch(gh)
        original = gh.patch_source.side_effect

        def changed(*args):
            if gh.patch_source.call_count == 2:
                return {**self.comment, 'body': 'g2c-patch-v1 comment.patch\nYQ=='}
            return original(*args)

        gh.patch_source.reset_mock()
        gh.patch_source.side_effect = changed
        with mock.patch.object(module.patches, 'install') as install, \
                mock.patch.object(module, 'run_exec') as run:
            with self.assertRaisesRegex(module.QueueError, 'edited'):
                module.run_one(gh, self.store, self.cfg, 1)
            cfg = module.load_config(filename)
            cfg['patch_attachments_projects']['kencoder'] = False
            filename.write_text(json.dumps(cfg))
            gh.patch_source.reset_mock()
            with self.assertRaisesRegex(module.QueueError, 'disabled'):
                module.run_one(gh, self.store, self.cfg, 1)
            gh.patch_source.assert_not_called()
        install.assert_not_called()
        run.assert_not_called()
        self.assertEqual(self.job()['status'], 'approved')
        module.scan(gh, self.store, self.cfg)
        self.assertEqual(self.job()['status'], 'pending')

    def test_atomic_install_conflict_idempotence_and_symlink_escape(self):
        gh = self.fixture()
        self.cfg['patch_attachments_projects'] = {'kencoder': True}
        item = module.remote_item(gh, gh.issue(1), self.cfg)
        metadata = item['patches']
        install = module.patches.install
        issue_dir = self.target / 'issue-1'
        dest = issue_dir / 'comment.patch'
        install(self.binding, 1, metadata, [self.data])
        original = dest.stat().st_ino
        install(self.binding, 1, metadata, [self.data])
        self.assertEqual(dest.stat().st_ino, original)
        dest.write_bytes(b'operator content')
        with self.assertRaisesRegex(module.patches.PatchError, 'differs'):
            install(self.binding, 1, metadata, [self.data])
        self.assertEqual(dest.read_bytes(), b'operator content')
        with self.assertRaisesRegex(module.patches.PatchError, 'identity changed'):
            module.patches.verify_installed(self.binding, 1, metadata)
        issue_dir.rename(self.target / 'old-issue')
        issue_dir.symlink_to(self.root)
        with self.assertRaises(OSError):
            install(self.binding, 1, metadata, [self.data])
        self.assertFalse((self.root / 'comment.patch').exists())
        issue_dir.unlink()
        issue_dir.mkdir()
        dest.symlink_to(self.target / 'old-issue/comment.patch')
        with self.assertRaises(OSError):
            install(self.binding, 1, metadata, [self.data])
        self.assertTrue(dest.is_symlink())

    def test_local_permission_updates_only_one_setting_and_rejects_conflict(self):
        self.cfg.update(version=1, worker_hostname=module.socket.gethostname(),
                        token_file=str(self.root/'inert-token'), bridge_cli=str(self.bin))
        self.enable_preapproval()
        filename = self.root / 'fixture-config.json'
        filename.write_text(json.dumps(self.cfg))
        filename.chmod(0o400)
        settings = module.patch_permission_settings
        before = settings(filename, 'kencoder')
        self.assertFalse(before['enabled'])
        with mock.patch('gpt2codex_queue_project.registered_metadata'):
            enabled = settings(filename, 'kencoder', True, before['revision'])
            self.assertTrue(enabled['enabled'])
        config = module.load_config(filename)
        self.assertEqual(config.pop('patch_attachments_projects'), {'kencoder': True})
        self.assertEqual(config, self.cfg)
        self.assertEqual(filename.stat().st_mode & 0o777, 0o400)
        with self.assertRaisesRegex(module.QueueError, 'changed'):
            settings(filename, 'kencoder', False, before['revision'])
        self.assertFalse(settings(filename, 'kencoder', False, enabled['revision'])['enabled'])
        filename.chmod(0o600)
        for invalid in ({'unknown': True}, {'kencoder': 1}, []):
            filename.write_text(json.dumps({**self.cfg, 'patch_attachments_projects': invalid}))
            with self.assertRaises(module.QueueError):
                module.load_config(filename)

    def test_combined_project_permissions_roundtrip_and_atomic_conflicts(self):
        self.cfg.update(version=1, worker_hostname=module.socket.gethostname(),
                        token_file=str(self.root/'inert-token'), bridge_cli=str(self.bin))
        self.cfg['project_roots']['second'] = str(self.root/'second')
        self.cfg['preapproved_projects'] = {'second': {'enabled': True, 'sandbox': {'mode': 'read-only'}}}
        self.cfg['patch_attachments_projects'] = {'second': True}
        path = self.root / 'fixture-config.json'
        path.write_text(json.dumps(self.cfg))
        path.chmod(0o600)
        settings = module.project_permission_settings
        before = settings(path, 'kencoder')
        self.assertFalse(before['preapproval'])
        self.assertFalse(before['patch'])
        self.assertEqual(before['sandbox'], {'mode': 'workspace-write', 'network': False,
                                            'read_dirs': [], 'write_dirs': [], 'deny_paths': []})
        sandbox = {'mode': 'workspace-write', 'network': True, 'read_dirs': ['/fixture/read'],
                   'write_dirs': ['/fixture/write'], 'deny_paths': ['/fixture/denied']}
        with mock.patch('gpt2codex_queue_project.registered_metadata') as metadata:
            saved = settings(path, 'kencoder', {'preapproval': True, 'patch': False, 'sandbox': sandbox},
                             before['revision'])
            metadata.assert_called_once()
        self.assertEqual(saved, settings(path, 'kencoder'))
        self.assertEqual(saved['sandbox'], sandbox)
        self.assertTrue(saved['preapproval'])
        self.assertFalse(saved['patch'])
        toggled = {'preapproval': False, 'patch': True, 'sandbox': sandbox}
        with mock.patch('gpt2codex_queue_project.registered_metadata'):
            result = settings(path, 'kencoder', toggled, saved['revision'])
        self.assertEqual({k: v for k, v in result.items() if k != 'revision'}, toggled)
        config = module.load_config(path)
        self.assertEqual(config['preapproved_projects'].pop('kencoder'), {'enabled': False, 'sandbox': sandbox})
        self.assertTrue(config['patch_attachments_projects'].pop('kencoder'))
        self.assertEqual(config, self.cfg)

        unchanged = path.read_bytes()
        for invalid in ({'mode': 'read-only', 'write_dirs': ['/fixture/write']},
                        {'read_dirs': ['relative']}, {'deny_paths': ['/fixture/*']}, {'network': 1}):
            with self.assertRaises(module.QueueError):
                settings(path, 'kencoder', {**toggled, 'sandbox': invalid}, result['revision'])
            self.assertEqual(path.read_bytes(), unchanged)

        readonly = {'preapproval': False, 'patch': False, 'sandbox': {'mode': 'read-only'}}
        manual_edit = unchanged + b'\n'
        fsync = module.os.fsync
        def edit_during_staging(fd):
            fsync(fd)
            path.write_bytes(manual_edit)
        with mock.patch.object(module.os, 'fsync', side_effect=edit_during_staging):
            with self.assertRaises(module.PermissionConflict):
                settings(path, 'kencoder', readonly, result['revision'])
        self.assertEqual(path.read_bytes(), manual_edit)
        self.assertEqual(list(self.root.glob('.queue-config-*')), [])
        with self.assertRaises(module.PermissionConflict):
            settings(path, 'kencoder', readonly, result['revision'])
        fresh = settings(path, 'kencoder')
        with mock.patch.object(module, 'exchange_policy_files', side_effect=OSError('fixture')):
            with self.assertRaises(OSError):
                settings(path, 'kencoder', readonly, fresh['revision'])
        self.assertEqual(path.read_bytes(), manual_edit)

        exchange = module.exchange_policy_files
        saved_by_editor = manual_edit + b'\n'
        def edit_at_replace(first, second):
            if path.read_bytes() == manual_edit:
                editor_file = path.with_name('editor.json')
                editor_file.write_bytes(saved_by_editor)
                editor_file.chmod(0o600)
                editor_file.replace(path)
            exchange(first, second)
        with mock.patch.object(module, 'exchange_policy_files', side_effect=edit_at_replace):
            with self.assertRaises(module.PermissionConflict):
                settings(path, 'kencoder', readonly, fresh['revision'])
        self.assertEqual(path.read_bytes(), saved_by_editor)
        self.assertEqual(list(self.root.glob('.queue-config-*')), [])
        fresh = settings(path, 'kencoder')

        def fail_directory_sync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode) and path.read_bytes() != saved_by_editor:
                raise OSError('fixture')
            fsync(fd)
        with mock.patch.object(module.os, 'fsync', side_effect=fail_directory_sync):
            with self.assertRaises(OSError):
                settings(path, 'kencoder', readonly, fresh['revision'])
        self.assertEqual(path.read_bytes(), saved_by_editor)
        result = settings(path, 'kencoder', readonly, fresh['revision'])
        self.assertEqual(result['sandbox']['mode'], 'read-only')
        self.assertFalse(result['patch'])
        cli = [_g2c_sys.executable, '-B', str(SCRIPT), '--config', str(path), 'project-permissions']
        listing = subprocess.run(cli, check=True, capture_output=True)
        self.assertEqual(json.loads(listing.stdout), sorted(self.cfg['project_roots']))
        suffix = ['kencoder', '--save', '--revision']
        stale = subprocess.run([*cli, *suffix, fresh['revision']], input=json.dumps(readonly).encode(),
                               capture_output=True)
        self.assertEqual((stale.returncode, json.loads(stale.stdout)), (2, {'error': 'revision_conflict'}))
        updated = {**readonly, 'sandbox': {'mode': 'read-only', 'network': True}}
        saved = subprocess.run([*cli, *suffix, result['revision']], input=json.dumps(updated).encode(),
                               check=True, capture_output=True)
        self.assertTrue(json.loads(saved.stdout)['sandbox']['network'])
        self.assertEqual(json.loads(saved.stdout), settings(path, 'kencoder'))

    def test_screen_backends_receive_same_installed_bytes_and_digest(self):
        import gpt2codex_queue_project as project
        import gpt2codex_queue_recovery as recovery
        import gpt2codex_queue_screen as screen

        gh = self.fixture()
        self.cfg['patch_attachments_projects'] = {'kencoder': True}
        result = {'exit_code': 0, 'thread_id': 'synthetic-thread',
                  'turns_started': 1, 'turns_completed': 1}
        for backend in ('screen', 'project-screen'):
            with self.subTest(backend=backend):
                self.store.save({'version': module.VERSION, 'jobs': {}})
                self.approve_patch(gh, backend)
                proof = {'metadata': {'type': 'standard'}}
                with mock.patch.object(module, 'require_runnable_backend'), \
                        mock.patch.object(project, 'registry_lease', return_value=contextlib.nullcontext()), \
                        mock.patch.object(project, 'preclaim', return_value=proof), \
                        mock.patch.object(project, 'validate_start'), \
                        mock.patch.object(project, 'anchor_ready', return_value=({}, {})), \
                        mock.patch.object(screen, 'require_chatgpt'), \
                        mock.patch.object(recovery, 'ensure_anchor', return_value=({}, {}, False)) as restore, \
                        mock.patch.object(screen, 'launch', return_value=self.root/'slot') as legacy, \
                        mock.patch.object(project, 'launch', return_value=(self.root/'slot', {}, {}, 'q1')) as scoped, \
                        mock.patch.object(screen, 'wait_turn', return_value=result), \
                        mock.patch.object(project, 'wait_turn', return_value=result):
                    self.assertEqual(module.run_one(gh, self.store, self.cfg, 1, backend=backend), 0)
                call = legacy if backend == 'screen' else scoped
                item, prompt = call.call_args.args[1], call.call_args.args[4]
                self.assertEqual(item['patches'], self.job()['patches'])
                self.assertIn(item['patches'][0]['sha256'], prompt)
                self.assertEqual((self.target/'issue-1/comment.patch').read_bytes(), self.data)
                self.assertEqual(restore.called, backend == 'project-screen')
                if restore.called:
                    self.assertTrue(callable(restore.call_args.kwargs['recheck']))

    def test_preapproved_explicit_sandbox_deny_blocks_install(self):
        digest = hashlib.sha256(b'artifact fixture\n').hexdigest()
        gh = self.fixture('artifact:2 ' + digest, preapprove=True)
        self.enable_preapproval()
        self.cfg['patch_attachments_projects'] = {'kencoder': True}
        self.cfg['preapproved_projects']['kencoder']['sandbox'] = {'deny_paths': [str(self.target)]}
        module.scan(gh, self.store, self.cfg)
        self.assertEqual(self.job()['status'], 'preapproved')
        with mock.patch.object(module, 'run_exec') as run, \
                self.assertRaisesRegex(module.QueueError, 'denied'):
            module.run_one(gh, self.store, self.cfg, 1)
        run.assert_not_called()
        self.assertFalse((self.target/'issue-1').exists())

    def test_legacy_runner_finishes_without_resume_after_installed_bytes_change(self):
        import gpt2codex_queue_screen as screen

        gh = self.fixture()
        self.cfg['patch_attachments_projects'] = {'kencoder': True}
        item = module.remote_item(gh, gh.issue(1), self.cfg)
        module.patches.install(self.binding, 1, item['patches'], item['_patch_payloads'])
        installed = self.target / 'issue-1/comment.patch'
        slot = self.store.log_dir / 'runner'
        slot.mkdir(mode=0o700)
        prompt = self.store.tmp_dir / 'prompt'
        prompt.write_text('Synthetic prompt')
        prompt.chmod(0o600)
        self.bin.write_text("""#!/usr/bin/python3
from pathlib import Path
import json, sys
assert sys.argv[1] == 'exec'
Path(%r).write_text('changed after launch')
print(json.dumps({'type': 'thread.started', 'thread_id': '11111111-1111-4111-8111-111111111111'}))
print(json.dumps({'type': 'turn.started'}))
print(json.dumps({'type': 'turn.completed'}))
""" % str(installed))
        screen.write(slot / 'spec.json', {'number': 1, 'cwd': str(self.project),
                     'codex': str(self.bin), 'prompt': str(prompt),
                     'mode': 'workspace-write', 'backend': 'screen', 'project': 'kencoder',
                     'workspace_binding': self.workspace_binding,
                     'patches': item['patches'], 'patch_binding': self.binding})
        with mock.patch.object(screen, 'require_chatgpt'):
            self.assertEqual(screen.runner(slot), 0)
        result = screen.read(slot / 'result.json')
        self.assertEqual(result['exit_code'], 0)
        self.assertFalse(result['automatic_resume'])
        self.assertEqual(screen.read(slot / 'phase.json'), result)
        self.assertFalse((slot / 'resume.json').exists())

    def test_patch_http_endpoints_version_bound_and_no_redirect(self):
        api = module.GitHub('inert', self.cfg['repository'])
        with mock.patch.object(module.urllib.request, 'build_opener') as opener:
            stream = opener.return_value.open.return_value.__enter__.return_value
            stream.read.return_value = b'{}'
            api.patch_source(1, 'artifact', 3)
            request = opener.return_value.open.call_args.args[0]
            self.assertTrue(request.full_url.endswith('/issues/1/artifacts/3?per_page=1'))
            self.assertEqual(request.get_header('X-github-api-version'), '2026-03-10')
            self.assertIsInstance(opener.call_args.args[0], module.NoRedirect)
            self.assertIsNone(opener.call_args.args[0].redirect_request(None, None, 301, '', {}, 'other'))
            api.patch_source(1, 'comment', 41)
            request = opener.return_value.open.call_args.args[0]
            self.assertTrue(request.full_url.endswith('/issues/comments/41'))
            self.assertEqual(request.get_header('X-github-api-version'), '2022-11-28')
            stream.read.return_value = b' ' * (module.patches.MAX_SOURCE_RESPONSE + 1)
            with self.assertRaisesRegex(module.QueueError, 'too large'):
                api.patch_source(1, 'comment', 41)
            opener.return_value.open.side_effect = module.urllib.error.HTTPError(
                request.full_url, 410, 'Gone', {}, None)
            with self.assertRaisesRegex(module.QueueError, 'preview'):
                api.patch_source(1, 'artifact', 3)

    def test_gui_block_never_serializes_patch_bytes(self):
        gh = self.fixture()
        self.cfg['patch_attachments_projects'] = {'kencoder': True}
        module.scan(gh, self.store, self.cfg)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            module.gui_detail(gh, self.store, self.cfg, 1)
        self.assertEqual(json.loads(output.getvalue())['patches'][0]['name'], 'comment.patch')
        self.assertNotIn('_patch_payloads', output.getvalue())
        self.cfg['patch_attachments_projects']['kencoder'] = False
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            module.gui_detail(gh, self.store, self.cfg, 1)
        detail = json.loads(output.getvalue())
        self.assertIn('disabled', detail['patch_block'])
        self.assertNotIn('patches', detail)
        self.assertEqual(detail['previous_patches'][0]['sha256'], hashlib.sha256(self.data).hexdigest())

if __name__ == "__main__":
    unittest.main(verbosity=2)
