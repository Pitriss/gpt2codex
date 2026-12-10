#!/usr/bin/env python3
"""Preview, publish or administratively settle an UNKNOWN App Server claim."""
import argparse
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import urllib.error
import urllib.request

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location(
    'g2c_queue_recovery_dependencies', Path(__file__).with_name('gpt2codex-github-queue.py'))
queue = importlib.util.module_from_spec(spec)
spec.loader.exec_module(queue)
QueueError = queue.QueueError
PostRejected = queue.PostRejected


class RecoveryGitHub(queue.GitHub):
    def repository(self):
        return self.request('GET', f'/repos/{self.repo}')

    def post_recovery_comment(self, number, body):
        request = urllib.request.Request(
            f'{queue.API}/repos/{self.repo}/issues/{number}/comments',
            data=json.dumps({'body': body}).encode('utf-8'), method='POST', headers={
                'Accept': 'application/vnd.github+json',
                'Authorization': f'Bearer {self.token}',
                'Content-Type': 'application/json',
                'X-GitHub-Api-Version': '2022-11-28',
                'User-Agent': 'gpt2codex-github-queue/1',
            })
        try:
            with urllib.request.build_opener(queue.NoRedirect()).open(request, timeout=20) as response:
                raw = response.read(queue.MAX_RESPONSE + 1)
                if response.status == 201 and len(raw) <= queue.MAX_RESPONSE:
                    return json.loads(raw)
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 401, 403, 404, 405, 410, 422, 429):
                raise PostRejected(f'GitHub rejected POST: HTTP {exc.code}') from None
            raise QueueError(f'GitHub HTTP {exc.code}; recovery POST outcome unknown') from None
        return None


@contextlib.contextmanager
def preview_lock(store):
    # Share the Worker's existing lock inode without creating or writing it.
    fd = os.open(store.lockfile, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as lock:
        info = os.fstat(lock.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise QueueError('State lock ownership/type/mode invalid')
        fcntl.flock(lock, fcntl.LOCK_SH)
        yield


RECOVERY_DIAGNOSTICS = (
    'original_claim_policy_changed', 'original_app_server_process_lost',
    'original_endpoint_unavailable',
)
RESOLUTION_REASON = 'original_endpoint_and_server_gone'


def snapshot_digest(job):
    return hashlib.sha256(json.dumps(job, sort_keys=True, ensure_ascii=True).encode('ascii')).hexdigest()


def historical_unknown(job):
    if not isinstance(job, dict) or job.get('status') != 'discarded':
        return job
    resolution = job.get('unknown_resolution')
    if not isinstance(resolution, dict):
        return job
    original = {key: value for key, value in job.items() if key != 'unknown_resolution'}
    original['status'] = 'unknown'
    if (resolution.get('v') != 1 or resolution.get('original_status') != 'unknown'
            or resolution.get('reason') != RESOLUTION_REASON
            or resolution.get('snapshot_sha256') != snapshot_digest(original)):
        raise QueueError('Administrative UNKNOWN history differs from the original claim')
    return original


def recovery_claim(job, cfg, number, digest):
    if (not isinstance(job, dict) or job.get('status') != 'unknown'
            or job.get('backend') != queue.app_server.BACKEND
            or type(job.get('number')) is not int or job['number'] != number
            or type(job.get('id')) is not int or job['id'] <= 0
            or job.get('digest') != digest
            or job.get('worker_host') != cfg['worker_hostname']
            or not isinstance(job.get('project'), str) or job['project'] not in cfg['project_roots']
            or job.get('mode') not in ('read-only', 'workspace-write')
            or type(job.get('started_at')) is not int or job['started_at'] <= 0
            or type(job.get('handoff_version')) is not int or job['handoff_version'] != 1
            or job.get('app_recovery_diagnostic') not in RECOVERY_DIAGNOSTICS
            or job.get('exit_code') is not None
            or any(job.get(key) is not None for key in
                   ('handoff', 'handoff_correction', 'app_receipt', 'finished_at',
                    'previous_unknown', 'unknown_resolution'))):
        raise QueueError('Exact unresolved UNKNOWN App Server claim required')
    for key, width in (('handoff_nonce', 32), ('app_claim', 64), ('app_prompt_digest', 64),
                       ('request_body_digest', 64)):
        if not isinstance(job.get(key), str) or not re.fullmatch(r'[0-9a-f]{%d}' % width, job[key]):
            raise QueueError('Original App Server claim identity missing or invalid')
    root = queue.secure_project_dir(cfg['project_roots'][job['project']])
    approval = job.get('preapproval')
    if approval is not None and not isinstance(approval, dict):
        raise QueueError('Original App Server approval is invalid')
    binding = (approval or job).get('workspace_binding')
    if (job.get('artifact_root') != root or job.get('app_root') != queue.app_root_identity(root)
            or (job['mode'] == 'workspace-write'
                and (not isinstance(binding, dict) or binding.get('root') != root))
            or job['app_claim'] != queue.app_claim_binding(job)):
        raise QueueError('Original App Server claim or project root binding differs')
    snap = job.get('app_turn_state')
    turns = snap.get('turns') if isinstance(snap, dict) else None
    if (not isinstance(turns, list) or not turns or not isinstance(turns[-1], dict)
            or snap.get('thread') != job.get('thread_id')
            or snap.get('active') != turns[-1].get('id')
            or snap.get('pending') is not False or snap.get('outcome') is not None
            or snap.get('rejected', False) is not False or turns[-1].get('outcome') is not None):
        raise QueueError('Original active App Server thread/turn evidence differs')
    try:
        return queue.app_server.identifier(snap.get('thread')), queue.app_server.identifier(snap.get('active'))
    except queue.app_server.AppServerError:
        raise QueueError('Original App Server thread/turn identity missing or invalid') from None


def verify_original_app_process_gone(record, role):
    fields = {'pid', 'ticks', 'boot', 'host', 'uid', 'pid_namespace', 'user_namespace', 'exe'}
    if (not isinstance(record, dict) or record.keys() != fields
            or type(record['pid']) is not int or record['pid'] <= 0
            or type(record['ticks']) is not int or record['ticks'] <= 0
            or not inode_pair(record['exe'])):
        raise QueueError(f'Original {role} process identity incomplete')
    try:
        provenance = {'boot': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                      'host': os.uname().nodename, 'uid': os.getuid(),
                      'pid_namespace': queue.app_server.inode(Path('/proc/self/ns/pid').stat()),
                      'user_namespace': queue.app_server.inode(Path('/proc/self/ns/user').stat())}
        if (any(record[key] != value for key, value in provenance.items())
                or os.readlink('/proc/self') != str(os.getpid())):
            raise QueueError(f'Run settlement in the original host, boot and process namespaces ({role})')
        pid = record['pid']
        try:
            os.kill(pid, 0)  # Existence check only, no signal is delivered.
        except ProcessLookupError:
            try:
                Path(f'/proc/{pid}').lstat()
            except FileNotFoundError:
                return
        else:
            current = queue.app_server.generation(pid)
            if current['boot'] == record['boot'] and current['ticks'] > record['ticks']:
                return  # The same PID now belongs to a later generation.
    except (OSError, RuntimeError, ValueError, IndexError):
        raise QueueError(f'Original {role} process absence could not be verified') from None
    raise QueueError(f'Original {role} process is live or its absence could not be verified')


def inode_pair(value):
    return (isinstance(value, list) and len(value) == 2
            and all(type(part) is int and part >= 0 for part in value) and value[1] > 0)


def verify_original_endpoint_gone(store, job):
    console = job.get('app_console')
    if (not isinstance(console, dict) or console.keys() != {'endpoint', 'server', 'socket', 'inode'}
            or not isinstance(console['socket'], str) or not inode_pair(console['inode'])
            or job.get('app_closed_turn') is not None or job.get('app_operator_request') is not None):
        raise QueueError('Original independent App Server endpoint identity is incomplete or in use')
    path = Path(console['socket'])
    if (path.parent.parent != store.tmp_dir.resolve(strict=True) or path.name != 'rpc.sock'
            or not re.fullmatch(r'app-[A-Za-z0-9_]+', path.parent.name)):
        raise QueueError('Original App Server socket is outside the managed Queue path')
    for role in ('endpoint', 'server'):
        verify_original_app_process_gone(console[role], role)
    if console['endpoint']['pid'] == console['server']['pid']:
        raise QueueError('Original endpoint and App Server process identities overlap')
    try:
        directory = path.parent.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o077:
        raise QueueError('Original App Server socket directory cannot be verified')
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise QueueError('Original App Server socket path still exists')


def confirm(phrase):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise QueueError('Recovery action requires a local interactive terminal')
    try:
        if input(f'Type {phrase}: ') == phrase:
            return
    except EOFError:
        pass
    raise QueueError('Recovery action cancelled')


def save_state(store, state):
    # Match Store.save's format and keep the result within Store.load's limit.
    data = json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True).encode('utf-8')
    if len(data) + 1 > queue.MAX_RESPONSE:
        raise QueueError('Recovery record would exceed Queue state size limit')
    store.save(state)


def settle_reservation(store, cfg, number, digest, *, apply=False):
    key = str(number)
    with preview_lock(store):
        job = store.load()['jobs'].get(key)
        original = historical_unknown(job)
        recovery_claim(original, cfg, number, digest)
        if job['status'] == 'discarded':
            print(f'RECOVERY #{number}: reservation already settled, historical result UNKNOWN')
            return
        verify_original_endpoint_gone(store, job)
    sha = snapshot_digest(job)
    print(f"RECOVERY #{number}: project={job['project']} result=UNKNOWN "
          f"endpoint=gone server=gone socket=absent snapshot_sha256={sha}", flush=True)
    if not apply:
        return
    confirm(f'VYPOŘÁDAT {number} {sha}')
    config_path = cfg.get('_preapproval_config_path')
    project = job['project']
    with (queue.policy_lease(config_path), queue.project_execution_lock(store, project),
          queue._queue_file_lock(store.state_dir / f'project-{project}.app-server.lock',
                                 fcntl.LOCK_EX, 'Original endpoint still owns project'),
          queue._queue_file_lock(store.state_dir / f'issue-{number}.publication.lock',
                                 fcntl.LOCK_EX, 'Issue publication already active'),
          store.lock()):
        if config_path is not None:
            queue.current_policy(cfg)
        state = store.load()
        current = state['jobs'].get(key)
        if current != job:
            raise QueueError('Original App Server claim changed after settlement preview')
        recovery_claim(current, cfg, number, digest)
        verify_original_endpoint_gone(store, current)
        # The existing scheduler treats discarded as ineligible. All original
        # result fields survive, and the audited snapshot reconstructs UNKNOWN.
        current['status'] = 'discarded'
        current['unknown_resolution'] = {
            'v': 1, 'original_status': 'unknown', 'reason': RESOLUTION_REASON,
            'snapshot_sha256': sha, 'at': int(time.time()), 'operator_uid': os.getuid(),
        }
        save_state(store, state)
    print(f'RECOVERY #{number}: reservation settled, historical result UNKNOWN')


def verify_recovery_target(api, cfg, repo_id, job):
    repo = api.repository()
    if (not isinstance(repo, dict) or type(repo.get('id')) is not int or repo['id'] != repo_id
            or repo.get('private') is not True or repo.get('archived') is not False
            or repo.get('has_issues') is not True
            or not isinstance(repo.get('full_name'), str)
            or repo['full_name'].casefold() != cfg['repository'].casefold()):
        raise QueueError('Original Queue repository identity differs')
    issue = api.issue(job['number'])
    if not isinstance(issue, dict) or issue.get('state') != 'open':
        raise QueueError('Original Issue must be open')
    queue.require_attachment_repository(api, issue, cfg)
    queue.check_recovery_issue(issue, cfg, job)
    request = queue.remote_item(api, issue, cfg)
    if any(request[key] != job[key] for key in ('digest', 'project', 'mode')):
        raise QueueError('Original Issue request, project or mode differs')
    actor = api.actor_id()
    if type(actor) is not int or actor <= 0:
        raise QueueError('GitHub publisher identity unavailable')
    return actor


def render_recovery_summary(prefix, path):
    def prose(value):
        rendered = queue.handoff.safe_text(value)
        if '/' in rendered:
            raise ValueError()
        return rendered

    try:
        fd = os.open(Path(path).expanduser(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_size > queue.handoff.MAX_REPORT):
                raise ValueError()
            raw = stream.read(queue.handoff.MAX_REPORT + 1)
        if len(raw) > queue.handoff.MAX_REPORT:
            raise ValueError()
        report = json.loads(raw.decode('utf-8'), object_pairs_hook=queue.unique_object)
        if not isinstance(report, dict) or report.keys() != {'summary', 'tests'}:
            raise ValueError()
        summary, tests = report['summary'], report['tests']
        if not all(isinstance(rows, list) and 1 <= len(rows) <= 8 for rows in (summary, tests)):
            raise ValueError()
        lines = [prefix, '', 'Zachráněná práce (ověřeno místním operátorem)', '']
        lines.extend('- ' + prose(line) for line in summary)
        lines.extend(('', 'Výsledky testů', ''))
        for test in tests:
            if (not isinstance(test, dict) or test.keys() != {'name', 'status'}
                    or test['status'] not in ('PASS', 'FAIL', 'BLOCKED', 'NOT RUN')):
                raise ValueError()
            lines.append(f"- {test['status']} — {prose(test['name'])}")
        body = '\n'.join(lines)
        if len(body.encode('utf-8')) > queue.handoff.MAX_HANDOFF:
            raise ValueError()
        return body
    except (QueueError, OSError, ValueError, RecursionError):
        raise QueueError('Recovery report must be private, bounded JSON with safe summary and test entries') from None


def recovery_publication_row(state, key):
    rows = state.get('recovery_publications', {})
    if not isinstance(rows, dict) or (key in rows and not isinstance(rows[key], dict)):
        raise QueueError('Recovery outbox format invalid')
    return rows.get(key)


def recovery_comment_target(comment, url):
    return (isinstance(comment, dict) and isinstance(comment.get('issue_url'), str)
            and comment['issue_url'].casefold() == url.casefold())


def recovery_comment_id(comment, url, actor, body):
    if (recovery_comment_target(comment, url)
            and isinstance(comment.get('user'), dict)
            and type(comment['user'].get('id')) is int and comment['user']['id'] == actor
            and comment.get('body') == body and type(comment.get('id')) is int and comment['id'] > 0):
        return comment['id']
    return None


def scan_recovery_comments(api, number, url, actor, marker, body):
    matches = []
    for row in api.issue_comments(number):
        if (not recovery_comment_target(row, url) or not isinstance(row.get('body'), str)
                or not isinstance(row.get('user'), dict) or type(row['user'].get('id')) is not int):
            raise QueueError('Recovery comment list identity unavailable')
        if row['body'].startswith(marker):
            matches.append(recovery_comment_id(row, url, actor, body))
    if len(matches) == 1 and matches[0] is not None:
        return matches[0], 'remote_confirmed'
    return None, 'conflicting_recovery_comment' if matches else 'delivery_unknown_no_repost'


def publish_recovery_summary(api, store, cfg, number, digest, repo_id, path, *, apply=False):
    key = str(number)
    config_path = cfg.get('_preapproval_config_path')
    with preview_lock(store):
        state = store.load()
        job = state['jobs'].get(key)
        thread, turn = recovery_claim(historical_unknown(job), cfg, number, digest)
        existing = recovery_publication_row(state, key)
    actor = verify_recovery_target(api, cfg, repo_id, job)
    url = f"{queue.API}/repos/{cfg['repository']}/issues/{number}"
    marker = (f"G2C-RECOVERY/1\n\n- Issue: #{number} (ID {job['id']})\n"
              f"- Request SHA256: {digest}\n- Projekt: {job['project']}\n"
              f"- Backend: {queue.app_server.BACKEND}\n- Thread: {thread}\n- Turn: {turn}\n")
    prefix = (f"{marker}- Stav: **UNKNOWN**\n- Diagnostika: {job['app_recovery_diagnostic']}\n\n"
              "K původnímu turnu chybí terminální důkaz. Jde o recovery shrnutí, "
              "nikoli o výsledek DONE ani FAILED.")
    if path is None and not isinstance(existing, dict):
        raise QueueError('A reviewed recovery report file is required for the first preview')
    body = render_recovery_summary(prefix, path) if path is not None else existing.get('body')
    if not isinstance(body, str) or not body.startswith(prefix + '\n\n'):
        raise QueueError('Recovery outbox body differs from the original claim')
    sha = hashlib.sha256(body.encode('utf-8')).hexdigest()
    identity = {'v': 1, 'repository': cfg['repository'], 'repository_id': repo_id,
                'issue_id': job['id'], 'issue_number': number, 'request_sha256': digest,
                'claim': job['app_claim'], 'nonce': job['handoff_nonce'], 'actor_id': actor,
                'thread_id': thread, 'turn_id': turn, 'sha256': sha, 'body': body}

    def phase(row):
        if row is None:
            return None
        if (not isinstance(row, dict) or any(row.get(k) != v for k, v in identity.items())
                or row.get('phase') not in ('posting', 'needs-review', 'rejected', 'published')):
            raise QueueError('Recovery outbox identity or approved comment differs')
        return row['phase']

    def checked_state():
        state = store.load()
        current = state['jobs'].get(key)
        if current != job or recovery_claim(historical_unknown(current), cfg, number, digest) != (thread, turn):
            raise QueueError('Original App Server claim changed after preview')
        return state

    print(f"RECOVERY #{number} {cfg['repository']} (ID {repo_id}) "
          f"state={phase(existing) or 'preview'} SHA256={sha}")
    print('--- EXACT OUTGOING RECOVERY COMMENT ---')
    print(body)
    print('--- END ---', flush=True)
    if not apply:
        return True
    confirm(f'PUBLIKUJI {number} {sha}')

    def save(state, new_phase, diagnostic, comment_id=None):
        state.setdefault('recovery_publications', {})[key] = {
            **identity, 'phase': new_phase, 'diagnostic': diagnostic, 'comment_id': comment_id}
        save_state(store, state)

    with queue.policy_lease(config_path), queue._queue_file_lock(
            store.state_dir / f'issue-{number}.publication.lock',
            fcntl.LOCK_EX, 'Issue publication already active', blocking=True):
        if config_path is not None:
            queue.current_policy(cfg)
        if verify_recovery_target(api, cfg, repo_id, job) != actor:
            raise QueueError('GitHub publisher changed after preview')
        with store.lock():
            delivery = phase(recovery_publication_row(checked_state(), key))
        if delivery == 'published':
            return True

        try:
            comment_id, diagnostic = scan_recovery_comments(api, number, url, actor, marker, body)
        except (QueueError, OSError, ValueError):
            if delivery not in ('posting', 'needs-review'):
                raise
            comment_id, diagnostic = None, 'reconciliation_unavailable'
        if comment_id is None and diagnostic == 'delivery_unknown_no_repost' and delivery in (None, 'rejected'):
            if verify_recovery_target(api, cfg, repo_id, job) != actor:
                raise QueueError('GitHub publisher changed before POST')
            with store.lock():
                state = checked_state()
                save(state, 'posting', 'post_in_flight')
                try:
                    response = api.post_recovery_comment(number, body)
                except PostRejected:
                    save(state, 'rejected', 'github_rejected_post')
                    print(f'RECOVERY #{number}: rejected (github_rejected_post)', file=sys.stderr)
                    return False
                except Exception:
                    response = None
                comment_id = recovery_comment_id(response, url, actor, body)
            if comment_id is not None:
                diagnostic = 'post_acknowledged'
            else:
                try:
                    comment_id, diagnostic = scan_recovery_comments(api, number, url, actor, marker, body)
                except (QueueError, OSError, ValueError):
                    diagnostic = 'reconciliation_unavailable'

        delivery = 'published' if comment_id is not None else 'needs-review'
        with store.lock():
            save(store.load(), delivery, diagnostic, comment_id)
        print(f'RECOVERY #{number}: {delivery} ({diagnostic})')
        return delivery == 'published'


def main(argv=None):
    parser = argparse.ArgumentParser(prog='publish-recovery-summary', description=__doc__)
    parser.add_argument('--config', default=str(queue.default_config_path()))
    parser.add_argument('--repo-root')
    parser.add_argument('number', type=int)
    parser.add_argument('file', nargs='?', help='Reviewed private JSON report')
    parser.add_argument('--expect-digest', required=True)
    parser.add_argument('--expect-repository-id', type=int, help='Numeric GitHub repository ID for publication')
    parser.add_argument('--settle-reservation', action='store_true', help='Verify and administratively release the local reservation')
    parser.add_argument('--apply', action='store_true', help='Require exact local TTY confirmation')
    args = parser.parse_args(argv)
    if args.number <= 0 or not re.fullmatch(r'[0-9a-f]{64}', args.expect_digest):
        raise QueueError('Positive Issue number and the full approved digest are required')
    if args.settle_reservation:
        if args.file is not None or args.expect_repository_id is not None:
            raise QueueError('Settlement takes only a local Issue number and approved digest')
    elif args.expect_repository_id is None or args.expect_repository_id <= 0:
        raise QueueError('Positive numeric repository ID required for publication')
    try:
        cfg = queue.load_config(args.config)
        cfg['_preapproval_config_path'] = str(Path(args.config).expanduser().absolute())
        root = queue.runtime.workspace(cfg, args.repo_root)
        store = queue.Store(root, publication_only=True)
        if args.settle_reservation:
            settle_reservation(store, cfg, args.number, args.expect_digest, apply=args.apply)
            return 0
        api = RecoveryGitHub(queue.read_token(cfg), cfg['repository'])
        return 0 if publish_recovery_summary(
            api, store, cfg, args.number, args.expect_digest,
            args.expect_repository_id, args.file, apply=args.apply) else 2
    except (OSError, ValueError, RecursionError):
        raise QueueError('Recovery configuration, state or GitHub evidence unavailable') from None


if __name__ == '__main__':
    try:
        sys.exit(main())
    except QueueError as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        print('Interrupted', file=sys.stderr)
        sys.exit(130)
