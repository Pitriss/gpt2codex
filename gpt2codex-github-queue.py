#!/usr/bin/env python3
"""Local GitHub Issues inbox for gpt2codex. No remote shell or session injection.

An issue is only a REQUEST. Execution requires digest-bound local approval:
interactive by default, or an explicitly configured per-project preapproval.
Tasks run via a separate non-interactive Codex process.

With the project-screen canary enabled, valid manual and preapproved jobs
prepare a registered project's idle anchor before claim. The Worker reuses a
ready anchor, records an independently verified anchor-only screen, or asks
the current Rust bridge to start one. Recovery archives only a verified dead
predecessor. Busy projects keep their approval and retry on normal polling.

Host smoke (operator only): use an already registered, ready test project
without active Codex or an unresolved Queue claim. Confirm 'screen status
--id PROJECT' reports not_registered with the same registry as the updated
Worker and bridge. Poll a new read-only test Issue, then approve it locally for
project-screen or use the existing project-screen preapproval policy.
Let watch dispatch it without a manual screen start or project-prepare-anchor.
In .log/github-queue/worker-events.jsonl check anchor_prepared before claimed
and one turn_completed. Verify the idle anchor with 'project-ready PROJECT'.

Isolated host socket check from the repository root:
TMPDIR="$PWD/.tmp" python3 -B tests/unit/gpt2codex-project-canary-test.py CanaryTests.test_unix_peer_pid_is_verified
"""
import argparse
import contextlib
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid

sys.dont_write_bytecode = True
import gpt2codex_queue_handoff as handoff
import gpt2codex_queue_dispatch as dispatch
import gpt2codex_queue_patches as patches
import gpt2codex_queue_rules as rules
from gpt2codex_queue_codex import (codex_options, git_check_options, legacy_write_options,
                                   normalize_sandbox, sandbox_allows_mode, sandbox_snapshot)

VERSION = 1
MAX_RESPONSE = 8 * 1024 * 1024
MAX_TASK = 12000
MAX_SUMMARY = 12000
MAX_ISSUES_PAGES = 20
MIN_POLL_INTERVAL = 20
API = "https://api.github.com"
TITLE_PREFIX = "[g2c] "
# Older workers must not mistake a preapproval for an ordinary approval.
# Retain the same dispatcher, but use a distinct durable admission state.
APPROVED_STATES = ('approved', 'approved-screen', 'approved-project-screen', 'preapproved')
FORM_RE = re.compile(
    r"\A### Projekt\s*\n\s*([^\n]+)\s*\n+"
    r"### (?:Rezim|Re\u017eim)\s*\n\s*([^\n]+)\s*\n+"
    r"(?:### (?:Schvaleni|Schv\u00e1len\u00ed)\s*\n\s*(preapproved)\s*\n+)?"
    r"(?:### (?:Prilohy|Přílohy)[ \t]*\n([\s\S]*?)\n)?"
    r"### (?:Zadani|Zad\u00e1n\u00ed)\s*\n([\s\S]*)\Z"
)


class QueueError(Exception):
    pass


class PostRejected(QueueError):
    """GitHub explicitly rejected a write; safe to retry publication only."""


def secure_private_file(path, max_size=64 * 1024):
    path = Path(path).expanduser()
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise QueueError(f"Private file ownership/mode invalid: {path.name}")
    if st.st_size > max_size:
        raise QueueError("Private file unexpectedly large")
    return path


def private_dir(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise QueueError(f"Private directory ownership/mode invalid: {path.name}")
    return path


def secure_project_dir(value):
    p = Path(value).expanduser()
    if not p.is_absolute() or not p.is_dir():
        raise QueueError("Configured project root missing or relative")
    return str(p.resolve(strict=True))


def default_config_path():
    # Keep queue credentials in their own private directory; do not chmod
    # the pre-existing ~/.config/gpt2codex directory used by other software.
    return Path.home() / ".config/gpt2codex/github-queue/config.json"


def config_default(repo):
    base = str(Path.home() / "TEMP/mycode")
    return {
        "version": VERSION,
        "repository": repo,
        "worker_hostname": socket.gethostname(),
        "execution_backend": "exec",
        "allowed_authors": ["Pitriss"],
        "token_file": str(Path.home() / ".config/gpt2codex/github-queue.token"),
        "codex_bin": str(Path.home() / ".local/bin/codex"),
        "project_roots": {name: f"{base}/{name}" for name in (
            "gpt2codex", "kencoder", "k2-smb", "m365-tui", "reddit2tg"
        )},
    }


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise QueueError('Duplicate local config key')
        result[key] = value
    return result


def decode_config(raw):
    try:
        cfg = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_object)
    except (ValueError, UnicodeError):
        raise QueueError('Invalid local config JSON') from None
    if type(cfg) is not dict or cfg.get("version") != VERSION:
        raise QueueError("Config version invalid")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", cfg.get("repository", "")):
        raise QueueError("Repository format invalid")
    if cfg.get("worker_hostname") != socket.gethostname():
        raise QueueError("Worker hostname mismatch; this machine is not authorized")
    authors = cfg.get("allowed_authors")
    if not isinstance(authors, list) or not authors or any(not isinstance(x, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,39}", x) for x in authors):
        raise QueueError("allowed_authors invalid")
    roots = cfg.get("project_roots")
    if not isinstance(roots, dict) or not roots or any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name) or not isinstance(root, str) or not Path(root).is_absolute() for name, root in roots.items()):
        raise QueueError("project_roots invalid")
    bin_path = cfg.get("codex_bin")
    if not isinstance(bin_path, str) or not Path(bin_path).is_absolute():
        raise QueueError("codex_bin must be an absolute path")
    if not isinstance(cfg.get("token_file"), str) or not Path(cfg["token_file"]).expanduser().is_absolute():
        raise QueueError("token_file must be an absolute path")
    for key in ('bridge_cli', 'registry_config'):
        if key in cfg and (not isinstance(cfg[key], str) or not Path(cfg[key]).is_absolute()):
            raise QueueError(f'{key} must be an absolute path')
    execution_backend(cfg)
    if 'project_screen_canary' in cfg and type(cfg['project_screen_canary']) is not bool:
        raise QueueError('project_screen_canary must be boolean')
    if 'project_parallel_canary' in cfg and type(cfg['project_parallel_canary']) is not bool:
        raise QueueError('project_parallel_canary must be boolean')
    if cfg.get('project_parallel_canary') is True and cfg.get('project_screen_canary') is not True:
        raise QueueError('Parallel canary requires project_screen_canary=true')
    parallel_capacity(cfg)
    if '_preapproval_config_path' in cfg:
        raise QueueError('Reserved runtime config key')
    validate_preapproved_projects(cfg)
    opt_in = cfg.get('patch_attachments_projects', {})
    if (type(opt_in) is not dict or
            any(project not in roots or type(enabled) is not bool for project, enabled in opt_in.items())):
        raise QueueError('Invalid patch_attachments_projects policy')
    return cfg


def load_config(filename):
    return decode_config(secure_private_file(filename).read_bytes())


POLICY_KEYS = {'preapproved_projects', 'patch_attachments_projects', '_preapproval_config_path'}


def current_policy(cfg):
    path = cfg.get('_preapproval_config_path')
    current = load_config(path) if path is not None else cfg
    if ({k: v for k, v in current.items() if k not in POLICY_KEYS}
            != {k: v for k, v in cfg.items() if k not in POLICY_KEYS}):
        raise QueueError('Static queue configuration changed; reload the Worker')
    return current


def require_patch_permission(cfg, item):
    if item['mode'] != 'workspace-write':
        raise QueueError('Patch attachments require workspace-write')
    current = current_policy(cfg)
    if current.get('patch_attachments_projects', {}).get(item['project']) is not True:
        raise QueueError('Patch attachments disabled for this project')


@contextlib.contextmanager
def policy_lease(filename, *, exclusive=False):
    if filename is None:
        yield
        return
    parent = Path(filename).expanduser().parent
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield fd
    finally:
        os.close(fd)


class PermissionConflict(QueueError):
    pass


class PermissionRecoveryRequired(QueueError):
    pass


def exchange_policy_files(first, second):
    # Keep the displaced inode available for revision verification and
    # rollback, including when an editor does not take the Queue lock.
    import ctypes

    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    if rename(-100, os.fsencode(first), -100, os.fsencode(second), 2) != 0:  # AT_FDCWD, RENAME_EXCHANGE
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def project_permission_settings(filename, project, setting=None, revision=None):
    return permission_settings(filename, project, setting, revision, patch_only=False)


def patch_permission_settings(filename, project, setting=None, revision=None):
    return permission_settings(filename, project, setting, revision, patch_only=True)


def permission_settings(filename, project, setting, revision, *, patch_only):
    from gpt2codex_queue_project import registry_config, registered_metadata

    path = Path(filename).expanduser()
    with policy_lease(path, exclusive=setting is not None) as directory:
        def identity(info):
            return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
                    info.st_mtime_ns, info.st_size)

        def snapshot(source):
            with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
                before = os.fstat(stream.fileno())
                if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                        or before.st_mode & 0o077 or before.st_size > 65536):
                    raise QueueError('Invalid private queue config')
                raw = stream.read(65537)
                after = os.fstat(stream.fileno())
                if (identity(before) != identity(after) or before.st_ctime_ns != after.st_ctime_ns
                        or len(raw) > 65536):
                    raise PermissionConflict('Queue config changed while reading')
                return raw, before

        raw, before = snapshot(path)
        cfg = decode_config(raw)
        stamp = hashlib.sha256(raw).hexdigest()
        if project not in cfg['project_roots']:
            raise QueueError('Project is outside the queue allowlist')
        stored = cfg.get('preapproved_projects', {}).get(project, {})
        preapproval = stored.get('enabled', False)
        patch = cfg.get('patch_attachments_projects', {}).get(project, False)
        sandbox = normalize_sandbox(stored.get('sandbox', {}))
        if setting is not None:
            if revision != stamp:
                raise PermissionConflict('Queue config changed; reload project permissions')
            if patch_only:
                wanted_patch = setting
                wanted_preapproval, wanted_sandbox = preapproval, sandbox
            else:
                if (type(setting) is not dict or set(setting) != {'preapproval', 'patch', 'sandbox'}
                        or type(setting['preapproval']) is not bool or type(setting['patch']) is not bool):
                    raise QueueError('Invalid project permissions')
                wanted_preapproval, wanted_patch = setting['preapproval'], setting['patch']
                try:
                    wanted_sandbox = normalize_sandbox(setting['sandbox'])
                except (ValueError, TypeError, UnicodeError) as exc:
                    raise QueueError(str(exc)) from None
                if (wanted_preapproval, wanted_patch, wanted_sandbox) == (preapproval, patch, sandbox):
                    return {'preapproval': preapproval, 'patch': patch, 'sandbox': sandbox, 'revision': stamp}
            if ((wanted_patch and (patch_only or not patch))
                    or (wanted_preapproval and not preapproval)):
                cli = cfg.get('bridge_cli') or shutil.which('gpt2codex')
                if not cli:
                    raise QueueError('Rust bridge CLI unavailable')
                try:
                    registered_metadata(cli, registry_config(cfg), project, cfg['project_roots'][project])
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                    raise QueueError('Project is not registered at the allowlisted root') from None
            if wanted_patch != patch or patch_only:
                cfg.setdefault('patch_attachments_projects', {})[project] = wanted_patch
            if wanted_preapproval != preapproval or wanted_sandbox != sandbox:
                updated = {**stored, 'enabled': wanted_preapproval}
                if wanted_sandbox != sandbox:
                    updated['sandbox'] = wanted_sandbox
                cfg.setdefault('preapproved_projects', {})[project] = updated
            replacement = (json.dumps(cfg, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
            if len(replacement) > 65536:
                raise QueueError('Updated queue config would exceed its size limit')
            decode_config(replacement)
            fd, staged = tempfile.mkstemp(dir=path.parent, prefix='.queue-config-')
            keep_staged = False
            try:
                with os.fdopen(fd, 'wb') as stream:
                    if os.fstat(stream.fileno()).st_gid != before.st_gid:
                        os.fchown(stream.fileno(), -1, before.st_gid)
                    os.fchmod(stream.fileno(), stat.S_IMODE(before.st_mode))
                    stream.write(replacement)
                    stream.flush()
                    os.fsync(stream.fileno())
                    staged_info = os.fstat(stream.fileno())
                latest, info = snapshot(path)
                if (latest != raw or identity(info) != identity(before)
                        or info.st_ctime_ns != before.st_ctime_ns):
                    raise PermissionConflict('Queue config changed while saving')
                exchange_policy_files(staged, path)
                try:
                    try:
                        displaced, info = snapshot(staged)
                    except (OSError, QueueError):
                        raise PermissionConflict('Queue config changed while saving') from None
                    # Linux can update ctime during exchange. Compare the
                    # remaining metadata and the complete displaced content.
                    if displaced != raw or identity(info) != identity(before):
                        raise PermissionConflict('Queue config changed while saving')
                    os.fsync(directory)
                except (OSError, PermissionConflict):
                    try:
                        if identity(path.lstat()) != identity(staged_info):
                            raise PermissionConflict('Queue config edited during rollback')
                        exchange_policy_files(staged, path)
                        if identity(Path(staged).lstat()) != identity(staged_info):
                            raise PermissionConflict('Queue config edited during rollback')
                        os.fsync(directory)
                    except (OSError, PermissionConflict):
                        keep_staged = True
                        raise PermissionRecoveryRequired(
                            'Queue config changed or storage failed during rollback; inspect the private staged copy'
                        ) from None
                    raise
            finally:
                if not keep_staged:
                    Path(staged).unlink(missing_ok=True)
            stamp = hashlib.sha256(replacement).hexdigest()
            preapproval, patch, sandbox = wanted_preapproval, wanted_patch, wanted_sandbox
        if patch_only:
            return {'enabled': patch, 'revision': stamp}
        return {'preapproval': preapproval, 'patch': patch, 'sandbox': sandbox, 'revision': stamp}



def validate_preapproved_projects(cfg):
    projects = cfg.get('preapproved_projects', {})
    if type(projects) is not dict:
        raise QueueError('preapproved_projects must be an object')
    for project, policy in projects.items():
        if (project not in cfg['project_roots'] or type(policy) is not dict
                or set(policy) - {'enabled', 'sandbox'} or type(policy.get('enabled')) is not bool):
            raise QueueError('Invalid project preapproval policy')
        try:
            normalize_sandbox(policy.get('sandbox', {}))
        except (ValueError, TypeError, UnicodeError) as exc:
            raise QueueError(f'Invalid sandbox policy for {project}: {exc}') from None


def managed_storage(cfg, item, root):
    from gpt2codex_queue_project import workspace_binding

    try:
        return workspace_binding(cfg, item['project'], root)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise QueueError(f'Managed Queue storage validation failed: {exc}') from None


def preapproval_snapshot(cfg, item, *, report_storage_error=False):
    """Only the local, current policy may grant preapproval. Never trust task text."""
    if item.get('preapproved_requested') is not True:
        return None
    try:
        path = cfg.get('_preapproval_config_path')
        current = current_policy(cfg)
        if 'patch_refs' in item:
            require_patch_permission(cfg, item)
            if (not item.get('patches') or item.get('patch_block')
                    or not all(ref['expected_sha256'] for ref in item['patch_refs'])):
                return None
        validate_preapproved_projects(current)
        project = item['project']
        policy = current.get('preapproved_projects', {}).get(project, {})
        if policy.get('enabled') is not True:
            return None
        if (item['author'].casefold() not in {a.casefold() for a in current['allowed_authors']}
                or item['mode'] not in ('read-only', 'workspace-write')):
            return None
        protected = [str(Path.home() / '.local/state/gpt2codex/github-queue')]
        if path is not None:
            protected.append(str(path))
        else:
            protected.append(str(default_config_path()))
        if 'token_file' in current:
            protected.append(str(Path(current['token_file']).expanduser()))
        # Do not let an additional writable grant modify the local policy or
        # native user rules. This affects model tool access, not Unix modes.
        codex_home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
        if not codex_home.is_absolute():
            return None
        protected.extend(str(codex_home / name) for name in ('config.toml', 'rules', 'auth.json'))
        sandbox = sandbox_snapshot(policy.get('sandbox', {}), protected)
        if not sandbox_allows_mode(sandbox, item['mode']):
            return None
        root = secure_project_dir(current['project_roots'][project])
        snapshot = {'project': project, 'root': root,
                    'id': item['id'], 'digest': item['digest'], 'mode': item['mode'],
                    'backend': execution_backend(current), 'worker_host': current['worker_hostname'],
                    'codex_bin': current['codex_bin'], 'sandbox': sandbox}
    except (QueueError, OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError):
        # Missing, invalid or changed local configuration never authorizes a task.
        return None
    if item['mode'] == 'workspace-write':
        try:
            snapshot['workspace_binding'] = managed_storage(current, item, root)
        except QueueError as exc:
            if report_storage_error:
                print(f"BLOCKED #{item['number']}: {exc}", file=sys.stderr)
            return None
    return snapshot


def preapproval_matches(cfg, job, *, report_storage_error=False):
    if job.get('status') != 'preapproved':
        return 'preapproval' not in job
    snapshot = preapproval_snapshot(cfg, job, report_storage_error=report_storage_error)
    return (snapshot is not None and job.get('preapproval') == snapshot
            and job.get('backend') == snapshot['backend']
            and job.get('worker_host') == snapshot['worker_host'])


def revoke_preapproval(job):
    job['status'] = 'pending'
    for key in ('preapproval', 'workspace_binding', 'backend', 'worker_host', 'block'):
        job.pop(key, None)


def parallel_capacity(cfg):
    value = cfg.get('project_parallel_capacity', 2)
    if type(value) is not int or not 1 <= value <= 4:
        raise QueueError('project_parallel_capacity must be integer 1..4')
    return value


def parallel_enabled(cfg):
    return cfg.get('project_parallel_canary') is True


def execution_backend(cfg):
    value = cfg.get("execution_backend", "exec")
    if value not in ("exec", "screen", "project-screen"):
        raise QueueError("execution_backend must be exec, screen or project-screen")
    return value


def require_runnable_backend(backend, cfg=None):
    if backend == "project-screen":
        # Deliberate local canary: requires an extra explicit private setting,
        # a registered project and a verified non-Codex anchor.
        # This is NOT the still-disabled Rust production supervisor.
        if cfg is None or cfg.get("project_screen_canary") is not True:
            raise QueueError("project-screen canary not enabled in private config")
        if not Path('/usr/bin/screen').is_file():
            raise QueueError("GNU screen unavailable for project canary")
    elif backend not in ("exec", "screen"):
        raise QueueError("Unknown execution backend")
    try:
        dispatch.require_legacy_launch_allowed()
    except dispatch.DispatchError as exc:
        raise QueueError(str(exc)) from None


def approved_backend(job):
    """Use the approval's backend, never the worker's current default.

    Missing backend is supported only for legacy approvals. An explicit
    backend must agree with the status that was approved; no conversion.
    """
    status = job.get("status")
    if status == 'preapproved':
        backend = job.get('backend')
        if backend not in ('exec', 'screen', 'project-screen'):
            raise QueueError('Preapproval backend missing or invalid')
        return backend
    state_to_backend = {"approved": "exec", "approved-screen": "screen",
                        "approved-project-screen": "project-screen"}
    if status not in state_to_backend:
        raise QueueError("Job is not approved")
    backend = job.get("backend", state_to_backend[status])
    if backend != state_to_backend[status]:
        raise QueueError("Approval backend/status mismatch")
    return backend


def is_project_approval(job):
    return (job.get('status') == 'approved-project-screen'
            or (job.get('status') == 'preapproved' and job.get('backend') == 'project-screen'))


def read_token(cfg):
    with secure_private_file(cfg["token_file"]).open(encoding="utf-8") as f:
        token = f.read().strip()
    if not re.fullmatch(r"(?:github_pat_|ghp_|ghu_|ghs_)[A-Za-z0-9_]+", token):
        raise QueueError("GitHub token format invalid")
    return token


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHub:
    def __init__(self, token, repo):
        self.token, self.repo = token, repo

    def request(self, method, path, payload=None, *, patch_kind=None):
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "X-GitHub-Api-Version": "2026-03-10" if patch_kind == "artifact" else "2022-11-28",
            "User-Agent": "gpt2codex-github-queue/1",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(API + path, data=data, headers=headers, method=method)
        try:
            if patch_kind:
                open_response = urllib.request.build_opener(NoRedirect()).open
                limit = patches.MAX_SOURCE_RESPONSE
            else:
                open_response = urllib.request.urlopen
                limit = MAX_RESPONSE
            with open_response(req, timeout=20) as res:
                raw = res.read(limit + 1)
                if len(raw) > limit:
                    raise QueueError("GitHub response too large")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            if patch_kind:
                hint = ('; Issue Artifacts preview may be unavailable' if patch_kind == 'artifact'
                        and exc.code in (404, 410, 503) else '')
                raise QueueError(f'GitHub patch source unavailable (HTTP {exc.code}){hint}') from None
            if method == "POST" and exc.code in (400, 401, 403, 404, 405, 410, 422, 429):
                raise PostRejected(f"GitHub rejected POST: HTTP {exc.code}") from None
            raise QueueError(f"GitHub HTTP {exc.code}; check repo access/token permissions") from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise QueueError("GitHub response unavailable; write outcome may be unknown") from None

    def validate_repo(self):
        value = self.request("GET", f"/repos/{self.repo}")
        if (not isinstance(value, dict) or value.get("private") is not True
                or value.get("archived") is not False or value.get("has_issues") is not True
                or str(value.get("full_name", "")).casefold() != self.repo.casefold()):
            raise QueueError("Queue repository MUST be private, active, and have Issues enabled")

    def issues(self):
        for page in range(1, MAX_ISSUES_PAGES + 1):
            q = urllib.parse.urlencode({"state": "open", "sort": "created", "direction": "desc", "per_page": 100, "page": page})
            values = self.request("GET", f"/repos/{self.repo}/issues?{q}")
            for value in values:
                if "pull_request" not in value:
                    yield value
            if len(values) < 100:
                return
        raise QueueError("Issue scan pagination cap reached; refuse partial scan")

    def issue(self, number):
        return self.request("GET", f"/repos/{self.repo}/issues/{number}")

    def patch_source(self, issue, kind, number):
        if kind == 'artifact':
            path = f'/issues/{issue}/artifacts/{number}?per_page=1'
        elif kind == 'comment':
            path = f'/issues/comments/{number}'
        else:
            raise QueueError('Unknown GitHub patch source')
        return self.request('GET', f'/repos/{self.repo}{path}', patch_kind=kind)

    def comment(self, number, body):
        self.request("POST", f"/repos/{self.repo}/issues/{number}/comments", {"body": body})

    def actor_id(self):
        value = self.request("GET", "/user")
        if not isinstance(value, dict) or type(value.get("id")) is not int:
            raise QueueError("GitHub publisher identity unavailable")
        return value["id"]

    def issue_comments(self, number):
        for page in range(1, MAX_ISSUES_PAGES + 1):
            values = self.request("GET", f"/repos/{self.repo}/issues/{number}/comments?per_page=100&page={page}")
            if not isinstance(values, list):
                raise QueueError("GitHub comments invalid")
            yield from values
            if len(values) < 100:
                return
        raise QueueError("Comment pagination cap reached; refuse partial reconciliation")

    def close(self, number):
        self.request("PATCH", f"/repos/{self.repo}/issues/{number}", {"state": "closed"})


def parse_issue(issue, cfg):
    if not isinstance(issue, dict) or "pull_request" in issue:
        return None
    if issue.get("state") != "open" or not str(issue.get("title", "")).startswith(TITLE_PREFIX):
        return None
    author = issue.get("user")
    login = author.get("login") if isinstance(author, dict) else None
    if not isinstance(login, str) or login.casefold() not in {x.casefold() for x in cfg["allowed_authors"]}:
        return None
    text = issue.get("body")
    try:
        if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_TASK + 1024:
            return None
    except UnicodeError:
        return None
    match = FORM_RE.fullmatch(text.strip() + "\n")
    if not match:
        return None
    project, mode, approval, manifest, task = match.groups()
    project, mode, task = project.strip(), mode.strip(), task.strip()
    if project not in cfg["project_roots"] or mode not in ("read-only", "workspace-write"):
        return None
    if not task or task == "No response" or len(task.encode("utf-8")) > MAX_TASK or "\0" in task:
        return None
    number, issue_id = issue.get("number"), issue.get("id")
    if type(number) is not int or number <= 0 or type(issue_id) is not int or issue_id <= 0:
        return None
    canonical = json.dumps({"issue_id": issue_id, "number": number,
                             "author": login, "title": issue["title"],
                             "body": text, "repository": cfg["repository"]},
                           sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    item = {"number": number, "id": issue_id, "title": issue["title"],
            "author": login, "project": project, "mode": mode,
            "task": task, "digest": digest}
    if approval == 'preapproved':
        item['preapproved_requested'] = True
    if manifest is not None:
        try:
            item['patch_refs'] = patches.parse_manifest(manifest.strip('\r\n'))
        except patches.PatchError as exc:
            item['patch_refs'] = []
            item['patch_block'] = str(exc)
    return item


def remote_item(api, issue, cfg, *, keep_blocked=False):
    item = parse_issue(issue, cfg)
    if not item or 'patch_refs' not in item:
        return item
    try:
        if 'patch_block' in item:
            raise QueueError(item['patch_block'])
        require_patch_permission(cfg, item)
        if (getattr(api, 'repo', cfg['repository']).casefold() != cfg['repository'].casefold()
                or str(issue.get('repository_url', '')).casefold() !=
                f"{API}/repos/{cfg['repository']}".casefold()):
            raise QueueError('Attachment issue is outside the configured queue repository')
        binding = patches.storage_binding(cfg, item)
        metadata, payloads = [], []
        for ref in item['patch_refs']:
            require_patch_permission(cfg, item)
            patch, data = patches.fetch(api, cfg, item, ref)
            if any(known['name'].casefold() == patch['name'].casefold() for known in metadata):
                raise QueueError('Duplicate patch filename')
            metadata.append(patch)
            payloads.append(data)
        require_patch_permission(cfg, item)
        item['patches'] = metadata
        item['_patch_payloads'] = payloads
        item['_patch_binding'] = binding
        item['digest'] = hashlib.sha256(json.dumps(
            [item['digest'], binding, metadata], sort_keys=True, separators=(',', ':')
        ).encode('utf-8')).hexdigest()
    except (QueueError, patches.PatchError, OSError, RuntimeError, ValueError,
            subprocess.SubprocessError) as exc:
        reason = str(exc) if isinstance(exc, (QueueError, patches.PatchError)) else 'Patch workspace or configuration unavailable'
        if not keep_blocked:
            raise QueueError(reason) from None
        item['patch_block'] = reason
    return item


EVENT_NAMES = frozenset(("poll", "approved", "claimed", "screen_started",
                         "turn_started", "turn_completed", "handoff_published",
                         "failed", "worker_started", "poll_failed", "blocked", "unknown",
                         "launch_started", "anchor_prepared", "anchor_recovered"))
EVENT_MAX_BYTES = 1024 * 1024


def worker_event(store, event, number=None, backend=None, mode=None):
    """Best-effort, allowlisted operational metadata; never exception/payload text.

    One bounded backup and an atomic compact snapshot, serialized across CLI and
    worker threads/processes. Monitoring failure never changes job authorization.
    """
    if event not in EVENT_NAMES:
        return
    try:
        now = int(time.time())
        row = {"v": 1, "ts": now, "event": event}
        if type(number) is int and number > 0:
            row["issue"] = number
        if backend in ("exec", "screen", "project-screen"):
            row["backend"] = backend
        if mode in ("read-only", "workspace-write"):
            row["mode"] = mode
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(store.log_dir / "events.lock", flags, 0o600), "r+") as lock:
            st = os.fstat(lock.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise QueueError("Monitor lock invalid")
            fcntl.flock(lock, fcntl.LOCK_EX)
            snapshot = store.log_dir / "worker-monitor.json"
            view = {"v": 1, "active": {}}
            if snapshot.exists():
                secure_private_file(snapshot)
                view = json.loads(snapshot.read_text())
                if view.get("v") != 1 or not isinstance(view.get("active"), dict):
                    view = {"v": 1, "active": {}}
            if event == "worker_started":
                # Atomic queue state is the authority after a worker restart.
                # Never replay unresolved claims; surface them for operator review.
                view["active"] = {}
                for job in store.load()["jobs"].values():
                    if job.get("status") in ("running", "unknown"):
                        n = job.get("number")
                        if type(n) is int and n > 0:
                            view["active"][str(n)] = {"issue": n, "event": "unknown",
                                **{k: job[k] for k in ("backend", "mode")
                                   if job.get(k) in ("exec", "screen", "project-screen", "read-only", "workspace-write")}}
            view["updated_at"] = now
            if event in ("poll", "worker_started", "poll_failed"):
                view["host"] = socket.gethostname()[:128]
                view["backend"] = row.get("backend", "unknown")
                if event == "poll":
                    view["last_poll"] = now
                view["poll_error"] = event == "poll_failed"
            key = str(number)
            if event in ("claimed", "screen_started", "turn_started", "unknown", "launch_started") and "issue" in row:
                view["active"][key] = {k: v for k, v in row.items() if k in ("issue", "backend", "mode", "event")}
            elif event in ("turn_completed", "failed"):
                view["active"].pop(key, None)
            data = (json.dumps(row, separators=(",", ":")) + "\n").encode()
            path = store.log_dir / "worker-events.jsonl"
            if path.exists():
                secure_private_file(path, EVENT_MAX_BYTES + 1024)
                if path.stat().st_size + len(data) > EVENT_MAX_BYTES:
                    os.replace(path, store.log_dir / "worker-events.jsonl.1")
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND |
                                  getattr(os, "O_NOFOLLOW", 0), 0o600), "ab") as log:
                log.write(data)
            temp = store.log_dir / "worker-monitor.json.new"
            with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC |
                                  getattr(os, "O_NOFOLLOW", 0), 0o600), "w") as output:
                json.dump(view, output, separators=(",", ":"))
            os.replace(temp, snapshot)
    except (OSError, ValueError, TypeError, AttributeError, QueueError):
        # Fixed warning only: no paths, token material or remote error bodies.
        print("WORKER_MONITOR_UNAVAILABLE", file=sys.stderr, flush=True)


class Store:
    def __init__(self, repo_root):
        self.tmp_dir = private_dir(repo_root / ".tmp" / "github-queue")
        self.log_dir = private_dir(repo_root / ".log" / "github-queue")
        # Use one durable store for the local CLI and the systemd worker.
        # Codex shells may override XDG_STATE_HOME to a temporary sandbox;
        # honoring that override would split approval/idempotency state.
        self.state_dir = private_dir(Path.home() / ".local/state" / "gpt2codex" / "github-queue")
        self.file = self.state_dir / "state.json"
        self.lockfile = self.state_dir / "state.lock"

    @contextlib.contextmanager
    def lock(self):
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.lockfile, flags, 0o600)
        try:
            with os.fdopen(fd, "r+") as lock_file:
                st = os.fstat(lock_file.fileno())
                if st.st_uid != os.getuid() or st.st_mode & 0o077:
                    raise QueueError("State lock ownership/mode invalid")
                fcntl.flock(lock_file, fcntl.LOCK_EX)
                yield
        finally:
            pass

    def load(self):
        if not self.file.exists():
            return {"version": 1, "jobs": {}}
        secure_private_file(self.file, max_size=MAX_RESPONSE)
        with self.file.open(encoding="utf-8") as f:
            obj = json.load(f)
        if obj.get("version") != 1 or not isinstance(obj.get("jobs"), dict):
            raise QueueError("State format invalid")
        return obj

    def save(self, obj):
        data = json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True).encode("utf-8") + b"\n"
        temp = self.state_dir / f".state.{os.getpid()}.{time.monotonic_ns()}"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, self.file)
            dfd = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        finally:
            if temp.exists():
                temp.unlink()


def compact(item):
    result = {k: item[k] for k in ("number", "id", "title", "author", "project", "mode", "digest")}
    if item.get('preapproved_requested') is True:
        result['preapproved_requested'] = True
    for key in ('patch_refs', 'patches', 'patch_block'):
        if key in item:
            result[key] = item[key]
    return result


def scan(api, store, cfg):
    api.validate_repo()
    items = []
    for issue in api.issues():
        item = remote_item(api, issue, cfg, keep_blocked=True)
        if item:
            items.append(compact(item))
    added = []
    automatic = {}
    revoked = []
    with store.lock():
        state = store.load()
        for item in items:
            key = str(item["number"])
            old = state["jobs"].get(key)
            if old and old["id"] != item["id"]:
                raise QueueError("Issue number identity changed")
            if not old:
                job = {**item, "status": "pending"}
                snapshot = preapproval_snapshot(cfg, item, report_storage_error=True)
                if snapshot is not None:
                    backend = snapshot['backend']
                    try:
                        require_runnable_backend(backend, cfg)
                    except QueueError:
                        snapshot = None
                if snapshot is not None:
                    job.update(preapproval=snapshot, backend=backend,
                               worker_host=snapshot['worker_host'], status='preapproved')
                    automatic[key] = (backend, item['mode'])
                state["jobs"][key] = job
                added.append(key)
            elif old['status'] == 'pending' and ('patch_refs' in item or 'patch_refs' in old):
                state['jobs'][key] = {**item, 'status': 'pending'}
            elif old['status'] in APPROVED_STATES and 'patch_block' in item:
                old['patch_block'] = item['patch_block']
                if item['patch_block'] == 'Patch attachments disabled for this project':
                    state['jobs'][key] = {**item, 'status': 'pending'}
            elif old["digest"] != item["digest"]:
                if old["status"] == "pending":
                    state["jobs"][key] = {**item, "status": "pending"}
                elif old["status"] in APPROVED_STATES or (
                        old['status'] == 'running' and 'patch_refs' not in old and 'patch_refs' not in item):
                    old["status"] = "stale"
            elif old['status'] in APPROVED_STATES:
                old.pop('patch_block', None)
        # An opt-out never stops running jobs or silently reauthorizes pending
        # jobs. Revoked or previously ingested requests need manual approval.
        for key, job in state['jobs'].items():
            if (job.get('status') in APPROVED_STATES
                    and not preapproval_matches(cfg, job, report_storage_error=True)):
                revoke_preapproval(job)
                automatic.pop(key, None)
                revoked.append(key)
        store.save(state)
    for key in added:
        if key in automatic:
            backend, mode = automatic[key]
            worker_event(store, 'approved', int(key), backend, mode)
            print(f"NEW #{key} (PREAPPROVED)")
        else:
            print(f"NEW #{key} (local approval required)")
    for key in revoked:
        print(f"PREAPPROVAL_REVOKED #{key}; local approval required")
    return added


def gui_list(store):
    """Complete untruncated local issue metadata; no token/network needed."""
    with store.lock():
        jobs = store.load()['jobs'].values()
        data = []
        for job in jobs:
            row = {k: job.get(k) for k in ('number', 'status', 'project', 'mode', 'digest', 'title')}
            if 'preapproval' in job:
                row['approval_origin'] = 'preapproved'
            if job.get('preapproved_requested') is True:
                row['preapproved_requested'] = True
            if job.get('status') == 'preapproved':
                row['display_status'] = {'exec': 'approved', 'screen': 'approved-screen',
                                         'project-screen': 'approved-project-screen'}.get(job.get('backend'), 'blocked')
            block = job.get('block')
            if is_project_approval(job) and isinstance(block, dict):
                row['display_status'] = 'blocked'
                row['block'] = {k: block.get(k) for k in ('code', 'message', 'at')}
            if job.get('status') in ('running', 'unknown'):
                row['review_state'] = 'claimed_unverified'
            data.append(row)
    print(json.dumps(sorted(data, key=lambda j: j['number']), ensure_ascii=False))


def gui_activity(store, cfg):
    """Read-only, network-free activity for the visible GUI project tabs.

    The stored queue status is admission metadata, not proof that Codex is
    alive. The separate runtime_verified flag represents only verified screen
    server/window presence. Never expose raw event payloads or prompt files.
    """
    import gpt2codex_queue_screen as slots
    with store.lock():
        active = [dict(job) for job in store.load()['jobs'].values()
                  if job.get('status') == 'running']
    rows = []
    for job in sorted(active, key=lambda j: j['number']):
        number, project = job.get('number'), job.get('project')
        if type(number) is not int or number <= 0 or project not in cfg['project_roots']:
            continue
        row = {'number': number, 'project': project, 'title': job.get('title', ''),
               'queue_status': 'running', 'backend': job.get('backend', 'exec'),
               'phase': 'claim_pending', 'runtime_verified': False,
               'turns_started': 0, 'turns_completed': 0, 'events': []}
        slot_name = job.get('screen_slot')
        if slot_name:
            try:
                slot = slots.find_slot(store.log_dir.parent.parent, slot_name)
                spec = slots.read(slot / 'spec.json')
                if (spec.get('number') != number or spec.get('project') != project
                        or spec.get('digest') != job.get('digest')
                        or spec.get('backend', 'screen') != row['backend']):
                    raise RuntimeError('Queue slot identity mismatch')
                phase = slots.read(slot / 'phase.json')
                row['phase'] = phase.get('phase', 'unverified')
                row['turns_started'] = phase.get('turns_started', 0)
                row['turns_completed'] = phase.get('turns_completed', 0)
                row['runtime_verified'] = slots.runtime_verified(slot, spec)
                row['events'] = slots.recent_activity(slot)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                row['phase'] = 'unverified'
        rows.append(row)
    print(json.dumps(rows, ensure_ascii=False))


def show_jobs(store, active_only=False):
    with store.lock():
        values = list(store.load()["jobs"].values())
    if active_only:
        terminal = {"done", "failed", "rejected", "discarded"}
        values = [job for job in values if job["status"] not in terminal]
    for job in sorted(values, key=lambda a: a["number"]):
        status = ('blocked' if is_project_approval(job)
                  and isinstance(job.get('block'), dict) else job['status'])
        origin = ' [PREAPPROVED]' if 'preapproval' in job else ''
        print(f'#{job["number"]} {status:9} {job["project"]:14} '
              f'{job["mode"]:15} {job["digest"][:12]} {job["title"][:70]}{origin}')
    if not values:
        print("No active/pending queue requests" if active_only else "No accepted queue requests")


def validated_remote(api, store, cfg, number, allowed_states):
    issue = api.issue(number)
    if not isinstance(issue, dict) or issue.get('number') != number:
        raise QueueError('Remote issue number mismatch')
    item = remote_item(api, issue, cfg)
    if not item:
        raise QueueError("Remote issue invalid, closed, or untrusted")
    with store.lock():
        job = store.load()["jobs"].get(str(number))
    if not job or job["status"] not in allowed_states:
        raise QueueError("Issue not in expected local state")
    if job["id"] != item["id"] or job["digest"] != item["digest"]:
        raise QueueError("Issue edited after ingestion; stop and re-scan")
    return item


def show_item(item):
    print(f'Issue:   #{item["number"]} {item["title"]}')
    print(f'Author:  {item["author"]}')
    print(f'Project: {item["project"]}')
    print(f'Mode:    {item["mode"]}')
    print(f'SHA256:  {item["digest"]}')
    for attachment in item.get('patches', []):
        print(f'Patch:   {attachment["name"]} SHA256={attachment["sha256"]}')
    print("--- TASK BEGIN ---")
    print(item["task"])
    print("--- TASK END ---")


def workspace_for_approval(cfg, item):
    if item['mode'] == 'workspace-write':
        root = secure_project_dir(cfg['project_roots'][item['project']])
        return managed_storage(cfg, item, root)
    return None


def approve(api, store, cfg, number, prefix, backend=None):
    backend = execution_backend(cfg) if backend is None else backend
    require_runnable_backend(backend, cfg)
    item = validated_remote(api, store, cfg, number, ("pending",))
    if len(prefix) < 12 or not item["digest"].startswith(prefix.lower()):
        raise QueueError("Digest mismatch: use first 12+ characters shown by show")
    if not sys.stdin.isatty():
        raise QueueError("Approval requires a local interactive terminal")
    binding = workspace_for_approval(cfg, item)
    show_item(item)
    if backend == "screen":
        print("Backend: screen (NEW task slot, same-thread TUI after exec completion)")
    elif backend == "project-screen":
        print("Backend: project-screen CANARY (automatic anchor preparation, NO idle resume)")
    answer = input(f'For LOCAL approval type SCHVALUJI {number}: ')
    if answer != f"SCHVALUJI {number}":
        raise QueueError("Approval cancelled")
    # Re-fetch after the human decision. An edited issue cannot be approved.
    check = validated_remote(api, store, cfg, number, ("pending",))
    if check["digest"] != item["digest"]:
        raise QueueError("Issue changed during local approval")
    if workspace_for_approval(cfg, check) != binding:
        raise QueueError('Managed Queue storage changed during approval')
    with store.lock():
        state = store.load()
        job = state["jobs"].get(str(number))
        if not job or job["status"] != "pending" or job["digest"] != item["digest"]:
            raise QueueError("Local approval raced with another state change")
        job.pop('preapproval', None)
        if binding is not None:
            job['workspace_binding'] = binding
        job["backend"] = backend
        job["worker_host"] = cfg["worker_hostname"]
        job["status"] = {"exec": "approved", "screen": "approved-screen",
                         "project-screen": "approved-project-screen"}[backend]
        store.save(state)
    worker_event(store, "approved", number, backend, item["mode"])
    print(f"APPROVED #{number}; will run only on configured host")
    print(f"Backend: {backend}; watch / run-approved will claim automatically")


def gui_detail(api, store, cfg, number):
    """JSON detail for a selected issue; approval identity stays remote-bound."""
    issue = api.issue(number)
    if not isinstance(issue, dict) or issue.get('number') != number:
        raise QueueError("Remote issue unavailable")
    # Closed issues can be displayed too. They cannot be approved.
    check = dict(issue)
    check['state'] = 'open'
    if 'patch_refs' in (parse_issue(check, cfg) or {}):
        api.validate_repo()
    item = remote_item(api, check, cfg, keep_blocked=True)
    with store.lock():
        job = store.load()['jobs'].get(str(number))
    if not job:
        raise QueueError("Issue is not in local queue")
    if not item or job['id'] != item['id']:
        raise QueueError("Remote Issue changed or invalid; refresh required")
    if job['digest'] != item['digest']:
        if 'patch_refs' not in item and 'patch_refs' not in job:
            raise QueueError("Remote Issue changed or invalid; refresh required")
        item.setdefault('patch_block', 'Patch approval identity changed; refresh Queue')
    if 'patch_block' in item and 'patches' in job:
        item['previous_patches'] = job['patches']
    item = {key: value for key, value in item.items() if not key.startswith('_')}
    block = job.get('block') if isinstance(job.get('block'), dict) else None
    print(json.dumps({**item, 'status': job['status'],
                      'remote_state': issue.get('state'),
                      'approved_backend': job.get('backend'),
                      'approval_origin': 'preapproved' if 'preapproval' in job else None,
                      'block': {k: block.get(k) for k in ('code', 'message', 'at')} if block else None,
                      'started_at': job.get('started_at'), 'finished_at': job.get('finished_at'),
                      'thread_id': job.get('thread_id'), 'screen_slot': job.get('screen_slot'),
                      'review_state': 'claimed_unverified' if job['status'] in ('running', 'unknown') else None},
                     ensure_ascii=False))


def gui_approve(api, store, cfg, number, digest, confirmation):
    """Explicit local GUI confirmation, identical digest/race rules as TTY approve.

    GUI must supply the exact confirmation only after an operator checks the
    checkbox and clicks OK. This interface is local-only, not remotely exposed.
    """
    if confirmation != f'SCHVALUJI {number}':
        raise QueueError('GUI approval confirmation mismatch')
    backend = 'project-screen'
    require_runnable_backend(backend, cfg)
    item = validated_remote(api, store, cfg, number, ('pending',))
    if digest != item['digest']:
        raise QueueError('Issue SHA-256 changed; no approval')
    binding = workspace_for_approval(cfg, item)
    # Re-fetch immediately before the durable local write.
    check = validated_remote(api, store, cfg, number, ('pending',))
    if check['digest'] != digest:
        raise QueueError('Issue changed during GUI approval')
    if workspace_for_approval(cfg, check) != binding:
        raise QueueError('Managed Queue storage changed during GUI approval')
    with store.lock():
        state = store.load()
        job = state['jobs'].get(str(number))
        if not job or job['status'] != 'pending' or job['digest'] != digest:
            raise QueueError('Local approval changed; refresh required')
        job.pop('preapproval', None)
        if binding is not None:
            job['workspace_binding'] = binding
        job['backend'] = backend
        job['worker_host'] = cfg['worker_hostname']
        job['status'] = 'approved-project-screen'
        store.save(state)
    print(f'APPROVED #{number}; project-screen; worker will claim automatically')


def operator_action(store, number, action, digest, confirmation):
    """Offline operator decision, never a Codex replay or unsafe claim reset.

    Resume is ONLY a request to retry an approved, never-claimed Queue job;
    it does not resume an uncertain Codex thread. Unknown/running cannot be
    discarded automatically, because a live process may still own the slot.
    """
    if action not in ('resume', 'discard') or confirmation != f'{action.upper()} {number}':
        raise QueueError('Invalid operator confirmation')
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise QueueError('Invalid operator digest')
    with store.lock():
        state = store.load()
        job = state['jobs'].get(str(number))
        if (not job or not is_project_approval(job)
                or job.get('backend', 'project-screen') != 'project-screen'
                or job.get('digest') != digest):
            raise QueueError('Only an unclaimed approved project-screen job may be changed')
        if action == 'resume':
            if not isinstance(job.get('block'), dict):
                raise QueueError('Job is not marked blocked; Queue already retries it')
            job.pop('block', None)
            job['operator_retry_at'] = int(time.time())
        else:
            job['status'] = 'discarded'
            job['discarded_at'] = int(time.time())
        store.save(state)
    print(f'OPERATOR_ACTION={action} ISSUE={number} CLAIMED=no')


def _block_descriptor(message):
    # Fixed allowlisted categories only. Never persist raw exceptions, paths,
    # process environment, issue bodies or GitHub error responses.
    value = str(message)
    if value.startswith('Ověření projektových příkazových pravidel: '):
        return 'native_rules_refused', 'Ověření příkazových pravidel selhalo. Otevři místní editor pravidel.'
    if 'Earlier approved' in value:
        return 'project_busy', 'Projekt čeká na starší schválenou úlohu.'
    if 'project_busy' in value:
        if 'unresolved project claim' in value.lower():
            return 'project_busy', 'Projekt má dříve převzatou úlohu s neověřeným výsledkem.'
        if 'Codex already running' in value:
            return 'project_busy', 'V projektu běží jiná relace Codex.'
        if 'reserved name' in value:
            return 'project_busy', 'Vyhrazené jméno používá neověřený screen.'
        if 'window' in value or 'another process' in value:
            return 'project_busy', 'Projektový screen má aktivní nebo neověřené okno či proces.'
        return 'project_busy', 'Projekt právě používá jiná úloha Queue.'
    if 'Unresolved' in value or 'unresolved' in value:
        return 'unresolved_claim', 'Existuje dříve převzatá úloha s neověřeným výsledkem.'
    if 'screen recover refused' in value or 'recovery review required' in value:
        return 'recovery_refused', 'Automatická obnova screen nebyla prokazatelně bezpečná.'
    if any(reason in value for reason in ('identity unconfirmed', 'identity unverified',
                                           'screen registry identity mismatch',
                                           'screen server identity mismatch',
                                           'screen status identity invalid',
                                           'screen process generation/executable changed')):
        return 'session_unverified', 'Identitu projektového screenu nelze ověřit.'
    if 'Rust screen start refused' in value:
        return 'preflight_refused', 'Bridge odmítl spuštění projektového screenu.'
    if 'workspace is not ready' in value or 'Managed Queue storage' in value:
        return 'environment_missing', 'Spravované úložiště nebo projektový workspace není připravený.'
    if value.startswith('project-screen preclaim refused:'):
        return 'preclaim_refused', 'Ověření projektu nebo binárek selhalo před převzetím úlohy.'
    if value.startswith('project-screen waiting:'):
        return 'environment_missing', 'Projektový screen nebo anchor není připraven.'
    return 'preflight_refused', 'Provedení bylo odmítnuto před převzetím úlohy.'


def _remember_block(store, number, backend, message):
    if backend != 'project-screen':
        return
    code, description = _block_descriptor(message)
    with store.lock():
        state = store.load()
        job = state['jobs'].get(str(number))
        if not job or not is_project_approval(job):
            return
        old = job.get('block')
        if isinstance(old, dict) and old.get('code') == code and old.get('message') == description:
            return
        job['block'] = {'code': code, 'message': description, 'at': int(time.time())}
        store.save(state)


def reject(store, number):
    with store.lock():
        state = store.load()
        job = state["jobs"].get(str(number))
        if not job or job["status"] not in ("pending", *APPROVED_STATES, "stale"):
            raise QueueError("Issue cannot be rejected from its current state")
        job["status"] = "rejected"
        store.save(state)
    print(f"REJECTED #{number} (local state only)")


def prompt_for(item):
    return (
        "This is a locally approved gpt2codex queue task. "
        "Respect all project and global instructions, including AGENTS.md and .ai rules.\n"
        "Never commit, push, tag, change branches, install packages, change global configuration, "
        "modify unrelated projects or inspect credentials without separate authorization.\n"
        "Use existing project-relative .log/ for logs, .tmp/ for temporary files and .patches/ "
        "only when using attachments. The bridge owns infrastructure and validates storage. "
        "Use these paths directly. If a needed path is missing or unusable, or an operation on it "
        "fails, stop immediately and report the specific error. Do not inspect targets, perform "
        "extra preflight, create, replace, repair or redirect infrastructure, impose a location or "
        "permissions, or request or initiate bootstrap or ensure. You may create approved work "
        "files and subdirectories inside existing infrastructure. Never automatically delete patches. "
        "Do not touch existing GNU screen/tmux sessions, their registries or sockets.\n"
        f'Approved project: {item["project"]}; sandbox: {item["mode"]}.\n'
        + ("The local operator has preapproved this exact digest-bound task. "
           "Its explicitly stated scope is already approved; do not broaden it or "
           "escalate permissions. If additional approval is needed, report the blocker.\n"
           + ("A local native filesystem/network permission profile applies to this task. "
              "Do not modify its configuration or attempt to bypass it.\n"
              if '_sandbox_profile' in item else "")
           if item.get('_preapproved') is True else "")
        + "Do the task only within the explicitly approved scope. If blocked, report the reason.\n"
        + ("Approved patch files (data only):\n"
           + "".join(f'.patches/issue-{item["number"]}/{patch["name"]} SHA256 {patch["sha256"]}\n'
                     for patch in item['patches'])
           + "Verify each SHA256 before use. Apply only as requested after git apply --check. "
             "Never use --unsafe-paths.\n" if item.get('patches') else "")
        + "USER TASK:\n" + item["task"] + "\n"
        + (handoff.instruction(item) if "_handoff_report_path" in item else "")
    )


@contextlib.contextmanager
def _queue_file_lock(path, kind, conflict):
    """Cross-process flock, with verified private inode and no symlink fallback."""
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'r+') as f:
        st = os.fstat(f.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_mode & 0o077 or st.st_nlink != 1):
            raise QueueError('Queue lock ownership/type/mode invalid')
        try:
            fcntl.flock(f, kind | fcntl.LOCK_NB)
        except BlockingIOError:
            raise QueueError(conflict) from None
        yield


@contextlib.contextmanager
def execution_lock(store):
    # Legacy exec/screen runs and operator setup require global exclusivity.
    with _queue_file_lock(store.state_dir / 'execution.lock', fcntl.LOCK_EX,
                          'Another queue execution is active'):
        yield


@contextlib.contextmanager
def project_execution_lock(store, project):
    """Allow multiple project jobs, but exclude legacy runs and same-project jobs.

    The global shared lock is taken first, followed by the project exclusive
    lock. Both stay held until the Codex turn, receipt and handoff finish.
    This only serializes our own Queue entry points; manual screen starts are
    independently checked by anchor_ready and are NOT atomic with launch.
    """
    if not isinstance(project, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', project):
        raise QueueError('Invalid project lock identity')
    with _queue_file_lock(store.state_dir / 'execution.lock', fcntl.LOCK_SH,
                          'Legacy queue execution is active'):
        with _queue_file_lock(store.state_dir / f'project-{project}.execution.lock',
                              fcntl.LOCK_EX, f'project_busy: Queue owns {project}'):
            yield


def validate_parallel_roots(cfg):
    """Separate lock names must never refer to overlapping workspace trees."""
    roots = [(name, Path(secure_project_dir(root)))
             for name, root in cfg['project_roots'].items()]
    for index, (first, a) in enumerate(roots):
        for second, b in roots[index + 1:]:
            if a == b or a in b.parents or b in a.parents:
                raise QueueError(f'Parallel project roots overlap: {first} / {second}')


def run_one(api, store, cfg, number, backend='exec'):
    # Bind the lock name to durable approval state, not to a caller argument.
    with store.lock():
        job = store.load()['jobs'].get(str(number))
        if not job or approved_backend(job) != backend:
            raise QueueError('Approval backend mismatch')
        project = job['project']
    if parallel_enabled(cfg) and backend == 'project-screen':
        validate_parallel_roots(cfg)
        with project_execution_lock(store, project):
            return execute_claimed(api, store, cfg, number, backend, locked_project=project)
    with execution_lock(store):
        return execute_claimed(api, store, cfg, number, backend)


def execute_claimed(api, store, cfg, number, backend, *, locked_project=None):
    with contextlib.ExitStack() as leases:
        return _execute_claimed(api, store, cfg, number, backend, leases, locked_project)


def check_claim_order(state, number, project, backend, cfg):
    jobs = state['jobs'].values()
    unresolved = [job for job in jobs if job['status'] in ('running', 'unknown')]
    if backend == 'project-screen':
        if any(job.get('project') == project and job.get('status') in APPROVED_STATES
               and job.get('number', 0) < number for job in jobs):
            raise QueueError('Earlier approved project task must run first (FIFO)')
        if any(job.get('project') == project for job in unresolved):
            raise QueueError('project_busy: unresolved project claim; manual review required')
        if parallel_enabled(cfg):
            if any(job.get('backend') != 'project-screen' for job in unresolved):
                raise QueueError('Unresolved legacy claim; cannot overlap')
            return
    if any(job['status'] == 'running' for job in unresolved):
        raise QueueError('Unresolved running claim; review before starting another job')


def _execute_claimed(api, store, cfg, number, backend, leases, locked_project):
    require_runnable_backend(backend, cfg)
    # Reject changed or incompatible backend bindings before any remote access.
    with store.lock():
        state = store.load()
        job = state["jobs"].get(str(number))
        if not job or approved_backend(job) != backend:
            raise QueueError("Approval backend mismatch")
        if locked_project is not None and job['project'] != locked_project:
            raise QueueError('Approval project changed before execution lock')
        if job.get('worker_host', cfg['worker_hostname']) != cfg['worker_hostname']:
            raise QueueError('Approval backend/host mismatch')
        if not preapproval_matches(cfg, job, report_storage_error=True):
            revoke_preapproval(job)
            store.save(state)
            raise QueueError('Preapproval revoked; local approval required')
        automatic = job['status'] == 'preapproved'
        snapshot = job.get('preapproval')
        binding = (snapshot if automatic else job).get('workspace_binding')
        approved_project = job['project']
    api.validate_repo()
    allowed = (('preapproved',) if automatic else
               ({"exec": ("approved",), "screen": ("approved-screen",),
                 "project-screen": ("approved-project-screen",)})[backend])
    item = validated_remote(api, store, cfg, number, allowed)
    if backend == 'project-screen' and item['project'] != approved_project:
        raise QueueError('Approved project changed before admission')
    project_dir = secure_project_dir(cfg["project_roots"][item["project"]])
    if automatic and project_dir != snapshot['root']:
        raise QueueError('Preapproved project root changed; no launch')

    def check_storage():
        if item['mode'] == 'workspace-write':
            return managed_storage(cfg, item, project_dir) == binding
        return binding is None

    if not check_storage():
        with store.lock():
            state = store.load()
            current = state['jobs'].get(str(number))
            if current == job:
                revoke_preapproval(current)
                store.save(state)
        raise QueueError('Managed Queue storage approval missing or changed; approve again')
    if binding is not None:
        item['_workspace_binding'] = binding
    item['_approved_project_root'] = project_dir
    try:
        if automatic:
            options = codex_options(item['mode'], project_dir, project_dir,
                                    policy=snapshot['sandbox'], digest=item['digest'],
                                    binding=binding)
        else:
            options = ['--sandbox', item['mode'], '-C', project_dir,
                       *git_check_options(project_dir, project_dir),
                       *legacy_write_options(item['mode'], binding)]
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        raise QueueError(f'Queue sandbox validation failed: {exc}') from None
    if automatic and item.get('patches'):
        for patch in item['patches']:
            relative = Path(f"issue-{number}") / patch['name']
            locations = (Path(project_dir) / '.patches' / relative,
                         Path(item['_patch_binding']['target']) / relative)
            if any(Path(deny) == path or Path(deny) in path.parents
                   for path in locations for deny in snapshot['sandbox']['deny_paths']):
                raise QueueError('Patch storage is denied by the sandbox policy')
    codex = Path(cfg["codex_bin"])
    if not codex.is_file() or not os.access(codex, os.X_OK):
        raise QueueError("Configured codex binary unavailable")
    def check_rules():
        try:
            rules.launch_check(codex, project_dir, store.tmp_dir)
        except rules.RulesError as exc:
            raise QueueError(f'Ověření projektových příkazových pravidel: {exc}') from None

    check_rules()
    if backend == "project-screen":
        # An occupied project is WAITING, never an unknown/consumed approval.
        # Admission is covered by the Queue lock (global or project-scoped).
        # Recheck again inside the launcher immediately before screen -X.
        import gpt2codex_queue_project as project_backend
        import gpt2codex_queue_screen as screen_backend
        try:
            # PRECLAIM validation is read-only. Hold the registry lease through
            # completion; the persisted proof fixes type/root/executable binding.
            leases.enter_context(project_backend.registry_lease(project_backend.registry_config(cfg)))
            item['_project_validation'] = project_backend.preclaim(cfg, item['project'], project_dir, str(codex))
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            raise QueueError(f"project-screen preclaim refused: {exc}") from None
        def recheck_project_request():
            api.validate_repo()
            checked = validated_remote(api, store, cfg, number, allowed)
            if (checked['id'] != item['id'] or checked['digest'] != item['digest']
                    or checked['project'] != approved_project
                    or checked.get('_patch_binding') != item.get('_patch_binding')):
                raise QueueError('Approved request or patch storage changed before claim')
            current = current_policy(cfg)
            if secure_project_dir(current['project_roots'][approved_project]) != project_dir:
                raise QueueError('Approved project root changed before claim')
            check_rules()
            if not check_storage():
                raise QueueError('Managed Queue storage changed before claim')
            with store.lock():
                latest = store.load()
                approved = latest['jobs'].get(str(number))
                if (not approved or approved.get('status') not in allowed
                        or approved.get('id') != item['id'] or approved.get('digest') != item['digest']
                        or approved.get('project') != approved_project
                        or approved_backend(approved) != backend
                        or approved.get('worker_host', cfg['worker_hostname']) != cfg['worker_hostname']
                        or approved.get('preapproval') != snapshot
                        or (not automatic and approved.get('workspace_binding') != binding)):
                    raise QueueError('Queue approval changed before claim')
                if not preapproval_matches(cfg, approved):
                    revoke_preapproval(approved)
                    store.save(latest)
                    raise QueueError('Preapproval revoked; local approval required')
                check_claim_order(latest, number, approved_project, backend, cfg)
            return checked

        with store.lock():
            check_claim_order(store.load(), number, approved_project, backend, cfg)
        try:
            import gpt2codex_queue_recovery as recovery
            screen_backend.require_chatgpt(str(codex), screen_backend.clean_env())
            with policy_lease(cfg.get('_preapproval_config_path')):
                view, anchor, event = recovery.ensure_anchor(
                    store, cfg, item, project_dir, item['_project_validation'], recheck=recheck_project_request)
            if event:
                worker_event(store, event, number, backend, item['mode'])
        except QueueError:
            raise
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            raise QueueError(f"project-screen waiting: {exc}") from None
    # A slow backend preflight must not reuse a remote request that was edited
    # after its first validation. No new automatic approval of edited requests.
    if backend == 'project-screen':
        checked = recheck_project_request()
        if item.get('patches'):
            item['_patch_payloads'] = checked['_patch_payloads']
    elif automatic or item.get('patches'):
        if item.get('patches'):
            api.validate_repo()
        checked = validated_remote(api, store, cfg, number, allowed)
        if checked['digest'] != item['digest']:
            raise QueueError('Approved request changed before claim')
        if item.get('patches'):
            item['_patch_payloads'] = checked['_patch_payloads']
    # Hold the shared local policy lease through installation and claim publication.
    policy_path = cfg.get('_preapproval_config_path') if backend == 'project-screen' or item.get('patches') else None
    with policy_lease(policy_path), store.lock():
        state = store.load()
        job = state["jobs"].get(str(number))
        if not job or job["status"] not in allowed or job["digest"] != item["digest"]:
            raise QueueError("Execution claim rejected")
        if backend == 'project-screen':
            current_policy(cfg)
            if job['id'] != item['id'] or job['project'] != approved_project:
                raise QueueError('Queue approval identity changed before claim')
        if job.get("backend", backend) != backend or job.get("worker_host", cfg["worker_hostname"]) != cfg["worker_hostname"]:
            raise QueueError("Approval backend/host mismatch")
        if automatic != (job['status'] == 'preapproved') or job.get('preapproval') != snapshot:
            raise QueueError('Approval origin changed before claim')
        if not preapproval_matches(cfg, job):
            revoke_preapproval(job)
            store.save(state)
            raise QueueError('Preapproval revoked; local approval required')
        if not automatic and (job.get('workspace_binding') != binding or not check_storage()):
            raise QueueError('Managed Queue storage changed before claim; no launch')
        if automatic:
            item['_preapproved'] = True
            item['_sandbox_profile'] = snapshot['sandbox']
        check_claim_order(state, number, item['project'], backend, cfg)
        if backend == "project-screen":
            try:
                project_backend.validate_start(item["_project_validation"], item["project"], project_dir, str(codex))
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                raise QueueError(f"project-screen preclaim changed: {exc}") from None
            job["project_validation"] = item["_project_validation"]
        if item.get('patches'):
            require_patch_permission(cfg, item)
            patch_binding = item['_patch_binding']
            if patch_binding['root'] != project_dir:
                raise QueueError('Patch project root changed')
            try:
                patches.install(patch_binding, number, item['patches'], item.pop('_patch_payloads'))
                patches.verify_installed(patch_binding, number, item['patches'])
            except (OSError, patches.PatchError) as exc:
                raise QueueError('Cannot install managed patches: ' +
                                 (str(exc) if isinstance(exc, patches.PatchError)
                                  else 'storage missing, unsafe or unavailable; check workspace ensure')) from None
            require_patch_permission(cfg, item)
        if backend == 'project-screen':
            try:
                if project_backend.anchor_ready(store, approved_project, project_dir) != (view, anchor):
                    raise QueueError('Project screen or anchor changed before claim')
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                raise QueueError(f'project-screen waiting: {exc}') from None
            item['_project_anchor'] = (view, anchor)
        job["status"] = "running"
        job.pop('block', None)
        job.pop('patch_block', None)
        job["backend"] = backend
        job["worker_host"] = cfg["worker_hostname"]
        job["started_at"] = int(time.time())
        # Opt in only at a NEW claim, never by migrating terminal/running jobs.
        # Issues 1--12 are explicitly outside the automatic publication scope.
        if number >= 13:
            job["handoff_version"] = 1
            job["handoff_nonce"] = uuid.uuid4().hex
            item["_handoff_nonce"] = job["handoff_nonce"]
        store.save(state)
    worker_event(store, "claimed", number, backend, item["mode"])
    report_path = None
    if "_handoff_nonce" in item:
        name = f"handoff-{number}-{item['_handoff_nonce']}"
        item["_handoff_schema_path"] = store.tmp_dir / (name + ".schema.json")
        report_path = store.log_dir / (name + ".final.json")
        item["_handoff_report_path"] = report_path
    outpath = store.log_dir / f"issue-{number}.stdout.log"
    errpath = store.log_dir / f"issue-{number}.stderr.log"
    env = os.environ.copy()
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY"):
        env.pop(key, None)
    cmd = [str(codex), 'exec', *options, '-']
    exit_code = 127
    result_known = backend == "exec"
    try:
        if "_handoff_nonce" in item:
            prepare_report(item)
        if backend in ("screen", "project-screen"):
            sys.dont_write_bytecode = True
            if backend == "screen":
                import gpt2codex_queue_screen as screen_backend
                slot = screen_backend.launch(store, item, str(codex), project_dir,
                                             prompt_for(item), env)
                # This legacy state write is retained for compatibility.
                with store.lock():
                    state = store.load()
                    state["jobs"][str(number)]["screen_slot"] = slot.name
                    state["jobs"][str(number)]["backend"] = "screen"
                    store.save(state)
                result = screen_backend.wait_turn(slot)
            else:
                import gpt2codex_queue_project as project_backend
                slot, view, anchor, title = project_backend.launch(
                    store, item, str(codex), project_dir, prompt_for(item), env)
                result = project_backend.wait_turn(slot, view, anchor, title)
            exit_code = result["exit_code"]
            if exit_code == 0 and (not result.get("thread_id") or
                    result.get("turns_started") != 1 or result.get("turns_completed") != 1):
                raise QueueError("Screen completion identity/count invalid; no replay")
            with store.lock():
                state = store.load()
                state["jobs"][str(number)]["thread_id"] = result.get("thread_id")
                store.save(state)
            result_known = True
        elif backend == "exec":
            rules.launch_check(codex, project_dir, store.tmp_dir, env=env)
            worker_event(store, "launch_started", number, backend, item["mode"])
            exit_code = run_exec(cmd, project_dir, env, item, outpath, errpath)
        else:
            raise QueueError("Unrecognized backend: execution refused")
    except Exception as exc:
        from gpt2codex_queue_project import WorkspaceStorageError
        reason = str(exc) if isinstance(exc, (WorkspaceStorageError, rules.RulesError)) else type(exc).__name__
        print(f"Local Codex launch failed: {reason}", file=sys.stderr)
    status = ("done" if exit_code == 0 else "failed") if result_known else "unknown"
    with store.lock():
        state = store.load()
        job = state["jobs"].get(str(number))
        if job and job["status"] == "running":
            job["status"] = status
            job["exit_code"] = exit_code
            job["finished_at"] = int(time.time())
            if job.get("handoff_version") == 1:
                body, diagnostic = handoff.render(job, report_path)
                # Safe outbox and terminal result are durable in ONE transaction.
                # Retries never read raw artifacts or invoke another model turn.
                job["handoff"] = {"phase": "pending", "body": body,
                                  "report_diagnostic": diagnostic,
                                  "diagnostic": "publication_pending", "attempts": 0}
            store.save(state)
    worker_event(store, "turn_completed" if status == "done" else "unknown" if status == "unknown" else "failed", number, backend, item["mode"])
    # Keep the legacy receipt and all its public metadata.
    note = (f"G2C-QUEUE/1\nworker={cfg['worker_hostname']}\n"
            f"request_sha256={item['digest']}\nstatus={status}\nexit_code={exit_code}\n"
            "Output is stored locally. A short automatic handoff is separate; "
            "longer manual summaries use publish-summary.")
    try:
        api.comment(number, note)
        api.close(number)
    except QueueError:
        print(f"WARNING #{number}: local result saved; GitHub receipt update failed", file=sys.stderr)
    if "_handoff_nonce" in item:
        publish_handoff(api, store, cfg, number)
    print(f"FINISHED #{number} status={status} exit={exit_code}")
    return exit_code


def prepare_report(item):
    # Host CLI writes outside the model tool sandbox, including read-only jobs.
    for path, data in (
        (item["_handoff_schema_path"], json.dumps(handoff.schema(item)).encode("utf-8")),
        (item["_handoff_report_path"], b""),
    ):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)


def run_exec(cmd, project_dir, env, item, outpath, errpath):
    # Direct callers and resumed/old workers must obey the same STOP gate.
    try:
        dispatch.require_legacy_launch_allowed(env)
    except dispatch.DispatchError as exc:
        raise QueueError(str(exc)) from None
    exit_code = 127
    try:
        if '_approved_project_root' in item:
            # Recheck immediately before launch; a changed root must not reuse
            # a trust decision made before the single-use claim.
            expected = git_check_options(project_dir, item['_approved_project_root'])
            if ('--skip-git-repo-check' in cmd) != bool(expected):
                raise RuntimeError('Git metadata changed before launch')
        fd_out = os.open(outpath, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fd_err = os.open(errpath, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except Exception:
            os.close(fd_out)
            raise
        with os.fdopen(fd_out, "wb") as fout, os.fdopen(fd_err, "wb") as ferr:
            if "_handoff_nonce" in item:
                # The host CLI writes the final artifact, not a model tool. This
                # needs no extra writable sandbox paths for read-only requests.
                cmd = cmd[:-1] + ["--output-schema", str(item["_handoff_schema_path"]),
                                   "--output-last-message", str(item["_handoff_report_path"]), "-"]
            if item.get('patches'):
                patches.verify_installed(item['_patch_binding'], item['number'], item['patches'])
            if item['mode'] == 'workspace-write':
                from gpt2codex_queue_project import require_workspace_binding
                require_workspace_binding(item.get('_workspace_binding'), item['project'], project_dir)
            proc = subprocess.Popen(cmd, cwd=project_dir, env=env, stdin=subprocess.PIPE,
                                    stdout=fout, stderr=ferr, start_new_session=True)
            try:
                proc.communicate(prompt_for(item).encode("utf-8"), timeout=60 * 60)
                exit_code = proc.returncode
            except subprocess.TimeoutExpired:
                import signal
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.communicate()
                exit_code = 124
    except Exception as exc:
        from gpt2codex_queue_project import WorkspaceStorageError
        reason = str(exc) if isinstance(exc, WorkspaceStorageError) else type(exc).__name__
        print(f"Local Codex launch failed: {reason}", file=sys.stderr)
    return exit_code


def _run_one_logged(api, store, cfg, number, backend):
    try:
        return run_one(api, store, cfg, number, backend)
    except QueueError as exc:
        _remember_block(store, number, backend, str(exc))
        worker_event(store, "blocked", number, backend)
        print(f'BLOCKED #{number}: {exc}', file=sys.stderr, flush=True)
    except Exception as exc:
        worker_event(store, "unknown", number, backend)
        # Never print process environment, GitHub responses or task contents.
        print(f'QUEUE_ERROR #{number}: {type(exc).__name__}', file=sys.stderr, flush=True)


def _reap_parallel(inflight):
    for project, (number, future) in list(inflight.items()):
        if future.done():
            try:
                future.result()
            except Exception as exc:
                print(f'QUEUE_ERROR #{number}: unexpected {type(exc).__name__}',
                      file=sys.stderr, flush=True)
            finally:
                del inflight[project]


def _dispatch_parallel(api, store, cfg, pool, inflight, jobs, attempted=None):
    """One issue per project per pass; never skip an earlier approved issue."""
    _reap_parallel(inflight)
    selected = set()
    capacity = parallel_capacity(cfg)
    for number, job in sorted(jobs):
        project = job.get('project')
        if project in selected:
            continue
        selected.add(project)
        if attempted is not None and number in attempted:
            # An earlier approved job failed preflight this one-shot invocation.
            # It is still the FIFO head, so no later job in that project runs.
            continue
        try:
            backend = approved_backend(job)
        except QueueError as exc:
            worker_event(store, "blocked", number)
            print(f'BLOCKED #{number}: {exc}', file=sys.stderr, flush=True)
            continue
        if backend == 'project-screen':
            if project in inflight or len(inflight) >= capacity:
                continue
            inflight[project] = (number, pool.submit(_run_one_logged, api, store, cfg,
                                                    number, backend))
            if attempted is not None:
                attempted.add(number)
        elif not inflight:
            # Preserve serial legacy semantics; a global exclusive flock also
            # prevents concurrent manual run-screen vs project workers.
            _run_one_logged(api, store, cfg, number, backend)
            if attempted is not None:
                attempted.add(number)


def _approved_jobs(store):
    with store.lock():
        return [(job['number'], dict(job)) for job in store.load()['jobs'].values()
                if job['status'] in APPROVED_STATES]


def run_approved(api, store, cfg, *, pool=None, inflight=None):
    require_runnable_backend(execution_backend(cfg), cfg)
    reconcile_handoffs(api, store, cfg)
    jobs = _approved_jobs(store)
    if not parallel_enabled(cfg):
        for number, job in sorted(jobs):
            try:
                backend = approved_backend(job)
            except QueueError as exc:
                worker_event(store, "blocked", number)
                print(f'BLOCKED #{number}: {exc}', file=sys.stderr, flush=True)
                continue
            _run_one_logged(api, store, cfg, number, backend)
        return
    validate_parallel_roots(cfg)
    if pool is not None:
        if inflight is None:
            raise QueueError('Parallel worker flight registry missing')
        _dispatch_parallel(api, store, cfg, pool, inflight, jobs)
        return
    # One-shot drains all eligible approvals, including capacity overflow and
    # sequential jobs from the same project. A blocked approval is tried once
    # per invocation and remains the FIFO head, never silently replayed.
    local = {}
    attempted = set()
    with ThreadPoolExecutor(max_workers=parallel_capacity(cfg), thread_name_prefix='g2c-q') as owned:
        while True:
            before = len(attempted)
            _dispatch_parallel(api, store, cfg, owned, local, jobs, attempted=attempted)
            if len(attempted) == before:
                break
            for number, future in list(local.values()):
                future.result()
            _reap_parallel(local)
            jobs = _approved_jobs(store)


def publish_handoff(api, store, cfg, number):
    """Serialized publication/reconciliation ONLY. Never executes Codex.

    GitHub has no idempotency key for comments. Persist posting BEFORE POST;
    after uncertain delivery, a missing marker must NOT authorize another POST.
    """
    with store.lock():
        state = store.load()
        job = state["jobs"].get(str(number))
        out = job.get("handoff") if job else None
        if not out or job.get("handoff_version") != 1:
            return False  # Legacy jobs, including already-running #13, untouched.
        if out["phase"] == "published":
            return True
        try:
            api.validate_repo()
            issue = api.issue(number)  # Closed and subsequently edited issues are OK.
            if not isinstance(issue, dict) or issue.get("id") != job["id"] or issue.get("number") != number:
                raise QueueError("Issue identity mismatch")
            actor = api.actor_id()
            # Consume ALL pages before deciding absence. A lookalike from another
            # account, partial body or raw task text cannot confirm publication.
            comments = list(api.issue_comments(number))
            if any(not isinstance(c, dict) or not isinstance(c.get("user"), dict) for c in comments):
                raise QueueError("Comment identity unavailable")
            matches = [c for c in comments if c.get("body") == out["body"]
                       and (c.get("user") or {}).get("id") == actor]
            if matches:
                out["phase"] = "published"
                out["diagnostic"] = "remote_confirmed"
                store.save(state)
                worker_event(store, "handoff_published", number)
                return True
            if out["phase"] in ("posting", "uncertain"):
                out["phase"] = "uncertain"
                out["diagnostic"] = "delivery_unknown_no_repost"
                store.save(state)
                print(f"HANDOFF #{number}: delivery unknown; reconciliation only", file=sys.stderr)
                return False
            out["phase"] = "posting"
            out["attempts"] += 1
            out["diagnostic"] = "post_in_flight"
            store.save(state)
            try:
                api.comment(number, out["body"])
            except PostRejected:
                out["phase"] = "pending"
                out["diagnostic"] = "post_rejected_retry_publication"
            except Exception:
                # No exception text, URLs, payloads, tokens or raw network data.
                out["phase"] = "uncertain"
                out["diagnostic"] = "delivery_unknown_no_repost"
            else:
                out["phase"] = "published"
                out["diagnostic"] = "post_acknowledged"
            store.save(state)
        except (QueueError, OSError, ValueError, TypeError):
            out["diagnostic"] = "reconciliation_unavailable"
            store.save(state)
        if out["phase"] == "published":
            worker_event(store, "handoff_published", number)
        print(f"HANDOFF #{number}: {out['phase']} ({out['diagnostic']})", flush=True)
        return out["phase"] == "published"


def reconcile_handoffs(api, store, cfg):
    with store.lock():
        jobs = [j["number"] for j in store.load()["jobs"].values()
                if j.get("handoff") and j["handoff"]["phase"] != "published"]
    for number in sorted(jobs):
        publish_handoff(api, store, cfg, number)


def handoff_status(store, number):
    with store.lock():
        job = store.load()["jobs"].get(str(number))
    out = job.get("handoff") if job else None
    if not out:
        print(f"HANDOFF #{number}: unavailable (no new-format completion)")
        return
    print(f"HANDOFF #{number}: {out['phase']} attempts={out['attempts']} "
          f"diagnostic={out['diagnostic']} report={out['report_diagnostic']}")
    print(out["body"])


def publish_summary(api, store, cfg, number, path):
    if not sys.stdin.isatty():
        raise QueueError("Summary publishing requires local interactive authorization")
    with store.lock():
        job = store.load()["jobs"].get(str(number))
    if not job or job["status"] not in ("done", "failed"):
        raise QueueError("Only completed jobs may publish a summary")
    path = Path(path).expanduser()
    try:
        path.resolve(strict=True).relative_to(store.tmp_dir.resolve(strict=True))
    except (OSError, ValueError):
        raise QueueError("Summary must be within project .tmp/github-queue") from None
    if path.suffix != ".md":
        raise QueueError("Summary must be an explicit .md file")
    path = secure_private_file(path)
    body = path.read_text(encoding="utf-8")
    if any(secret in body for secret in ("github_pat_", "ghp_", "BEGIN PRIVATE KEY")):
        raise QueueError("Summary contains a credential marker; publication refused")
    if not body.strip() or len(body.encode("utf-8")) > MAX_SUMMARY:
        raise QueueError("Summary empty or too large")
    print("--- EXACT OUTGOING GITHUB SUMMARY ---")
    print(body)
    print("--- END ---")
    if input(f'To publish to GitHub type PUBLIKUJI {number}: ') != f"PUBLIKUJI {number}":
        raise QueueError("Summary publication cancelled")
    api.validate_repo()
    api.comment(number, "G2C-SUMMARY/1\n" + body)
    print(f"SUMMARY PUBLISHED #{number}")


def init_config(filename, repo):
    path = Path(filename).expanduser()
    private_dir(path.parent)
    if path.exists():
        raise QueueError("Config exists; refusing overwrite")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(config_default(repo), f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"Created private config: {path}")
    print("Create the token file (mode 0600) using vim; never paste a token into a command")


def worker_ready(cfg, store):
    backend = execution_backend(cfg)
    if backend == "project-screen" and cfg.get("project_screen_canary") is not True:
        print("WORKER_READY=NO BACKEND=project-screen IDLE=UNKNOWN")
        print("Private canary switch disabled; no launch or fallback")
        return 2
    codex = Path(cfg["codex_bin"])
    ready = codex.is_file() and os.access(codex, os.X_OK)
    if backend in ("screen", "project-screen"):
        ready = ready and shutil.which("screen") is not None
    with store.lock():
        jobs = list(store.load()["jobs"].values())
    idle = not any(j["status"] in (*APPROVED_STATES, "running", "unknown", "stale") for j in jobs)
    try:
        with execution_lock(store):
            pass
    except QueueError:
        idle = False
    print(f"WORKER_READY={'YES' if ready else 'NO'} BACKEND={backend} IDLE={'YES' if idle else 'NO'}")
    if backend == "project-screen":
        print("STATE=home-local-state CANARY=opt-in PROJECT_SCREEN=automatic-anchor-preclaim")
    if parallel_enabled(cfg):
        print(f"PROJECT_PARALLEL=CANARY CAPACITY={parallel_capacity(cfg)} (per worker)")
    else:
        print("STATE=home-local-state XDG_STATE_HOME=ignored SCREENDIR=isolated-per-slot")
    print("Readiness is offline only; screen creation, authentication and GUI E2E are NOT PROVEN")
    return 0 if ready else 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=str(default_config_path()))
    parser.add_argument("--repo-root", default=str(Path(__file__).resolve().parent))
    sub = parser.add_subparsers(dest="action", required=True)
    init = sub.add_parser("init-config")
    init.add_argument("--repository", default="Pitriss/gpt2codex-queue")
    sub.add_parser("check")
    patch_config = sub.add_parser('patch-permission', help='Local per-project attachment permission')
    patch_config.add_argument('project', nargs='?')
    patch_config.add_argument('--set', choices=('on', 'off'))
    patch_config.add_argument('--revision')
    permissions = sub.add_parser('project-permissions', help='Local combined editor for Queue project permissions')
    permissions.add_argument('project', nargs='?')
    permissions.add_argument('--save', action='store_true', help='Read the new project permissions as JSON from stdin')
    permissions.add_argument('--revision')
    project_rules = sub.add_parser('project-rules', help='Local native command-rule editor')
    project_rules.add_argument('project')
    project_rules.add_argument('--save', action='store_true', help='Read rule rows as JSON from stdin')
    project_rules.add_argument('--revision')
    sub.add_parser("worker-ready", help="Offline readiness and idle diagnostics; no credentials or sessions")
    sub.add_parser("poll")
    sub.add_parser("list")
    sub.add_parser("list-active", help="Only pending, waiting, blocked and running jobs")
    sub.add_parser("gui-list", help="Full local queue metadata as JSON")
    sub.add_parser("gui-activity", help="Read-only sanitized activity of running project jobs")
    for name in ("project-ready", "project-prepare-anchor"):
        project_command = sub.add_parser(name, help="Project-screen canary operator preflight")
        project_command.add_argument("project")
    show = sub.add_parser("show")
    show.add_argument("number", type=int)
    app = sub.add_parser("approve")
    app.add_argument("number", type=int)
    app.add_argument("digest_prefix")
    app.add_argument("--backend", choices=("exec", "screen", "project-screen"), default=None)
    rej = sub.add_parser("reject")
    rej.add_argument("number", type=int)
    gd = sub.add_parser('gui-detail', help='JSON full task, verified against local queue identity')
    gd.add_argument('number', type=int)
    ga = sub.add_parser('gui-approve', help='Local GUI operator approval, SHA-bound')
    ga.add_argument('number', type=int)
    ga.add_argument('--digest', required=True)
    ga.add_argument('--confirmation', required=True)
    operation = sub.add_parser('operator-action', help='Offline review of never-claimed blocked tasks')
    operation.add_argument('number', type=int)
    operation.add_argument('--action', dest='decision', choices=('resume', 'discard'), required=True)
    operation.add_argument('--digest', required=True)
    operation.add_argument('--confirmation', required=True)
    sub.add_parser("run-approved")
    screen = sub.add_parser("run-screen", help="One approved Issue in a NEW isolated screen slot")
    screen.add_argument("number", type=int)
    watch = sub.add_parser("watch")
    watch.add_argument("--interval", type=int, default=MIN_POLL_INTERVAL,
                       help="Seconds between polls (default and minimum: %(default)s)")
    pub = sub.add_parser("publish-summary")
    pub.add_argument("number", type=int)
    pub.add_argument("file")
    for name in ("publish-handoff", "handoff-status"):
        hand = sub.add_parser(name, help="Publication-only reconciliation / offline safe preview")
        hand.add_argument("number", type=int)
    args = parser.parse_args(argv)
    if args.action == "init-config":
        init_config(args.config, args.repository)
        return 0
    if args.action == 'project-rules':
        try:
            if args.save != (args.revision is not None):
                raise rules.RulesError('Uložení vyžaduje revizi z místního načtení.')
            cfg = load_config(args.config)
            if args.project not in cfg['project_roots']:
                raise rules.RulesError('Projekt není v místním seznamu Queue.')
            rows = None
            if args.save:
                raw = sys.stdin.buffer.read(rules.MAX_BYTES + 1)
                if len(raw) > rules.MAX_BYTES:
                    raise rules.RulesError('Příkazová pravidla překračují velikostní limit.')
                rows = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_object)
                if type(rows) is not list:
                    raise rules.RulesError('Očekávám seznam příkazových pravidel.')
            result = rules.settings(cfg['codex_bin'], secure_project_dir(cfg['project_roots'][args.project]),
                                    Path(args.repo_root).expanduser().absolute() / '.tmp',
                                    rows=rows, revision=args.revision)
        except rules.RulesError as exc:
            print(json.dumps({'error': str(exc)}))
            return 2
        except (QueueError, OSError, ValueError, RecursionError):
            print(json.dumps({'error': 'Nepodařilo se načíst místní nastavení nebo vstup pravidel.'}))
            return 2
        print(json.dumps(result))
        return 0
    if args.action == 'project-permissions':
        if args.save != (args.revision is not None) or (args.save and args.project is None):
            raise QueueError('A permission change requires a project and its revision')
        try:
            if args.project is None:
                result = sorted(load_config(args.config)['project_roots'])
            else:
                setting = None
                if args.save:
                    raw = sys.stdin.buffer.read(65537)
                    if len(raw) > 65536:
                        raise QueueError('Project permissions exceed size limit')
                    try:
                        setting = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_object)
                    except (ValueError, RecursionError):
                        raise QueueError('Invalid project permissions JSON') from None
                    if type(setting) is not dict:
                        raise QueueError('Invalid project permissions JSON')
                result = project_permission_settings(args.config, args.project, setting, args.revision)
        except PermissionConflict:
            print(json.dumps({'error': 'revision_conflict'}))
            return 2
        except PermissionRecoveryRequired:
            print(json.dumps({'error': 'recovery_required'}))
            return 2
        except OSError:
            raise QueueError('Private queue config unavailable') from None
        print(json.dumps(result))
        return 0
    if args.action == 'patch-permission':
        if args.project is None:
            if args.set or args.revision:
                raise QueueError('Project ID required to change patch permission')
            print(json.dumps(sorted(load_config(args.config)['project_roots'])))
            return 0
        if (args.set is None) != (args.revision is None):
            raise QueueError('A permission change requires the revision from a local read')
        try:
            result = patch_permission_settings(
                args.config, args.project, args.set == 'on' if args.set else None, args.revision)
        except OSError:
            raise QueueError('Private queue config unavailable') from None
        print(json.dumps(result))
        return 0
    cfg = load_config(args.config)
    cfg['_preapproval_config_path'] = str(Path(args.config).expanduser().absolute())
    repo_root = Path(args.repo_root).resolve(strict=True)
    if not (repo_root / ".tmp").is_dir() or not (repo_root / ".log").is_dir():
        raise QueueError("Project .tmp/.log managed directories missing; no bootstrap attempted")
    if args.action in ("list", "list-active"):
        show_jobs(Store(repo_root), active_only=args.action == "list-active")
        return 0
    if args.action == "gui-list":
        gui_list(Store(repo_root))
        return 0
    if args.action == "gui-activity":
        gui_activity(Store(repo_root), cfg)
        return 0
    if args.action in ("project-ready", "project-prepare-anchor"):
        import gpt2codex_queue_project as project_backend
        if args.project not in cfg["project_roots"]:
            raise QueueError("Project not in approved project roots")
        store = Store(repo_root)
        project_dir = secure_project_dir(cfg["project_roots"][args.project])
        try:
            if args.action == "project-ready":
                view, anchor = project_backend.anchor_ready(store, args.project, project_dir)
                print(f"PROJECT_READY=YES PROJECT={args.project} SESSION={view['full_id']} "
                      f"ANCHOR_WINDOW={anchor['number']}")
            else:
                if not sys.stdin.isatty():
                    raise QueueError("Anchor preparation requires operator terminal")
                print(f"This records a registered anchor-only {args.project} screen; it never starts or exits Codex")
                if input(f"Type PREPARE {args.project}: ") != f"PREPARE {args.project}":
                    raise QueueError("Anchor preparation cancelled")
                with execution_lock(store):
                    project_backend.prepare_anchor(store, args.project, project_dir)
                print(f"ANCHOR_PREPARED={args.project}; run project-ready")
        except (OSError, ValueError, RuntimeError) as exc:
            raise QueueError(f"Project preflight refused: {exc}") from None
        return 0
    if args.action == "reject":
        reject(Store(repo_root), args.number)
        return 0
    if args.action == 'operator-action':
        operator_action(Store(repo_root), args.number, args.decision, args.digest, args.confirmation)
        return 0
    if args.action == "handoff-status":
        handoff_status(Store(repo_root), args.number)
        return 0
    if args.action == "worker-ready":
        return worker_ready(cfg, Store(repo_root))
    if args.action in ("check", "watch", "run-approved", "approve"):
        require_runnable_backend(args.backend if args.action == "approve" and args.backend
                                 else execution_backend(cfg), cfg)
    token = read_token(cfg)
    api = GitHub(token, cfg["repository"])
    store = Store(repo_root)
    if args.action == "check":
        api.validate_repo()
        codex_path = Path(cfg["codex_bin"])
        if not codex_path.is_file() or not os.access(codex_path, os.X_OK):
            raise QueueError("Configured Codex executable missing")
        for project_name, project_path in cfg["project_roots"].items():
            try:
                secure_project_dir(project_path)
            except QueueError:
                raise QueueError(f"Configured project missing: {project_name}") from None
        print(f'QUEUE_READY=YES PRIVATE=YES WORKER={cfg["worker_hostname"]} PROJECTS={len(cfg["project_roots"])}')
    elif args.action == "poll":
        scan(api, store, cfg)
    elif args.action == "show":
        api.validate_repo()
        show_item(validated_remote(api, store, cfg, args.number,
                                   ("pending", *APPROVED_STATES)))
    elif args.action == "approve":
        api.validate_repo()
        approve(api, store, cfg, args.number, args.digest_prefix, args.backend)
    elif args.action == 'gui-detail':
        gui_detail(api, store, cfg, args.number)
    elif args.action == 'gui-approve':
        api.validate_repo()
        gui_approve(api, store, cfg, args.number, args.digest, args.confirmation)
    elif args.action == "run-screen":
        return run_one(api, store, cfg, args.number, backend="screen")
    elif args.action == "run-approved":
        run_approved(api, store, cfg)
    elif args.action == "publish-summary":
        publish_summary(api, store, cfg, args.number, args.file)
    elif args.action == "publish-handoff":
        return 0 if publish_handoff(api, store, cfg, args.number) else 2
    elif args.action == "watch":
        if args.interval < MIN_POLL_INTERVAL:
            raise QueueError(f"Minimum poll interval is {MIN_POLL_INTERVAL} seconds")
        # A single watch worker per machine; local reviewers can still use the state lock.
        fd = os.open(store.state_dir / "watch.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "r+") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise QueueError("Another watcher is running") from None
            worker_event(store, "worker_started", backend=execution_backend(cfg))
            print("WATCHING private GitHub queue (manual or locally configured preapproval)", flush=True)
            with contextlib.ExitStack() as stack:
                pool = (stack.enter_context(ThreadPoolExecutor(
                    max_workers=parallel_capacity(cfg), thread_name_prefix='g2c-q'))
                    if parallel_enabled(cfg) else None)
                inflight = {} if pool is not None else None
                while True:
                    try:
                        added = scan(api, store, cfg)
                        worker_event(store, "poll", backend=execution_backend(cfg))
                        if added and shutil.which("notify-send"):
                            with store.lock():
                                new_jobs = {k: store.load()["jobs"].get(k) for k in added}
                            for key, job in new_jobs.items():
                                if not job:
                                    continue
                                title = " ".join(str(job["title"]).split())[:160]
                                summary = "Změna queue"
                                message = f"Byla načtena úloha číslo {key} - {title}"
                                if job["status"] == "preapproved":
                                    summary += " – PREAPPROVED"
                                    message += "\nÚloha byla předběžně schválena a nevyžaduje ruční potvrzení."
                                try:
                                    subprocess.run(["notify-send", "--app-name=g2c queue",
                                                    summary, message],
                                                   timeout=5, check=False)
                                except (OSError, subprocess.TimeoutExpired):
                                    pass
                        run_approved(api, store, cfg, pool=pool, inflight=inflight)
                    except QueueError as exc:
                        worker_event(store, "poll_failed", backend=execution_backend(cfg))
                        print(f"QUEUE_WARNING: {exc}", file=sys.stderr, flush=True)
                    time.sleep(args.interval)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except QueueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        sys.exit(130)
