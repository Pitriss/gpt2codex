#!/usr/bin/env python3
"""Offline recovery publication against private fixture state and simulated GitHub."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location(
    'queue_recovery_summary', ROOT / 'gpt2codex-queue-recovery-summary.py')
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)
queue = recovery.queue

NUMBER = 90
REPO = 'Example/Queue'
REPO_ID = 141
ACTOR = 42
THREAD = '0199a213-81c0-7800-8aa1-bbab2a035a53'
TURN = '0199a213-81c0-7800-8aa1-bbab2a035a54'
URL = f'{queue.API}/repos/{REPO}/issues/{NUMBER}'


class GitHub:
    repo = REPO

    def __init__(self):
        self.repo_data = {'id': REPO_ID, 'full_name': REPO, 'private': True, 'archived': False, 'has_issues': True}
        self.issue_data = {
            'id': 1290, 'number': NUMBER, 'state': 'open', 'repository_url': f'{queue.API}/repos/{REPO}',
            'title': '[g2c] Queue documentation', 'user': {'login': 'operator'},
            'body': '### Projekt\n\nfixture\n\n### Rezim\n\nworkspace-write\n\n### Zadani\n\nInspect documentation.',
        }
        self.actor = ACTOR
        self.comments = []
        self.posts = 0
        self.failure = None
        self.before_post = lambda: None
        self.after_scan = lambda: None

    def repository(self):
        return self.repo_data

    def validate_repo(self):
        pass  # Existing worker scan uses a separate validation interface.

    def issues(self):
        return [self.issue_data]

    def issue(self, number):
        assert number == NUMBER
        return self.issue_data

    def actor_id(self):
        return self.actor

    def issue_comments(self, number):
        assert number == NUMBER
        yield from self.comments
        self.after_scan()

    def post_recovery_comment(self, number, body):
        assert number == NUMBER
        self.before_post()
        self.posts += 1
        if self.failure == 'timeout_before':
            raise TimeoutError('must not appear in the outbox')
        if self.failure == 'reject':
            raise queue.PostRejected('fixture HTTP rejection')
        comment = {'id': 938, 'body': body, 'user': {'id': self.actor}, 'issue_url': URL}
        self.comments.append(comment)
        if self.failure == 'crash_after':
            raise KeyboardInterrupt
        if self.failure == 'timeout_after':
            raise TimeoutError('must not appear in the outbox')
        return comment


class RecoverySummaryTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        with mock.patch.object(Path, 'home', return_value=self.root):
            self.store = queue.Store(self.root)
        self.cfg = {'repository': REPO, 'worker_hostname': 'test-host', 'allowed_authors': ['operator'],
                    'project_roots': {'fixture': str(self.root)}, 'execution_backend': 'exec'}
        self.api = GitHub()
        self.report = self.root / 'recovery.json'
        self.report.write_text(json.dumps({
            'summary': ['Queue documentation was recovered.'],
            'tests': [{'name': f'Fixture suite {i}', 'status': status} for i, status in
                      enumerate(('PASS', 'FAIL', 'BLOCKED', 'NOT RUN'))],
        }))
        self.report.chmod(0o600)
        self.job = {
            **queue.compact(queue.parse_issue(self.api.issue_data, self.cfg)),
            'status': 'unknown', 'backend': queue.app_server.BACKEND, 'worker_host': 'test-host',
            'handoff_nonce': 'b' * 32, 'handoff_version': 1, 'started_at': 1,
            'app_prompt_digest': 'c' * 64, 'app_recovery_diagnostic': 'original_claim_policy_changed',
            'app_sandbox': {'type': 'workspaceWrite'}, 'artifact_root': str(self.root),
            'workspace_binding': {'root': str(self.root)}, 'runtime_generation': 'original-runtime',
            'app_root': queue.app_root_identity(self.root), 'thread_id': THREAD, 'exit_code': None,
            'app_turn_state': {'active': TURN, 'thread': THREAD, 'pending': False, 'outcome': None,
                               'turns': [{'id': TURN, 'origin': 'queue'}]},
        }
        self.job['app_claim'] = queue.app_claim_binding(self.job)
        self.write_job(self.job)
        self.output = io.StringIO()
        self.output.isatty = lambda: True
        self.enterContext(contextlib.redirect_stdout(self.output))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def write_job(self, job):
        with self.store.lock():
            state = self.store.load()
            state['jobs'][str(NUMBER)] = job
            self.store.save(state)

    def outbox(self):
        return self.store.load().get('recovery_publications', {}).get(str(NUMBER))

    def restart(self):
        with mock.patch.object(Path, 'home', return_value=self.root):
            self.store = queue.Store(self.root, publication_only=True)

    def action(self, apply=True, **kwargs):
        args = {'api': self.api, 'store': self.store, 'cfg': self.cfg, 'number': NUMBER,
                'digest': self.job['digest'], 'repo_id': REPO_ID, 'path': self.report, 'apply': apply}
        return recovery.publish_recovery_summary(**{**args, **kwargs})

    def tty(self, approve=lambda prompt: prompt.removeprefix('Type ').removesuffix(': ')):
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(sys.stdin, 'isatty', return_value=True))
        stack.enter_context(mock.patch('builtins.input', side_effect=approve))
        return stack

    def test_preview_cancel_and_noninteractive_are_read_only(self):
        initial = self.store.file.read_bytes()
        self.assertTrue(self.action(apply=False))
        self.assertIn('G2C-RECOVERY/1', self.output.getvalue())
        self.assertIn('**UNKNOWN**', self.output.getvalue())
        for status in ('PASS', 'FAIL', 'BLOCKED', 'NOT RUN'):
            self.assertIn(f'- {status}', self.output.getvalue())
        with self.tty(lambda prompt: f'PUBLIKUJI {NUMBER}'), self.assertRaisesRegex(queue.QueueError, 'cancelled'):
            self.action()
        with mock.patch.object(sys.stdin, 'isatty', return_value=False), self.assertRaisesRegex(queue.QueueError, 'terminal'):
            self.action()
        self.assertEqual(self.store.file.read_bytes(), initial)
        self.assertEqual(self.api.posts, 0)
        self.assertFalse((self.store.state_dir / f'issue-{NUMBER}.publication.lock').exists())

    def test_identity_failures_prevent_post(self):
        remote = copy.deepcopy(self.api.issue_data)
        for key, value in {'id': 999, 'number': 99, 'repository_url': URL,
                           'state': 'closed', 'body': remote['body'] + ' edited'}.items():
            with self.subTest(remote=key):
                self.api.issue_data = {**remote, key: value}
                with self.assertRaises(queue.QueueError):
                    self.action()
        self.api.issue_data = remote
        for changes in ({'id': 9}, {'full_name': 'Other/Queue'}, {'private': False}, {'archived': True}):
            with self.subTest(repo=changes), mock.patch.object(self.api, 'repo_data', {**self.api.repo_data, **changes}):
                with self.assertRaisesRegex(queue.QueueError, 'repository identity'):
                    self.action()
        with self.assertRaises(queue.QueueError):
            self.action(digest='f' * 64)
        for key, value in {'backend': 'project-screen', 'project': 'other', 'mode': 'read-only',
                           'worker_host': 'other', 'handoff_nonce': 'd' * 32,
                           'app_claim': 'f' * 64, 'app_root': [1, 2], 'thread_id': TURN,
                           'exit_code': 0, 'handoff': {'phase': 'published'}, 'app_receipt': 'pending'}.items():
            with self.subTest(claim=key):
                self.write_job({**self.job, key: value})
                with self.assertRaises(queue.QueueError):
                    self.action()
        for status in ('running', 'done', 'failed', 'stale'):
            with self.subTest(status=status):
                self.write_job({**self.job, 'status': status})
                with self.assertRaises(queue.QueueError):
                    self.action()
        for field, value in (('active', THREAD), ('outcome', 'completed'), ('pending', True), ('turns', [])):
            self.write_job({**self.job, 'app_turn_state': {**self.job['app_turn_state'], field: value}})
            with self.assertRaises(queue.QueueError):
                self.action()
        self.assertEqual(self.api.posts, 0)
        self.assertIsNone(self.outbox())

    def test_recheck_after_confirmation(self):
        def mutate(edit):
            def approve(prompt):
                edit()
                return prompt.removeprefix('Type ').removesuffix(': ')
            return approve

        updated = copy.deepcopy(self.job)
        updated['app_turn_state'].update(active=THREAD, turns=[{'id': THREAD}])
        with self.tty(mutate(lambda: self.write_job(updated))), self.assertRaisesRegex(queue.QueueError, 'changed after preview'):
            self.action()
        self.write_job(self.job)
        with self.tty(mutate(lambda: setattr(self.api, 'actor', 99))), self.assertRaisesRegex(queue.QueueError, 'publisher changed'):
            self.action()
        self.api.actor = ACTOR
        with self.tty(mutate(lambda: self.api.issue_data.update(title='[g2c] edited'))), self.assertRaisesRegex(queue.QueueError, 'request changed'):
            self.action()
        self.assertEqual(self.api.posts, 0)
        self.assertIsNone(self.outbox())

    def test_remote_comparison_checks_full_digest_project_and_mode(self):
        cfg = {**self.cfg, 'project_roots': {**self.cfg['project_roots'], 'other': str(self.root)}}
        for changes in ({'digest': 'd' * 64}, {'project': 'other'}, {'mode': 'read-only'}):
            with self.subTest(changes=changes):
                job = {**self.job, **changes}
                job['app_claim'] = queue.app_claim_binding(job)
                self.write_job(job)
                with self.assertRaisesRegex(queue.QueueError, 'request, project or mode differs'):
                    self.action(cfg=cfg, digest=job['digest'])
        self.assertEqual(self.api.posts, 0)

    def test_private_summary_rejects_paths_secrets_raw_data_and_extra_fields(self):
        valid_test = {'name': 'Smoke', 'status': 'PASS'}
        for report in ({'summary': ['Stored in /home/local/private.log'], 'tests': [valid_test]},
                       {'summary': ['Stored in-/home/local/private.log'], 'tests': [valid_test]},
                       {'summary': ['ghp_fake'], 'tests': [{'name': 'Smoke', 'status': 'PASS'}]},
                       {'summary': ['Text\nG2C-HANDOFF/1'], 'tests': [{'name': 'Smoke', 'status': 'PASS'}]},
                       {'summary': ['Text'], 'tests': [{'name': 'Smoke', 'status': 'PASS'}], 'raw_rpc': ''}):
            with self.subTest(report=report):
                self.report.write_text(json.dumps(report))
                with self.assertRaisesRegex(queue.QueueError, 'safe summary'):
                    self.action(apply=False)
        self.assertEqual(self.api.posts, 0)

    def test_crash_before_post_persists_intent_and_refuses_retry(self):
        def crash():
            self.assertEqual(self.outbox()['phase'], 'posting')
            self.assertEqual(self.outbox()['sha256'], hashlib.sha256(self.outbox()['body'].encode()).hexdigest())
            raise KeyboardInterrupt

        with self.tty():
            self.api.before_post = crash
            with self.assertRaises(KeyboardInterrupt):
                self.action()
            self.restart()
            self.api.before_post = lambda: self.fail('unexpected second POST')
            self.assertFalse(self.action(path=None))
        self.assertEqual(self.outbox()['phase'], 'needs-review')
        self.assertEqual(self.outbox()['diagnostic'], 'delivery_unknown_no_repost')
        self.assertEqual(self.api.posts, 0)

    def test_intent_storage_failure_aborts_before_post(self):
        with self.tty(), mock.patch.object(self.store, 'save', side_effect=OSError('fixture fsync')):
            with self.assertRaisesRegex(OSError, 'fixture fsync'):
                self.action()
        with self.tty(), mock.patch.object(queue, 'MAX_RESPONSE', self.store.file.stat().st_size):
            with self.assertRaisesRegex(queue.QueueError, 'state size limit'):
                self.action()
        self.assertEqual(self.api.posts, 0)
        self.assertIsNone(self.outbox())

    def test_crash_after_post_reconciles_using_persisted_body_and_all_pages(self):
        self.api.failure = 'crash_after'
        with self.tty():
            with self.assertRaises(KeyboardInterrupt):
                self.action()
            self.assertEqual(self.outbox()['phase'], 'posting')
            self.restart()
            self.api.after_scan = mock.Mock(side_effect=queue.QueueError('page unavailable'))
            self.assertFalse(self.action(path=None))
            self.api.after_scan.assert_called_once()
            self.assertEqual(self.outbox()['diagnostic'], 'reconciliation_unavailable')
            self.api.after_scan = lambda: None
            self.assertTrue(self.action(path=None))
            self.assertTrue(self.action(path=None))
        self.assertEqual(self.outbox()['comment_id'], 938)
        self.assertEqual(self.api.posts, 1)

    def test_uncertain_absence_wrong_author_and_different_body_never_repost(self):
        self.api.failure = 'timeout_before'
        with self.tty():
            self.assertFalse(self.action())
            body = self.outbox()['body']
            self.assertNotIn('must not appear', self.store.file.read_text())
            for author, text in ((77, body), (ACTOR, body + '\nChanged.')):
                self.api.comments = [{'id': 938, 'user': {'id': author}, 'body': text, 'issue_url': URL}]
                self.assertFalse(self.action(path=None))
                self.assertEqual(self.outbox()['diagnostic'], 'conflicting_recovery_comment')
        self.assertEqual(self.api.posts, 1)

    def test_timeout_after_post_reconciles_in_same_invocation(self):
        self.api.failure = 'timeout_after'
        with self.tty():
            self.assertTrue(self.action())
        self.assertEqual(self.outbox()['diagnostic'], 'remote_confirmed')
        self.assertEqual(self.api.posts, 1)

    def test_explicit_rejection_retries_only_identical_report(self):
        self.api.failure = 'reject'
        with self.tty():
            self.assertFalse(self.action())
            self.assertEqual(self.outbox()['phase'], 'rejected')
            self.report.write_text(self.report.read_text().replace('was recovered', 'changed'))
            with self.assertRaisesRegex(queue.QueueError, 'approved comment differs'):
                self.action()
            self.api.failure = None
            self.assertTrue(self.action(path=None))
        self.assertEqual(self.api.posts, 2)

    def test_concurrent_apply_leaves_original_claim_and_reservation_unchanged(self):
        barrier = threading.Barrier(2)

        def approve(prompt):
            barrier.wait(timeout=5)
            return prompt.removeprefix('Type ').removesuffix(': ')

        with self.tty(approve), ThreadPoolExecutor(max_workers=2) as pool:
            self.api.before_post = lambda: time.sleep(0.03)
            calls = [pool.submit(self.action) for _ in range(2)]
            self.assertEqual([call.result(timeout=5) for call in calls], [True, True])
        self.assertEqual(self.api.posts, 1)
        self.assertEqual(self.api.issue_data['state'], 'open')
        state = self.store.load()
        self.assertEqual(state['jobs'], {str(NUMBER): self.job})
        with self.assertRaisesRegex(queue.QueueError, 'unresolved project claim'):
            queue.check_claim_order(state, NUMBER + 1, 'fixture', queue.app_server.BACKEND, self.cfg)

    def test_cli_uses_only_publication_without_runtime_or_codex(self):
        with self.tty(), mock.patch.object(queue, 'load_config', side_effect=lambda _: dict(self.cfg)), \
                mock.patch.object(queue, 'read_token', return_value='fixture'), \
                mock.patch.object(recovery, 'RecoveryGitHub', return_value=self.api), \
                mock.patch.object(queue, 'policy_lease', return_value=contextlib.nullcontext()), \
                mock.patch.object(queue, 'Store', return_value=self.store), \
                mock.patch.object(queue.runtime, 'selection') as runtime, \
                mock.patch.object(queue.subprocess, 'Popen') as process, \
                mock.patch.object(queue.app_server, 'Session') as session:
            argv = ['--repo-root', str(self.root), str(NUMBER), str(self.report),
                    '--expect-digest', self.job['digest'], '--expect-repository-id', str(REPO_ID)]
            self.assertEqual(recovery.main(argv), 0)
            self.assertEqual(self.api.posts, 0)
            self.assertEqual(recovery.main([*argv, '--apply']), 0)
            self.assertEqual(self.api.posts, 1)
            runtime.assert_not_called()
            process.assert_not_called()
            session.assert_not_called()

    def test_recovery_post_refuses_redirect(self):
        api = recovery.RecoveryGitHub('fixture', REPO)
        with mock.patch.object(queue.urllib.request, 'build_opener') as opener:
            opener.return_value.open.side_effect = urllib.error.HTTPError(URL, 302, 'redirect', {}, None)
            with self.assertRaisesRegex(queue.QueueError, 'HTTP 302'):
                api.post_recovery_comment(NUMBER, 'fixture')
            self.assertIsInstance(opener.call_args.args[0], queue.NoRedirect)
            self.assertEqual(opener.return_value.open.call_args.args[0].method, 'POST')

    def settle(self, apply=True):
        return recovery.settle_reservation(self.store, self.cfg, NUMBER, self.job['digest'], apply=apply)

    def test_settlement_keeps_history_and_only_newer_job_is_dispatchable(self):
        with self.store.lock():
            state = self.store.load()
            state['jobs'][str(NUMBER + 1)] = {
                **self.job, 'number': NUMBER + 1, 'status': queue.app_server.APPROVED,
            }
            self.store.save(state)
        with self.assertRaisesRegex(queue.QueueError, 'unresolved project claim'):
            queue.check_claim_order(state, NUMBER + 1, 'fixture', queue.app_server.BACKEND, self.cfg)
        with self.tty(), mock.patch.object(recovery, 'verify_original_endpoint_gone') as proof:
            self.settle()
            self.assertEqual(proof.call_count, 2)
            self.settle()
            self.assertEqual(proof.call_count, 2)
        self.restart()
        state = self.store.load()
        resolved = state['jobs'][str(NUMBER)]
        self.assertEqual(resolved['status'], 'discarded')
        self.assertEqual(recovery.historical_unknown(resolved), self.job)
        self.assertFalse(queue.unresolved_claim(resolved))
        queue.check_claim_order(state, NUMBER + 1, 'fixture', queue.app_server.BACKEND, self.cfg)
        queue.scan(self.api, self.store, self.cfg)
        self.assertEqual(self.store.load()['jobs'][str(NUMBER)], resolved)
        self.api.issue_data['body'] += ' Edited remotely.'
        queue.scan(self.api, self.store, self.cfg)
        self.assertEqual(self.store.load()['jobs'][str(NUMBER)], resolved)
        pool = mock.Mock()
        queue._dispatch_parallel(self.api, self.store, self.cfg, pool, {}, queue._approved_jobs(self.store))
        pool.submit.assert_called_once_with(
            queue._run_one_logged, self.api, self.store, self.cfg, NUMBER + 1, queue.app_server.BACKEND)
        for action in ('discard', 'resume'):
            with self.assertRaises(queue.QueueError):
                queue.operator_action(self.store, NUMBER, action, self.job['digest'], f'{action.upper()} {NUMBER}')
        self.assertIsNone(self.outbox())
        self.assertEqual(self.api.posts, 0)

    def test_preview_cancel_busy_and_changed_evidence_keep_reservation(self):
        before = self.store.file.read_bytes()
        endpoint = queue._queue_file_lock(self.store.state_dir / 'project-fixture.app-server.lock',
                                          recovery.fcntl.LOCK_EX, 'fixture busy')
        with mock.patch.object(recovery, 'verify_original_endpoint_gone') as proof:
            self.settle(apply=False)
            self.assertEqual(self.store.file.read_bytes(), before)
            with self.tty(lambda _: 'cancel'), self.assertRaisesRegex(queue.QueueError, 'cancelled'):
                self.settle()
            with self.tty(), endpoint, self.assertRaisesRegex(queue.QueueError, 'still owns project'):
                self.settle()
            proof.side_effect = [None, queue.QueueError('changed evidence')]
            with self.tty(), self.assertRaisesRegex(queue.QueueError, 'changed evidence'):
                self.settle()
        self.assertEqual(self.store.file.read_bytes(), before)
        self.assertTrue(queue.unresolved_claim(self.store.load()['jobs'][str(NUMBER)]))

    def test_live_and_gone_processes_and_namespace_mismatch(self):
        with subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)']) as child:
            try:
                record = queue.app_server.endpoint_generation(child.pid)
                with self.assertRaisesRegex(queue.QueueError, 'live or its absence'):
                    recovery.verify_original_app_process_gone(record, 'endpoint')
                bad = {**record, 'pid_namespace': [0, 0]}
                with self.assertRaisesRegex(queue.QueueError, 'original host'):
                    recovery.verify_original_app_process_gone(bad, 'endpoint')
            finally:
                child.terminate()
                child.wait(timeout=5)
        recovery.verify_original_app_process_gone(record, 'endpoint')

    def test_socket_and_unproven_process_refuse_settlement(self):
        directory = self.store.tmp_dir / 'app-fixture'
        directory.mkdir(mode=0o700)
        path = directory / 'rpc.sock'
        path.touch()
        job = {**self.job, 'app_console': {'socket': str(path), 'inode': [0, 1],
                                           'endpoint': {'pid': 12}, 'server': {'pid': 13}}}
        self.write_job(job)
        with mock.patch.object(recovery, 'verify_original_app_process_gone') as verify:
            with self.assertRaisesRegex(queue.QueueError, 'socket path still exists'):
                self.settle(apply=False)
            self.assertEqual([call.args[1] for call in verify.call_args_list], ['endpoint', 'server'])
        with self.assertRaisesRegex(queue.QueueError, 'process identity incomplete'):
            self.settle(apply=False)
        self.assertEqual(self.store.load()['jobs'][str(NUMBER)], job)

    def test_publication_can_follow_settlement_without_changing_original_comment(self):
        self.action(apply=False)
        first = self.output.getvalue()
        self.output.seek(0)
        self.output.truncate(0)
        with self.tty(), mock.patch.object(recovery, 'verify_original_endpoint_gone'):
            self.settle()
        self.output.seek(0)
        self.output.truncate(0)
        self.action(apply=False)
        self.assertEqual(self.output.getvalue(), first)
        with self.tty():
            self.assertTrue(self.action())
        resolved = self.store.load()['jobs'][str(NUMBER)]
        self.assertEqual(recovery.historical_unknown(resolved), self.job)
        resolved['app_turn_state']['active'] = THREAD
        self.write_job(resolved)
        with self.assertRaisesRegex(queue.QueueError, 'history differs'):
            self.action(apply=False)

    def test_settlement_cli_does_not_read_token_or_select_runtime(self):
        with mock.patch.object(queue, 'load_config', side_effect=lambda _: dict(self.cfg)), \
                mock.patch.object(queue, 'read_token') as token, \
                mock.patch.object(queue, 'Store', return_value=self.store), \
                mock.patch.object(queue.runtime, 'selection') as runtime, \
                mock.patch.object(recovery, 'verify_original_endpoint_gone') as proof:
            result = recovery.main(['--repo-root', str(self.root), '--settle-reservation', str(NUMBER),
                                    '--expect-digest', self.job['digest']])
        self.assertEqual(result, 0)
        proof.assert_called_once()
        token.assert_not_called()
        runtime.assert_not_called()
        self.assertEqual(self.store.load()['jobs'][str(NUMBER)], self.job)


if __name__ == '__main__':
    unittest.main()
