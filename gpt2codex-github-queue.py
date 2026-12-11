#!/usr/bin/env python3
"""Local GitHub Issues inbox for gpt2codex. No remote shell or session injection.

An issue is only a REQUEST. Execution requires digest-bound local approval:
interactive by default, or an explicitly configured per-project preapproval.
Tasks run via a separate non-interactive Codex process.

With the default project-screen backend, valid manual and preapproved jobs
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
import copy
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
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid

sys.dont_write_bytecode = True
import gpt2codex_queue_app_server as app_server
import gpt2codex_queue_handoff as handoff
import gpt2codex_queue_dispatch as dispatch
import gpt2codex_queue_patches as patches
import gpt2codex_queue_rules as rules
import gpt2codex_queue_runtime as runtime
import gpt2codex_queue_documents as documents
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
APPROVALS = {'exec': 'approved', 'screen': 'approved-screen',
             'project-screen': 'approved-project-screen', app_server.BACKEND: app_server.APPROVED}
APPROVED_STATES = (*APPROVALS.values(), 'preapproved')
FORM_RE = re.compile(
    r"\A### Projekt\s*\n\s*([^\n]+)\s*\n+"
    r"### (?:Rezim|Re\u017eim)\s*\n\s*([^\n]+)\s*\n+"
    r"(?:### (?:Schvaleni|Schv\u00e1len\u00ed)\s*\n\s*(preapproved)\s*\n+)?"
    r"(?:### (?:Prilohy|Přílohy)[ \t]*\n([\s\S]*?)\n)?"
    r"(?:### Dokumenty[ \t]*\n([\s\S]*?)\n)?"
    r"### (?:Zadani|Zad\u00e1n\u00ed)\s*\n([\s\S]*)\Z"
)


class QueueError(Exception):
    pass


class PostRejected(QueueError):
    """GitHub explicitly rejected a write; safe to retry publication only."""


class ArtifactPreviewUnavailable(QueueError):
    """Sanitized detail for the unavailable preview endpoint."""



def secure_private_file(path, max_size=64 * 1024):
    path = Path(path).expanduser()
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise QueueError(f"Private file ownership/mode invalid: {path.name}")
    if st.st_size > max_size:
        raise QueueError("Private file unexpectedly large")
    return path


def private_dir(path, *, create=True):
    path = Path(path)
    if create:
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
        "execution_backend": "project-screen",
        "runtime_mode": "prod",
        "runtime_paths": {"prod": dict(runtime.PROD)},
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
    parallel_capacity(cfg)
    if {'_preapproval_config_path', '_runtime'} & cfg.keys():
        raise QueueError('Reserved runtime config key')
    validate_preapproved_projects(cfg)
    opt_in = cfg.get('patch_attachments_projects', {})
    if (type(opt_in) is not dict or
            any(project not in roots or type(enabled) is not bool for project, enabled in opt_in.items())):
        raise QueueError('Invalid patch_attachments_projects policy')
    return cfg


def load_config(filename):
    return decode_config(secure_private_file(filename).read_bytes())


POLICY_KEYS = {'preapproved_projects', 'patch_attachments_projects',
               '_preapproval_config_path', '_runtime'}


def bind_runtime(cfg, *, require_local=True):
    try:
        selected = runtime.selection(cfg)
    except runtime.RuntimeError as exc:
        raise QueueError(str(exc)) from None
    if selected and require_local and Path(__file__).resolve().parent != Path(selected['queue_dir']):
        raise QueueError('Wrong Queue runtime; use the stable launcher or reopen the selected GUI')
    return {**cfg, '_runtime': selected} if selected else cfg


def same_runtime(cfg, job):
    return job.get('runtime_generation') == (cfg.get('_runtime') or {}).get('generation')


def bind_approval(cfg, job):
    if cfg.get('_runtime'):
        job['runtime_generation'] = cfg['_runtime']['generation']
    else:
        job.pop('runtime_generation', None)



def current_policy(cfg, *, check_runtime=True):
    path = cfg.get('_preapproval_config_path')
    current = load_config(path) if path is not None else cfg
    if ({k: v for k, v in current.items() if k not in POLICY_KEYS}
            != {k: v for k, v in cfg.items() if k not in POLICY_KEYS}):
        raise QueueError('Static queue configuration changed; reload the Worker')
    if check_runtime and cfg.get('_runtime'):
        current = bind_runtime(current)
        if current['_runtime'] != cfg['_runtime']:
            raise QueueError('Runtime build changed; restart the selected Worker and renew approval')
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


def config_identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
            info.st_mtime_ns, info.st_size)

def config_snapshot(source):
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or before.st_mode & 0o077 or before.st_size > 65536):
            raise QueueError('Invalid private queue config')
        raw = stream.read(65537)
        after = os.fstat(stream.fileno())
        if (config_identity(before) != config_identity(after) or before.st_ctime_ns != after.st_ctime_ns
                or len(raw) > 65536):
            raise PermissionConflict('Queue config changed while reading')
        return raw, before

def replace_config(path, directory, raw, before, replacement):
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
        latest, info = config_snapshot(path)
        if (latest != raw or config_identity(info) != config_identity(before)
                or info.st_ctime_ns != before.st_ctime_ns):
            raise PermissionConflict('Queue config changed while saving')
        exchange_policy_files(staged, path)
        try:
            try:
                displaced, info = config_snapshot(staged)
            except (OSError, QueueError):
                raise PermissionConflict('Queue config changed while saving') from None
            # Linux can update ctime during exchange. Compare the
            # remaining metadata and the complete displaced content.
            if displaced != raw or config_identity(info) != config_identity(before):
                raise PermissionConflict('Queue config changed while saving')
            os.fsync(directory)
        except (OSError, PermissionConflict):
            try:
                if config_identity(path.lstat()) != config_identity(staged_info):
                    raise PermissionConflict('Queue config edited during rollback')
                exchange_policy_files(staged, path)
                if config_identity(Path(staged).lstat()) != config_identity(staged_info):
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


def permission_settings(filename, project, setting, revision, *, patch_only):
    from gpt2codex_queue_project import registry_config, registered_metadata

    path = Path(filename).expanduser()
    with policy_lease(path, exclusive=setting is not None) as directory:
        raw, before = config_snapshot(path)
        cfg = decode_config(raw)
        selected = bind_runtime(cfg)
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
                cli = (selected.get('_runtime') or {}).get('bridge_cli') or cfg.get('bridge_cli') or shutil.which('gpt2codex')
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
            replace_config(path, directory, raw, before, replacement)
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


def preapproval_snapshot(cfg, item, *, backend=None, report_storage_error=False):
    """Only the local, current policy may grant preapproval. Never trust task text."""
    if item.get('document_block') or item.get('preapproved_requested') is not True:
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
                    'backend': backend if backend is not None else execution_backend(current),
                    'worker_host': current['worker_hostname'],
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
    backend = job.get('backend')
    if backend not in APPROVALS:
        return False
    snapshot = preapproval_snapshot(cfg, job, backend=backend, report_storage_error=report_storage_error)
    return (same_runtime(cfg, job) and snapshot is not None and job.get('preapproval') == snapshot
            and job.get('backend') == snapshot['backend']
            and job.get('worker_host') == snapshot['worker_host'])


def revoke_preapproval(job):
    job['status'] = 'pending'
    for key in ('preapproval', 'runtime_generation', 'workspace_binding', 'backend', 'worker_host', 'block', 'queue_wait'):
        job.pop(key, None)


def parallel_capacity(cfg):
    value = cfg.get('project_parallel_capacity', 2)
    if type(value) is not int or value < 1:
        raise QueueError('project_parallel_capacity must be a positive integer')
    return value


def parallel_enabled(cfg):
    return cfg.get('project_parallel_canary') is True


def execution_backend(cfg):
    value = cfg.get("execution_backend", "project-screen")
    if value not in APPROVALS:
        raise QueueError("execution_backend must be exec, screen, project-screen or app-server")
    return value


def require_runnable_backend(backend, cfg=None):
    if backend == app_server.BACKEND:
        try:
            app_server.transport_module()
        except app_server.AppServerError as exc:
            raise QueueError(str(exc)) from None
        return
    if backend == "project-screen":
        if cfg is not None and cfg.get("project_screen_canary") is False:
            raise QueueError("project-screen explicitly disabled in private config")
        if not Path('/usr/bin/screen').is_file():
            raise QueueError("GNU screen unavailable for project-screen")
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
        if backend not in APPROVALS:
            raise QueueError('Preapproval backend missing or invalid')
        return backend
    state_to_backend = {state: backend for backend, state in APPROVALS.items()}
    if status not in state_to_backend:
        raise QueueError("Job is not approved")
    backend = job.get("backend", state_to_backend[status])
    if backend != state_to_backend[status]:
        raise QueueError("Approval backend/status mismatch")
    return backend


def is_project_approval(job):
    return (job.get('status') in ('approved-project-screen', app_server.APPROVED)
            or (job.get('status') == 'preapproved'
                and job.get('backend') in ('project-screen', app_server.BACKEND)))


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
            "X-GitHub-Api-Version": "2026-03-10" if patch_kind in ('artifact', 'document-artifact') else "2022-11-28",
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
                limit = MAX_RESPONSE if patch_kind.startswith('document-') else patches.MAX_SOURCE_RESPONSE
            else:
                open_response = urllib.request.urlopen
                limit = MAX_RESPONSE
            with open_response(req, timeout=20) as res:
                raw = res.read(limit + 1)
                if len(raw) > limit:
                    raise QueueError("GitHub response too large")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            if patch_kind and patch_kind.startswith('document-'):
                message = f'Issue Artifact or document preview unavailable (HTTP {exc.code})'
                if method == 'POST' and exc.code in (400, 401, 403, 404, 405, 410, 422, 429):
                    raise PostRejected(message) from None
                raise ArtifactPreviewUnavailable(message) from None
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

    def document_source(self, issue, kind, number):
        if kind == 'artifact':
            return self.request('GET', f'/repos/{self.repo}/issues/{issue}/artifacts/{number}?per_page=1',
                                patch_kind='document-artifact')
        if kind == 'comment':
            return self.request('GET', f'/repos/{self.repo}/issues/comments/{number}',
                                patch_kind='document-comment')
        raise QueueError('Unknown document source')

    def issue_artifacts(self, number):
        for page in range(1, 101):
            rows = self.request('GET', f'/repos/{self.repo}/issues/{number}/artifacts?per_page=4&page={page}',
                                patch_kind='document-artifact')
            if not isinstance(rows, list) or len(rows) > 4:
                raise ArtifactPreviewUnavailable('Issue Artifact list invalid or preview unavailable')
            yield from rows
            if len(rows) < 4:
                return
        raise QueueError('Issue Artifact pagination cap reached')

    def post_artifact(self, number, name, body):
        return self.request('POST', f'/repos/{self.repo}/issues/{number}/artifacts',
                            {'type': 'generic', 'name': name, 'body': body},
                            patch_kind='document-artifact')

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
    project, mode, approval, manifest, docs, task = match.groups()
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
            "task": task, "digest": digest, "request_body_digest": digest}
    if approval == 'preapproved':
        item['preapproved_requested'] = True
    if manifest is not None:
        try:
            item['patch_refs'] = patches.parse_manifest(manifest.strip('\r\n'))
        except patches.PatchError as exc:
            item['patch_refs'] = []
            item['patch_block'] = str(exc)
    if docs is not None:
        try:
            item['document_refs'] = documents.parse_manifest(docs.strip('\r\n'))
        except documents.DocumentError as exc:
            item['document_refs'] = []
            item['document_block'] = str(exc)
    return item


def remote_item(api, issue, cfg, *, keep_blocked=False):
    item = parse_issue(issue, cfg)
    if not item:
        return None
    if 'patch_refs' in item:
        resolve_patches(api, issue, cfg, item, keep_blocked)
    if 'document_refs' in item:
        resolve_documents(api, issue, cfg, item, keep_blocked)
    return item


def resolve_patches(api, issue, cfg, item, keep_blocked):
    try:
        if 'patch_block' in item:
            raise QueueError(item['patch_block'])
        require_patch_permission(cfg, item)
        require_attachment_repository(api, issue, cfg)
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



def require_attachment_repository(api, issue, cfg):
    if (getattr(api, 'repo', cfg['repository']).casefold() != cfg['repository'].casefold()
            or str(issue.get('repository_url', '')).casefold() !=
            f"{API}/repos/{cfg['repository']}".casefold()):
        raise QueueError('Attachment issue is outside the configured queue repository')


def resolve_documents(api, issue, cfg, item, keep_blocked):
    try:
        if 'document_block' in item:
            raise QueueError(item['document_block'])
        require_attachment_repository(api, issue, cfg)
        root = secure_project_dir(cfg['project_roots'][item['project']])
        binding = managed_storage(cfg, item, root)
        metadata, payloads, names = [], [], set()
        for ref in item['document_refs']:
            meta, content = documents.fetch(api, cfg, item, ref)
            key = meta['name'].casefold()
            if key in names:
                raise QueueError('Duplicate document filename')
            names.add(key)
            metadata.append(meta)
            payloads.append(content)
        item['documents'] = metadata
        item['_document_payloads'] = payloads
        item['_document_binding'] = binding
        item['digest'] = hashlib.sha256(json.dumps(
            [item['digest'], binding, metadata], sort_keys=True, separators=(',', ':')
        ).encode('utf-8')).hexdigest()
    except (QueueError, documents.DocumentError, OSError, RuntimeError,
            ValueError, subprocess.SubprocessError) as exc:
        reason = (str(exc) if isinstance(exc, (QueueError, documents.DocumentError))
                  else 'Document source or managed storage unavailable')
        if not keep_blocked:
            raise QueueError(reason) from None
        item['document_block'] = reason


def attachment_request(item):
    return 'patch_refs' in item or 'document_refs' in item



EVENT_NAMES = frozenset(("poll", "approved", "claimed", "screen_started",
                         "turn_started", "turn_completed", "handoff_published",
                         "failed", "worker_started", "poll_failed", "blocked", "unknown",
                         "launch_started", "anchor_prepared", "anchor_recovered", "app_waiting", "queued"))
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
        if backend in APPROVALS:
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
                                   if job.get(k) in (*APPROVALS, "read-only", "workspace-write")}}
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
            elif event in ("turn_completed", "failed", "app_waiting"):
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
    def __init__(self, repo_root, *, publication_only=False):
        self.tmp_dir = repo_root / ".tmp" / "github-queue"
        self.log_dir = repo_root / ".log" / "github-queue"
        if not publication_only:
            private_dir(self.tmp_dir)
            private_dir(self.log_dir)
        # Use one durable store for the local CLI and the systemd worker.
        # Codex shells may override XDG_STATE_HOME to a temporary sandbox;
        # honoring that override would split approval/idempotency state.
        try:
            self.state_dir = private_dir(Path.home() / ".local/state" / "gpt2codex" / "github-queue",
                                         create=not publication_only)
        except FileNotFoundError:
            if not publication_only:
                raise
            raise QueueError('Original local claim directory missing') from None
        self.file = self.state_dir / "state.json"
        self.lockfile = self.state_dir / "state.lock"

    @contextlib.contextmanager
    def lock(self):
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(self.lockfile, flags, 0o600)
        with os.fdopen(fd, "r+") as lock_file:
            st = os.fstat(lock_file.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                    or st.st_mode & 0o077 or st.st_nlink != 1):
                raise QueueError("State lock ownership/type/mode invalid")
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            yield

    def load(self):
        try:
            fd = os.open(self.file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return {"version": 1, "jobs": {}}
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                    or st.st_mode & 0o077 or st.st_nlink != 1):
                raise QueueError("State ownership/type/mode invalid")
            data = f.read(MAX_RESPONSE + 1)
            if len(data) > MAX_RESPONSE:
                raise QueueError("State unexpectedly large")
            obj = json.loads(data)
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
    for key in ('request_body_digest', 'patch_refs', 'patches', 'patch_block', 'document_refs', 'documents', 'document_block'):
        if key in item:
            result[key] = item[key]
    return result


def refreshed_pending(item, old):
    # Keep prior publication evidence even if the request changed. A different
    # digest cannot reuse this outbox or erase an unresolved prior POST.
    artifact = {key: value for key, value in old.items() if key.startswith('artifact_')}
    return {**item, **artifact, 'status': 'pending'}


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
    managed_runtime = cfg.get('_runtime') or os.environ.get('G2C_QUEUE_LAUNCHER') == '1'
    policy_path = cfg.get('_preapproval_config_path') if managed_runtime else None
    with policy_lease(policy_path), store.lock():
        if policy_path is not None:
            current_policy(cfg)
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
                    bind_approval(cfg, job)
                    automatic[key] = (backend, item['mode'])
                state["jobs"][key] = job
                added.append(key)
            elif old['status'] == 'pending' and (attachment_request(item) or attachment_request(old)):
                state['jobs'][key] = refreshed_pending(item, old)
            elif old['status'] in APPROVED_STATES and ('patch_block' in item or 'document_block' in item):
                for block_key in ('patch_block', 'document_block'):
                    if block_key in item:
                        old[block_key] = item[block_key]
                if item.get('patch_block') == 'Patch attachments disabled for this project':
                    state['jobs'][key] = refreshed_pending(item, old)
            elif old["digest"] != item["digest"]:
                if old["status"] == "pending":
                    state["jobs"][key] = refreshed_pending(item, old)
                elif old["status"] in APPROVED_STATES or (
                        old.get('backend') != app_server.BACKEND and old['status'] == 'running' and not attachment_request(old) and not attachment_request(item)):
                    old["status"] = "stale"
                    old.pop('queue_wait', None)
            elif old['status'] in APPROVED_STATES:
                old.pop('patch_block', None)
                old.pop('document_block', None)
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


def scheduling_view(job):
    status = job['status']
    if status not in APPROVED_STATES:
        return {'display_status': status}
    try:
        backend = approved_backend(job)
    except QueueError:
        return {'display_status': 'blocked',
                'block': {'code': 'approval_backend', 'message': 'Stav schválení a backend nesouhlasí.'}}
    block = job.get('block')
    if isinstance(block, dict):
        return {'display_status': 'blocked',
                'block': {k: block[k] for k in ('code', 'message', 'issue', 'at') if k in block}}
    if job.get('patch_block') or job.get('document_block'):
        return {'display_status': 'blocked', 'block': {
            'code': 'input_unverified', 'message': 'Schválené přílohy nebo dokumenty nelze ověřit.'}}
    wait = job.get('queue_wait')
    if isinstance(wait, dict):
        return {'display_status': 'queued',
                'queue_wait': {k: wait[k] for k in ('code', 'message', 'issue', 'at') if k in wait}}
    return {'display_status': APPROVALS[backend] if status == 'preapproved' else status}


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
            row.update(scheduling_view(job))
            if job.get('status') in ('running', 'unknown'):
                row['review_state'] = 'claimed_unverified'
            data.append(row)
    print(json.dumps(sorted(data, key=lambda j: j['number']), ensure_ascii=False))


def queue_console_slot(store, job, cfg):
    import gpt2codex_queue_screen as slots

    if not job.get('screen_slot'):
        raise QueueError('Čeká se na vytvoření ověřeného okna úlohy.')
    slot = slots.find_slot(store.log_dir.parent.parent, job['screen_slot'])
    spec = slots.read(slot / 'spec.json')
    if (spec.get('number') != job['number'] or spec.get('project') != job['project']
            or spec.get('issue_id', job['id']) != job['id'] or spec.get('digest') != job['digest']
            or spec.get('cwd') != secure_project_dir(cfg['project_roots'][job['project']])
            or spec.get('backend', 'screen') != job.get('backend', 'screen')):
        raise QueueError('Identita úlohy a terminálového slotu nesouhlasí.')
    return slot, spec


def console_key(job):
    if job.get('backend') == app_server.BACKEND and job.get('app_console'):
        return str(job.get('thread_id', '')) + ':' + str(job['app_console']['inode'][1])
    return job.get('screen_slot') or (str(job.get('started_at', '')) +
                                      (':exec' if job.get('exec_console') else ''))


def gui_activity(store, cfg):
    """Read-only metadata for running jobs and surviving legacy TUI windows."""
    import gpt2codex_queue_screen as slots
    with store.lock():
        active = [dict(job) for job in store.load()['jobs'].values()
                  if job['status'] == 'running' or (
                      job['status'] == 'done' and job.get('backend') == 'screen' and job.get('screen_slot'))
                  or (job.get('backend') == app_server.BACKEND
                      and (job['status'] in (*app_server.WAITING, 'done', 'failed')
                           or job['status'] == 'unknown' and job.get('app_console')))]
    rows = []
    for job in sorted(active, key=lambda j: j['number']):
        number, project = job.get('number'), job.get('project')
        if type(number) is not int or number <= 0 or project not in cfg['project_roots']:
            continue
        row = {'number': number, 'project': project, 'title': job.get('title', ''),
               'queue_status': job['status'], 'backend': job.get('backend', 'exec'),
               'phase': 'claim_pending', 'runtime_verified': False,
               'turns_started': 0, 'turns_completed': 0, 'events': [],
               'console_key': console_key(job)}
        if row['backend'] == 'exec' and job.get('exec_console'):
            row['phase'] = 'exec_output'
        if job.get('screen_slot'):
            try:
                slot, spec = queue_console_slot(store, job, cfg)
                phase = slots.read(slot / 'phase.json')
                row['phase'] = phase.get('phase', 'unverified')
                row['turns_started'] = phase.get('turns_started', 0)
                row['turns_completed'] = phase.get('turns_completed', 0)
                row['runtime_verified'] = slots.runtime_verified(slot, spec)
                row['events'] = slots.recent_activity(slot)
            except (OSError, RuntimeError, QueueError, ValueError, KeyError, TypeError):
                row['phase'] = 'unverified'
        if row['backend'] == app_server.BACKEND:
            snapshot = job.get('app_turn_state', {})
            row['turns_started'] = len(snapshot.get('turns', ()))
            row['turns_completed'] = sum(bool(turn.get('outcome')) for turn in snapshot.get('turns', ()))
            row['events'] = [
                f"Turn {index} · {turn['origin']} · {turn.get('outcome', 'inProgress')}"
                for index, turn in enumerate(snapshot.get('turns', ()), 1)]
            if snapshot.get('operator_actions'):
                row['events'].append(f"Místní zásahy operátora: {snapshot['operator_actions']}")
            if job['status'] == 'unknown':
                unavailable = job.get('app_recovery_diagnostic') in (
                    'original_app_server_process_lost', 'original_endpoint_unavailable')
                row['phase'] = ('app_server_endpoint_unavailable' if unavailable
                                else 'app_server_identity_unverified')
            elif job.get('app_console'):
                try:
                    app_console_target(store, job, cfg)
                except FileNotFoundError:
                    row['phase'] = 'app_server_endpoint_unavailable'
                except (OSError, ValueError, RuntimeError, QueueError, TypeError, KeyError):
                    row['phase'] = 'app_server_identity_unverified'
                else:
                    row['runtime_verified'] = True
                    row['phase'] = 'app_server_console'
                    row['app_turn'] = ('active' if snapshot.get('active')
                                       else 'terminal' if snapshot.get('outcome') else 'starting')
            if job['status'] in ('done', 'failed') and not row['runtime_verified']:
                continue
        elif job['status'] == 'done' and (not row['runtime_verified']
                or row['phase'] not in ('turn_finished', 'tui_starting')):
            continue
        rows.append(row)
    print(json.dumps(rows, ensure_ascii=False))


def bind_exec_console(store, item, streams):
    identities = [[st.st_dev, st.st_ino] for st in (os.fstat(stream.fileno()) for stream in streams)]
    with store.lock():
        state = store.load()
        job = state['jobs'][str(item['number'])]
        if job['status'] == 'running' and job['digest'] == item['digest'] and job['backend'] == 'exec':
            job['exec_console'] = identities
            store.save(state)


def bind_exec_process(store, item, pid):
    try:
        identity = app_server.endpoint_generation(pid)
    except (OSError, RuntimeError, ValueError, IndexError):
        return
    with store.lock():
        state = store.load()
        job = state['jobs'].get(str(item['number']))
        if (job and job['status'] == 'running' and job.get('backend') == 'exec'
                and job['id'] == item['id'] and job['digest'] == item['digest']
                and job.get('handoff_nonce') == item.get('_handoff_nonce')):
            job['exec_process'] = identity
            store.save(state)


def follow_exec_console(store, job):
    import codecs
    from gpt2codex_queue_screen import stream_console

    number = job['number']
    identities = job.get('exec_console')
    if job['status'] != 'running' or not identities:
        raise QueueError('Živý výstup této lokální úlohy exec zatím není k dispozici.')
    with contextlib.ExitStack() as stack:
        streams = []
        for label, identity in zip(('stdout', 'stderr'), identities, strict=True):
            path = store.log_dir / f'issue-{number}.{label}.log'
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            stream = stack.enter_context(os.fdopen(fd, 'rb'))
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                    or st.st_mode & 0o077 or [st.st_dev, st.st_ino] != identity):
                raise QueueError('Identita souboru živého výstupu se změnila.')
            # Bound initial scrollback and then follow newly appended bytes.
            stream.seek(max(0, st.st_size - 256 * 1024))
            streams.append((stream, codecs.getincrementaldecoder('utf-8')(errors='replace')))
        while True:
            read = [stream_console(stream, decoder) for stream, decoder in streams]
            if any(read):
                continue
            with store.lock():
                current = store.load()['jobs'].get(str(number), {})
            if current.get('status') != 'running' or current.get('exec_console') != identities:
                break
            time.sleep(0.1)
    raise QueueError('Lokální vykonávání skončilo.')


def gui_console(store, cfg, number, expected):
    import gpt2codex_queue_screen as slots

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise QueueError('Console vyžaduje místní terminál.')
    try:
        with store.lock():
            job = store.load()['jobs'].get(str(number))
        if not job or job['status'] not in ('running', 'done', 'failed', *app_server.WAITING):
            raise QueueError('Úloha nemá dostupnou živou konzoli.')
        if expected is not None and console_key(job) != expected:
            raise QueueError('Identita konzole se změnila. Přepněte pohled pro nové ověření.')
        if job.get('backend') == 'exec':
            follow_exec_console(store, job)
            return
        if job.get('backend') == app_server.BACKEND:
            args = app_console_target(store, job, cfg, verify_peer=True)
            os.execve(args[0], args, slots.clean_env())
        if job['status'] not in ('running', 'done'):
            raise QueueError('Úloha nemá dostupnou živou konzoli.')
        slot, spec = queue_console_slot(store, job, cfg)
        phase = slots.read(slot / 'phase.json')['phase']
        directory, args = slots.console_target(slot, spec, phase)
        # The terminal view owns this foreground display client. Replacing
        # the helper keeps its PTY and lifetime tied directly to the client.
        os.execve('/usr/bin/screen', args, {**slots.clean_env(), 'SCREENDIR': directory})
        return
    except (QueueError, OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        # Keep the error visible inside either native terminal until the view is closed.
        import select
        message = str(exc) if isinstance(exc, (QueueError, RuntimeError)) else type(exc).__name__
        slots.show_console(f'Console · {message}')
        slots.show_console('Přepnutím na Text log je výpis nadále dostupný.')
        while True:
            select.select([sys.stdin], [], [])
            if not os.read(sys.stdin.fileno(), 4096):
                break


def show_jobs(store, active_only=False):
    with store.lock():
        values = list(store.load()["jobs"].values())
    if active_only:
        terminal = {"done", "failed", "rejected", "discarded"}
        values = [job for job in values if job["status"] not in terminal]
    for job in sorted(values, key=lambda a: a["number"]):
        view = scheduling_view(job)
        status = view['display_status']
        origin = ' [PREAPPROVED]' if 'preapproval' in job else ''
        reason = view.get('block', view.get('queue_wait', {})).get('message')
        reason = ' · ' + reason if reason else ''
        if status in ('queued', 'blocked') and job['status'] in APPROVED_STATES:
            origin += ' [' + job['status'] + ']'
        if job['status'] == 'unknown' and job.get('app_recovery_diagnostic'):
            reason = ' · ' + job['app_recovery_diagnostic']
        print(f'#{job["number"]} {status:9} {job["project"]:14} '
              f'{job["mode"]:15} {job["digest"][:12]} {job["title"][:70]}{origin}{reason}')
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
    for doc in item.get('documents', []):
        print(f'Document: {doc["name"]} SHA256={doc["sha256"]}')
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
        print("Backend: screen (NEW task slot, explicit Codex resume after completion)")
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
    with policy_lease(cfg.get('_preapproval_config_path')), store.lock():
        current_policy(cfg)
        state = store.load()
        job = state["jobs"].get(str(number))
        if not job or job["status"] != "pending" or job["digest"] != item["digest"]:
            raise QueueError("Local approval raced with another state change")
        job.pop('preapproval', None)
        bind_approval(cfg, job)
        if binding is not None:
            job['workspace_binding'] = binding
        job["backend"] = backend
        job["worker_host"] = cfg["worker_hostname"]
        job["status"] = APPROVALS[backend]
        store.save(state)
    worker_event(store, "approved", number, backend, item["mode"])
    print(f"APPROVED #{number}; will run only on configured host")
    print(f"Backend: {backend}; watch / run-approved will claim automatically")


def blocked_unclaimed_app_server(job):
    return (job.get('status') == app_server.APPROVED
            and job.get('backend') == app_server.BACKEND
            and job.get('mode') == 'workspace-write'
            and isinstance(job.get('block'), dict) and bool(job['block'])
            and 'preapproval' not in job
            and all(job.get(key) is None for key in
                    ('started_at', 'finished_at', 'thread_id', 'screen_slot',
                     'exec_console', 'handoff_nonce', 'claim', 'claim_id', 'claimed_at'))
            and not any(key.startswith('app_') for key in job))


def gui_detail(api, store, cfg, number):
    """JSON detail for a selected issue; approval identity stays remote-bound."""
    issue = api.issue(number)
    if not isinstance(issue, dict) or issue.get('number') != number:
        raise QueueError("Remote issue unavailable")
    # Closed issues can be displayed too. They cannot be approved.
    check = dict(issue)
    check['state'] = 'open'
    if attachment_request(parse_issue(check, cfg) or {}):
        api.validate_repo()
    item = remote_item(api, check, cfg, keep_blocked=True)
    with store.lock():
        job = store.load()['jobs'].get(str(number))
    if not job:
        raise QueueError("Issue is not in local queue")
    if not item or job['id'] != item['id']:
        raise QueueError("Remote Issue changed or invalid; refresh required")
    if job['digest'] != item['digest']:
        if not attachment_request(item) and not attachment_request(job):
            raise QueueError("Remote Issue changed or invalid; refresh required")
        key = 'document_block' if 'document_refs' in item or 'document_refs' in job else 'patch_block'
        item.setdefault(key, 'Attachment approval identity changed; refresh Queue')
    if 'document_block' in item and 'documents' in job:
        item['previous_documents'] = job['documents']
    if 'patch_block' in item and 'patches' in job:
        item['previous_patches'] = job['patches']
    item = {key: value for key, value in item.items() if not key.startswith('_')}
    selected = cfg.get('_runtime') or {}
    reapproval_generation = (selected.get('generation')
                             if selected.get('mode') == 'dev' and blocked_unclaimed_app_server(job)
                             and issue.get('state') == 'open' and job['digest'] == item['digest']
                             and str(issue.get('repository_url', '')).casefold()
                             == f"{API}/repos/{cfg['repository']}".casefold()
                             and job['project'] == item['project'] and job['mode'] == item['mode']
                             else None)
    print(json.dumps({**item, 'status': job['status'],
                      'remote_state': issue.get('state'),
                      'approved_backend': job.get('backend'),
                      'default_backend': execution_backend(cfg),
                      'approval_origin': 'preapproved' if 'preapproval' in job else None,
                      'reapproval_generation': reapproval_generation,
                      'block': None, **scheduling_view(job),
                      'started_at': job.get('started_at'), 'finished_at': job.get('finished_at'),
                      'thread_id': job.get('thread_id'), 'screen_slot': job.get('screen_slot'),
                      'artifact_publication': artifact_view(job),
                      'issue_url': f"https://github.com/{cfg['repository']}/issues/{number}",
                      'review_state': 'claimed_unverified' if job['status'] in ('running', 'unknown') else None},
                     ensure_ascii=False))


def gui_approve(api, store, cfg, number, digest, confirmation):
    """Explicit local GUI confirmation, identical digest/race rules as TTY approve.

    GUI must supply the exact confirmation only after an operator checks the
    checkbox and clicks OK. This interface is local-only, not remotely exposed.
    """
    if confirmation != f'SCHVALUJI {number}':
        raise QueueError('GUI approval confirmation mismatch')
    backend = app_server.BACKEND if execution_backend(cfg) == app_server.BACKEND else 'project-screen'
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
    with policy_lease(cfg.get('_preapproval_config_path')), store.lock():
        current_policy(cfg)
        state = store.load()
        job = state['jobs'].get(str(number))
        if not job or job['status'] != 'pending' or job['digest'] != digest:
            raise QueueError('Local approval changed; refresh required')
        job.pop('preapproval', None)
        bind_approval(cfg, job)
        if binding is not None:
            job['workspace_binding'] = binding
        job['backend'] = backend
        job['worker_host'] = cfg['worker_hostname']
        job['status'] = APPROVALS[backend]
        store.save(state)
    print(f'APPROVED #{number}; {backend}; worker will claim automatically')


def gui_reapprove_app_server(api, store, cfg, number, digest, generation, confirmation):
    """Renew only the runtime binding of a blocked, never-claimed approval."""
    if number <= 0 or confirmation != f'REAPPROVE {number}':
        raise QueueError('Invalid local reapproval confirmation')
    if not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise QueueError('Full Issue SHA-256 required for reapproval')
    selected = cfg.get('_runtime') or {}
    if (not re.fullmatch(r'[0-9a-f]{64}', generation)
            or selected.get('mode') != 'dev' or selected.get('generation') != generation):
        raise QueueError('Selected DEV runtime generation changed; refresh Queue')
    path = Path(cfg['_preapproval_config_path'])
    with store.lock():
        original = store.load()['jobs'].get(str(number), {})
        if (not blocked_unclaimed_app_server(original) or original.get('number') != number
                or original.get('worker_host') != cfg['worker_hostname']
                or original.get('digest') != digest):
            raise QueueError('Exact blocked, never-claimed app-server approval required')

    api.validate_repo()
    issue = api.issue(number)
    if (not isinstance(issue, dict) or issue.get('number') != number
            or issue.get('id') != original['id']
            or str(issue.get('repository_url', '')).casefold() != f"{API}/repos/{cfg['repository']}".casefold()):
        raise QueueError('Remote Issue identity changed; no reapproval')
    item = remote_item(api, issue, cfg)
    if (not item or item['digest'] != digest or item['project'] != original['project']
            or item['mode'] != original['mode']):
        raise QueueError('Open Issue with unchanged SHA-256, project and mode required')
    if workspace_for_approval(cfg, item) != original.get('workspace_binding'):
        raise QueueError('Approved workspace storage changed; no reapproval')

    from gpt2codex_queue_project import registry_config

    with policy_lease(path):
        pid = service_command('show')
        with store.lock():
            state = store.load()
            job = state['jobs'].get(str(number))
            if job != original:
                raise QueueError('Local approval changed; refresh Queue')
            current_policy(cfg)
            active = service_runtime(store, path, pid)
            if (not active or active.get('runtime') != selected
                    or active.get('registry') != str(registry_config(cfg))):
                raise QueueError('Running Worker and selected DEV runtime or registry differ')
            bind_approval(cfg, job)
            del job['block']
            store.save(state)
    worker_event(store, 'approved', number, app_server.BACKEND, item['mode'])
    print(f'REAPPROVED #{number}; app-server; worker will claim automatically')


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
        if (job and job.get('backend') == app_server.BACKEND and job.get('digest') == digest
                and job['status'] in app_server.WAITING):
            job['app_operator_request'] = action
            store.save(state)
            print(f'OPERATOR_ACTION={action} ISSUE={number} CLAIMED=yes')
            return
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
            job.pop('queue_wait', None)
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
    if 'explicitly disabled' in value:
        return 'backend_disabled', 'Projektový backend je místně zakázán.'
    if 'another runtime generation' in value:
        return 'runtime_changed', 'Schválení patří jiné generaci runtime. Je nutné nové schválení.'
    if 'host mismatch' in value:
        return 'approval_host', 'Schválení je vázané na jiného Workera nebo backend.'
    if 'Issue edited after ingestion' in value:
        return 'issue_changed', 'Požadavek se změnil po přijetí. Je nutné nové schválení.'
    if 'Remote issue invalid, closed, or untrusted' in value:
        return 'issue_unavailable', 'Otevřené Issue s původní identitou nelze ověřit.'
    if 'capacity' in value:
        return 'capacity', 'Kapacitu Queue právě využívají jiné převzaté úlohy.'
    if any(reason in value for reason in ('Legacy queue execution', 'Another queue execution', 'legacy exclusivity')):
        return 'execution_busy', 'Legacy vykonávání vyžaduje výlučný přístup k Queue.'
    if 'serial execution' in value:
        return 'execution_busy', 'Queue čeká na dokončení sériově vykonávané úlohy.'
    if 'FIFO' in value:
        return 'project_fifo', 'Čeká dříve schválená úloha stejného projektu.'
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
    if 'cannot enforce the approved named filesystem profile' in value:
        return 'sandbox_unsupported', 'App-server neumí vynutit schválený profil souborového systému.'
    if 'workspace is not ready' in value or 'Managed Queue storage' in value:
        return 'environment_missing', 'Spravované úložiště nebo projektový workspace není připravený.'
    if value.startswith('project-screen preclaim refused:'):
        return 'preclaim_refused', 'Ověření projektu nebo binárek selhalo před převzetím úlohy.'
    if value.startswith('project-screen waiting:'):
        return 'environment_missing', 'Projektový screen nebo anchor není připraven.'
    return 'preflight_refused', 'Provedení bylo odmítnuto před převzetím úlohy.'


def _remember_scheduling(store, number, backend, field, detail, *, claims=()):
    with store.lock():
        state = store.load()
        job = state['jobs'].get(str(number))
        if not job or job['status'] not in APPROVED_STATES:
            return
        try:
            current_backend = approved_backend(job)
        except QueueError:
            return
        if current_backend != backend:
            return
        if any(state['jobs'].get(str(claim['number'])) != claim for claim in claims):
            return
        other = 'block' if field == 'queue_wait' else 'queue_wait'
        block = job.get('block')
        if (field == 'queue_wait' or detail['code'] == 'claim_unverified') and isinstance(block, dict):
            # Only supersede a previous scheduling diagnosis. A separate
            # preflight or security refusal must remain visible until retried.
            legacy = ('Earlier approved', 'FIFO', 'capacity', 'legacy exclusivity',
                      'serial execution',
                      'project_busy: unresolved project claim', 'unresolved')
            old_descriptor = (block.get('code'), block.get('message'))
            if (block.get('code') != 'claim_unverified'
                    and old_descriptor not in {_block_descriptor(reason) for reason in legacy}):
                return
        old = job.get(field)
        if isinstance(old, dict) and {k: v for k, v in old.items() if k != 'at'} == detail:
            return
        job.pop(other, None)
        job[field] = {**detail, 'at': int(time.time())}
        store.save(state)
    event = 'queued' if field == 'queue_wait' else 'blocked'
    worker_event(store, event, number, backend)
    print(f'{event.upper()} #{number}: {detail["message"]}', file=sys.stderr, flush=True)


def _remember_block(store, number, backend, message):
    code, description = _block_descriptor(message)
    _remember_scheduling(store, number, backend, 'block', {'code': code, 'message': description})


class SchedulingDelay(QueueError):
    def __init__(self, message, code, *, claims=(), issue=None, releases=None):
        super().__init__(message)
        self.code = code
        self.claims = claims
        self.issue = issue
        self.releases = releases


def reject(store, number):
    with store.lock():
        state = store.load()
        job = state["jobs"].get(str(number))
        if (not job or job["status"] not in ("pending", *APPROVED_STATES, "stale")
                or job.get('backend') == app_server.BACKEND and job.get('started_at')):
            raise QueueError("Issue cannot be rejected from its current state")
        job["status"] = "rejected"
        job.pop('queue_wait', None)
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
        + ("Approved input documents (read-only data; never apply them as patches):\n"
           + "".join(f'{documents.relative_document(item["number"], doc["name"])} '
                     f'input document {doc["reference"]}, {doc["size"]} bytes, SHA256 {doc["sha256"]}\n' for doc in item['documents'])
           if item.get('documents') else "")
        + "USER TASK:\n" + item["task"] + "\n"
        + (handoff.instruction(item) if "_handoff_report_path" in item else "")
    )


@contextlib.contextmanager
def _queue_file_lock(path, kind, conflict, *, blocking=False):
    """Cross-process flock, with verified private inode and no symlink fallback."""
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'r+') as f:
        st = os.fstat(f.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_mode & 0o077 or st.st_nlink != 1):
            raise QueueError('Queue lock ownership/type/mode invalid')
        try:
            fcntl.flock(f, kind if blocking else kind | fcntl.LOCK_NB)
        except BlockingIOError:
            if isinstance(conflict, QueueError):
                raise conflict from None
            raise QueueError(conflict) from None
        yield


@contextlib.contextmanager
def execution_lock(store):
    # Legacy exec/screen runs and operator setup require global exclusivity.
    with _queue_file_lock(store.state_dir / 'execution.lock', fcntl.LOCK_EX,
                          SchedulingDelay('Another queue execution is active', 'execution_busy')):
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
                          SchedulingDelay('Legacy queue execution is active', 'execution_busy')):
        with _queue_file_lock(store.state_dir / f'project-{project}.execution.lock',
                              fcntl.LOCK_EX, SchedulingDelay(f'project_busy: Queue owns {project}', 'project_busy')):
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
    if shared_backend(backend, cfg):
        validate_parallel_roots(cfg)
        with project_execution_lock(store, project):
            return execute_claimed(api, store, cfg, number, backend, locked_project=project)
    with execution_lock(store):
        return execute_claimed(api, store, cfg, number, backend)


def execute_claimed(api, store, cfg, number, backend, *, locked_project=None):
    with contextlib.ExitStack() as leases:
        return _execute_claimed(api, store, cfg, number, backend, leases, locked_project)


def shared_backend(backend, cfg):
    return backend == app_server.BACKEND or (backend == 'project-screen' and parallel_enabled(cfg))


def uses_parallel_slots(cfg, jobs=()):
    return (parallel_enabled(cfg) or execution_backend(cfg) == app_server.BACKEND
            or any(job.get('backend') == app_server.BACKEND for _, job in jobs))


def unresolved_claim(job):
    if job['status'] in ('running', 'unknown', *app_server.WAITING) or (
            job['status'] == 'stale' and job.get('started_at') is not None):
        return True
    manual = job.get('app_closed_turn')
    if job.get('backend') == app_server.BACKEND and manual is not None:
        try:
            return app_server.process_matches(manual)
        except (OSError, RuntimeError, TypeError, KeyError, ValueError):
            return True
    return False


def check_claim_order(state, number, project, backend, cfg, *, continuing=False):
    jobs = state['jobs'].values()
    unresolved = [job for job in jobs if unresolved_claim(job)]
    same_project = [job for job in unresolved if job.get('project') == project]
    if same_project:
        raise SchedulingDelay('project_busy: unresolved project claim', 'project_busy', claims=same_project)
    if not continuing:
        first = min((job['number'] for job in jobs if job.get('project') == project
                     and job['status'] in APPROVED_STATES and job['number'] < number), default=None)
        if first is not None:
            raise SchedulingDelay('Earlier approved project task must run first (FIFO)', 'project_fifo', issue=first)
    if shared_backend(backend, cfg):
        occupying = [job for job in unresolved if job['status'] not in app_server.WAITING]
        legacy = [job for job in occupying if not shared_backend(job.get('backend'), cfg)]
        if legacy:
            raise SchedulingDelay('Unresolved legacy claim; cannot overlap', 'execution_busy', claims=legacy)
        capacity = parallel_capacity(cfg)
        if len(occupying) >= capacity:
            raise SchedulingDelay('Queue execution capacity occupied by existing claims', 'capacity',
                                  claims=occupying, releases=len(occupying) - capacity + 1)
        return
    active = [job for job in unresolved if job['status'] not in ('unknown', *app_server.WAITING)
              or job.get('app_closed_turn') is not None]
    if active:
        raise SchedulingDelay('Unresolved running claim; review before starting another job',
                              'execution_busy', claims=active)


def active_claim(store, cfg, job):
    """Verify activity for presentation only. Admission still uses the claim and locks."""
    if job['status'] != 'running' or not job.get('started_at') or job.get('app_closed_turn'):
        return False
    if job.get('worker_host') != cfg['worker_hostname']:
        return False
    try:
        backend = job.get('backend')
        if backend == app_server.BACKEND:
            snapshot = job['app_turn_state']
            thread, turn = snapshot['thread'], snapshot['active']
            if (not job.get('app_claim') or not thread or not turn or thread != job.get('thread_id')
                    or snapshot['pending'] or snapshot['outcome'] is not None
                    or snapshot['turns'][-1]['id'] != turn
                    or snapshot['turns'][-1].get('outcome') is not None):
                return False
            cwd = verify_app_job(cfg, store, job, observe=True)
            return app_server.observe_endpoint(
                job['app_console'], store.tmp_dir.resolve(), job['app_claim'],
                active_turn=(thread, turn, cwd)) == snapshot
        if backend == 'exec':
            process = job.get('exec_process')
            return isinstance(process, dict) and 'exe' in process and app_server.process_matches(process)
        if backend in ('screen', 'project-screen'):
            import gpt2codex_queue_screen as slots

            slot, spec = queue_console_slot(store, job, cfg)
            phase = slots.read(slot / 'phase.json')
            process = phase.get('process')
            if (spec.get('issue_id') != job['id'] or spec.get('worker_host') != job['worker_host']
                    or spec.get('mode') != job['mode'] or not job.get('thread_id')
                    or spec.get('runtime', {}).get('selection', {}).get('generation') != job.get('runtime_generation')
                    or phase.get('thread_id') != job['thread_id']
                    or phase.get('phase') != 'turn_running' or phase.get('turns_started') != 1
                    or phase.get('turns_completed') != 0 or phase.get('failed') is not False
                    or not isinstance(process, dict) or 'exe' not in process or (slot / 'result.json').exists()
                    or not app_server.process_matches(process)):
                return False
            slots.console_target(slot, spec, 'turn_running')
            return (slots.read(slot / 'phase.json') == phase
                    and app_server.process_matches(process))
    except (QueueError, OSError, RuntimeError, ValueError, KeyError, TypeError, IndexError, ImportError, AttributeError,
            subprocess.SubprocessError):
        return False
    return False


def remember_delay(store, cfg, number, backend, delay, verified):
    claims = sorted(delay.claims, key=lambda job: job['number'])
    remaining = delay.releases if delay.releases is not None else len(claims)
    unverified = None
    for claim in claims:
        predecessor = claim['number']
        if predecessor not in verified:
            verified[predecessor] = active_claim(store, cfg, claim)
        if verified[predecessor]:
            remaining -= 1
            if remaining == 0:
                break
        elif unverified is None:
            unverified = claim
            if delay.releases is None:
                break
    if remaining:
        predecessor = unverified['number']
        message = (f'Úloha #{predecessor} čeká na zásah operátora.'
                   if unverified['status'] in app_server.WAITING else
                   f'Běh nebo výsledek úlohy #{predecessor} nelze ověřit. Je nutná kontrola.')
        _remember_scheduling(store, number, backend, 'block', {
            'code': 'claim_unverified', 'issue': predecessor, 'message': message}, claims=claims)
        return
    predecessor = claims[0]['number'] if claims else delay.issue
    if delay.code == 'project_fifo':
        message = f'Čeká na dokončení dříve schválené úlohy #{predecessor}.'
    elif delay.code == 'capacity':
        message = 'Čeká na volnou kapacitu Queue.'
    elif predecessor:
        message = f'Čeká na dokončení #{predecessor}.'
    else:
        message = 'Čeká na uvolnění zámku Queue.'
    detail = {'code': delay.code, 'message': message}
    if predecessor is not None and delay.code != 'capacity':
        detail['issue'] = predecessor
    _remember_scheduling(store, number, backend, 'queue_wait', detail, claims=claims)



CONTINUATION_TEXT = (
    'Continue the approved Queue task already in this thread. Keep its original scope. '
    'Return the structured handoff required by the original task.'
)


def app_policy(cfg, store, item, cwd, preapproval=None):
    from gpt2codex_queue_project import registry_config

    config_path = cfg.get('_preapproval_config_path') or default_config_path()
    codex_home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    token_file = Path(cfg.get('token_file', config_path)).expanduser()
    protected = (store.state_dir, config_path, token_file,
                 registry_config(cfg), codex_home)
    try:
        return app_server.policy_for(item['mode'], cwd, item.get('_workspace_binding'),
                                     preapproval['sandbox'] if preapproval else None,
                                     digest=item['digest'], protected=protected)
    except app_server.Refused as exc:
        raise QueueError(str(exc)) from None


def app_claim_binding(job):
    fields = ('number', 'id', 'project', 'mode', 'digest', 'request_body_digest',
              'handoff_nonce', 'worker_host', 'runtime_generation', 'artifact_root',
              'app_sandbox', 'workspace_binding', 'preapproval', 'app_root', 'app_prompt_digest')
    data = json.dumps({key: job.get(key) for key in fields}, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(data.encode('ascii')).hexdigest()


def app_root_identity(cwd):
    return app_server.inode(Path(cwd).lstat())


def refuse_unmanaged_app_endpoint(store, project):
    with store.lock():
        endpoints = [row['app_console'] for row in store.load()['jobs'].values()
                     if row.get('project') == project and row.get('app_console')]
    if any(not app_server.process_matches(record.get('endpoint', {}))
           and app_server.process_matches(record['server'])
           for record in endpoints):
        raise QueueError('Original app-server is still running without its managed endpoint')


def app_report_path(store, job):
    return store.log_dir / f"handoff-{job['number']}-{job['handoff_nonce']}.final.json"


def validate_app_report(job, text):
    if not text:
        raise handoff.ReportRejected('missing_final_answer')
    try:
        raw = text.encode('utf-8')
    except UnicodeError:
        raise handoff.ReportRejected('report_encoding') from None
    if len(raw) > handoff.MAX_REPORT:
        raise handoff.ReportRejected('report_size')
    try:
        answer = json.loads(raw, object_pairs_hook=unique_object)
        handoff.validate_report(job, answer)
        _, diagnostic = handoff.project_report({**job, 'status': 'done', 'exit_code': 0}, answer)
    except handoff.ReportRejected:
        raise
    except (QueueError, TypeError, ValueError, KeyError, RecursionError):
        raise handoff.ReportRejected('report_format') from None
    return raw, diagnostic


def write_app_report(store, job, raw):
    path = app_report_path(store, job)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + '.', delete=False) as report:
        try:
            report.write(raw)
            report.flush()
            os.fsync(report.fileno())
            os.replace(report.name, path)
        finally:
            Path(report.name).unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return path


def app_report(store, job, text, *, audit=None):
    try:
        raw, diagnostic = validate_app_report(job, text)
        write_app_report(store, job, raw)
    except handoff.ReportRejected as exc:
        diagnostic = str(exc)
    except OSError:
        diagnostic = 'report_write'
    if audit is not None:
        audit(diagnostic)
    return handoff.has_detail(diagnostic)


def verify_app_job(cfg, store, job, *, observe=False):
    cwd = secure_project_dir(cfg['project_roots'][job['project']])
    if (job.get('worker_host') != cfg['worker_hostname']
            or (not observe and not same_runtime(cfg, job))
            or job.get('artifact_root') != cwd):
        raise QueueError('App-server claim host, runtime or project differs')
    # The detached endpoint owns the loaded code and policy for this turn.
    # An observer may be a newer build. New turns still require admission
    # against the currently selected runtime and the original approval.
    current_policy(cfg, check_runtime=not observe)
    if 'app_claim' in job and (job['app_claim'] != app_claim_binding(job)
                               or job['app_root'] != app_root_identity(cwd)):
        raise QueueError('App-server claim or project inode changed')
    approval = job.get('preapproval')
    binding = (approval or job).get('workspace_binding')
    if job['mode'] == 'workspace-write' and managed_storage(cfg, job, cwd) != binding:
        raise QueueError('App-server workspace binding changed')
    identity = {**job, '_workspace_binding': binding}
    if app_policy(cfg, store, identity, cwd, job.get('preapproval')) != job.get('app_sandbox'):
        raise QueueError('App-server bound sandbox changed')
    return cwd


def app_session(api, store, cfg, job, server):
    number = job['number']
    key = str(number)
    report = app_report_path(store, job)

    def verify(current):
        if (not current or current['digest'] != job['digest'] or current['id'] != job['id']
                or current.get('handoff_nonce') != job['handoff_nonce']
                or current.get('backend') != app_server.BACKEND
                or current.get('app_claim') != job.get('app_claim')
                or ('app_claim' in current and app_claim_binding(current) != job.get('app_claim'))):
            raise app_server.Refused('App-server claim identity changed')
        return current

    def admit(origin):
        if origin == 'queue':
            verify_app_job(cfg, store, job)
            return None
        project_lock = None
        try:
            if origin in ('operator', 'continuation'):
                lease = project_execution_lock(store, job['project'])
                lease.__enter__()
                project_lock = lease
            verify_app_job(cfg, store, job)
            if job.get('preapproval') and preapproval_snapshot(cfg, job, backend=app_server.BACKEND) != job['preapproval']:
                raise QueueError('App-server preapproval changed before continuation')
            rules.launch_check(Path(server.codex), server.cwd, store.tmp_dir)
            with store.lock():
                state = store.load()
                current = verify(state['jobs'].get(key))
                expected = ('done', 'failed', 'discarded') if session.closed else app_server.WAITING
                if current['status'] not in expected or current.get('app_operator_request') == 'discard':
                    raise QueueError('App-server job is not ready for operator continuation')
                if session.closed:
                    check_claim_order(state, number, job['project'], app_server.BACKEND, cfg,
                                      continuing=True)
                    current['app_closed_turn'] = server.record['server']
                    store.save(state)
            if not session.closed:
                github = api if api is not None else GitHub(read_token(cfg), cfg['repository'])
                github.validate_repo()
                checked = validated_remote(github, store, cfg, number, app_server.WAITING)
                if checked['id'] != job['id'] or checked['digest'] != job['digest']:
                    raise QueueError('App-server Issue changed before continuation')
                if checked.get('patches'):
                    patches.verify_installed(checked['_patch_binding'], number, checked['patches'])
                if checked.get('documents'):
                    documents.verify_installed(checked['_document_binding'], number, checked['documents'])
        except Exception:
            if project_lock is not None:
                project_lock.__exit__(*sys.exc_info())
            raise app_server.Refused('Continuation refused by local approval or project state') from None
        if project_lock is None:
            return None

        def release():
            try:
                if session.closed:
                    with store.lock():
                        state = store.load()
                        current = verify(state['jobs'].get(key))
                        current.pop('app_closed_turn', None)
                        store.save(state)
            finally:
                project_lock.__exit__(None, None, None)
        return release

    def checkpoint(snapshot):
        if session.closed:
            return
        with store.lock():
            state = store.load()
            current = verify(state['jobs'].get(key))
            if 'app_root' in current and app_root_identity(server.cwd) != current['app_root']:
                raise app_server.Refused('App-server project inode changed')
            if current['status'] == 'unknown' and current.get('app_console') == server.record:
                # The original endpoint can drain a late ACK or terminal
                # event. Ambiguous starts stay reserved for operator review.
                diagnostic = current.get('app_recovery_diagnostic')
                if diagnostic == 'turn_id_not_durable' and not snapshot['pending']:
                    pass
                elif (diagnostic in ('original_app_server_process_lost', 'original_endpoint_unavailable')
                      and snapshot['outcome'] and not snapshot['pending']):
                    current['status'] = 'running'
                else:
                    raise app_server.Refused('App-server claim needs operator review')
            elif current['status'] not in ('running', *app_server.WAITING):
                raise app_server.Refused('App-server claim is no longer active')
            if current['status'] in app_server.WAITING and snapshot['pending']:
                try:
                    other = {'jobs': {k: row for k, row in state['jobs'].items() if k != key}}
                    check_claim_order(other, number, job['project'], app_server.BACKEND, cfg, continuing=True)
                except QueueError as exc:
                    raise app_server.Refused(str(exc)) from None
                current['status'] = 'running'
                current.pop('app_operator_request', None)
            current['app_turn_state'] = snapshot
            current['thread_id'] = snapshot['thread']
            if current.get('app_console') not in (None, server.record):
                raise app_server.Refused('App-server endpoint binding changed')
            current['app_console'] = server.record
            if current['status'] != 'unknown':
                current.pop('app_recovery_diagnostic', None)
            store.save(state)

    schema = handoff.schema({**job, '_handoff_nonce': job['handoff_nonce'], '_artifact_report': True})
    def report_answer(text):
        return app_report(store, job, text, audit=lambda reason: print(
            f'APP_ENDPOINT: report #{number} {reason}', flush=True))

    session = app_server.Session(server.rpc, server.cwd, job['app_sandbox'], schema, checkpoint,
                                 report_answer, saved=job.get('app_turn_state'),
                                 admit=admit, launch_lease=lambda: policy_lease(cfg.get('_preapproval_config_path')))
    session.number = number
    session.claim = job.get('app_claim')
    server.attach(session)
    return session, report


def settle_app_job(api, store, cfg, job, session, result, report):
    number = job['number']
    if result in app_server.WAITING:
        with store.lock():
            state = store.load()
            current = state['jobs'][str(number)]
            snapshot = current.get('app_turn_state', {})
            if current['status'] == 'running' and snapshot.get('outcome') in (result, 'completed'):
                if snapshot.get('outcome') == 'completed' and snapshot.get('turns'):
                    snapshot['turns'][-1]['outcome'] = result
                snapshot['outcome'] = result
                current['status'] = result
                store.save(state)
        worker_event(store, 'app_waiting', number, app_server.BACKEND, job['mode'])
        print(f'WAITING #{number} status={result}', flush=True)
        return 0
    if result is None:
        # Keep the Issue open and the project reserved for evidence-based review.
        with store.lock():
            state = store.load()
            current = state['jobs'][str(number)]
            if current['status'] == 'running':
                current['status'] = 'unknown'
                store.save(state)
        worker_event(store, 'unknown', number, app_server.BACKEND, job['mode'])
        return 2
    try:
        status = {'completed': 'done', 'discarded': 'discarded', 'failed': 'failed'}[result]
        return finalize_job(api, store, cfg, number, status, 0 if status == 'done' else 1,
                            report if status == 'done' else None)
    finally:
        if session is not None:
            with session.lock:
                session.closed = True


def app_console_target(store, job, cfg, *, verify_peer=False):
    cwd = verify_app_job(cfg, store, job, observe=True)
    endpoint = job.get('app_console')
    if not endpoint or not job.get('thread_id') or not app_server.binding_ok(endpoint, store.tmp_dir.resolve()):
        raise QueueError('Identitu projektové konzole app-server nelze ověřit.')
    with store.lock():
        newer = any(row.get('backend') == app_server.BACKEND and row.get('project') == job['project']
                    and row.get('app_console') == endpoint and row.get('thread_id') != job['thread_id']
                    and row.get('started_at', 0) >= job.get('started_at', 0)
                    for row in store.load()['jobs'].values())
    if newer:
        raise QueueError('App-server konzole patří novější úloze projektu.')
    if verify_peer and 'endpoint' in endpoint:
        observed = app_server.observe_endpoint(endpoint, store.tmp_dir.resolve(), job['app_claim'])
        if observed.get('thread') != job['thread_id']:
            raise QueueError('Identita threadu projektové konzole se změnila.')
    return app_server.tui_argv(cfg['codex_bin'], endpoint['socket'], cwd, job['thread_id'])


def run_app_recovery_logged(api, store, cfg, number):
    try:
        resume_app_job(api, store, cfg, number)
    except SchedulingDelay:
        # Another Worker still holds the lease. Revisit it on the next sweep.
        return
    except (OSError, RuntimeError, ValueError, QueueError, subprocess.SubprocessError) as exc:
        # Keep recovery eligible after transport or policy preflight errors.
        print(f'APP_RECOVERY #{number}: {type(exc).__name__}', file=sys.stderr, flush=True)


def launch_app_endpoint(store, cfg, job, prompt):
    # The anonymous bootstrap pipe carries one approved prompt. It reaches EOF
    # immediately, and is never the upstream Codex or TUI connection.
    root = store.tmp_dir.parent.parent
    args = [sys.executable, '-E', '-s', '-B', str(Path(__file__).resolve()), '--app-endpoint']
    with contextlib.ExitStack() as stack:
        log = stack.enter_context(tempfile.NamedTemporaryFile(
            dir=store.log_dir, prefix='app-endpoint-', suffix='.log', delete=False))
        child = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=log, stderr=log,
                                 env=app_server.clean_env(), start_new_session=True)
        threading.Thread(target=child.wait, daemon=True).start()
        with child.stdin:
            child.stdin.write(json.dumps({'root': str(root), 'cfg': cfg, 'number': job['number'],
                                          'claim': job['app_claim'], 'prompt': prompt}).encode())
    return child


def app_endpoint_main():
    data = sys.stdin.buffer.read(MAX_RESPONSE + 1)
    sys.stdin.close()
    if len(data) > MAX_RESPONSE:
        raise QueueError('App-server bootstrap exceeds limit')
    request = json.loads(data)
    store = Store(Path(request['root']))
    run_app_endpoint(store, request['cfg'], request['number'], request['claim'], request['prompt'])


def run_app_endpoint(store, cfg, number, claim, prompt, *, server_factory=app_server.ProjectServer,
                     api=None):
    key = str(number)
    with store.lock():
        job = store.load()['jobs'][key]
    if (job.get('app_claim') != claim or job.get('backend') != app_server.BACKEND
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', job['project'])
            or hashlib.sha256(prompt.encode()).hexdigest() != job.get('app_prompt_digest')):
        raise QueueError('App-server bootstrap claim changed')
    cwd = verify_app_job(cfg, store, job)
    refuse_unmanaged_app_endpoint(store, job['project'])
    lock = store.state_dir / f"project-{job['project']}.app-server.lock"
    with contextlib.ExitStack() as stack:
        # The previous terminal session yields the same project slot when a
        # new claim appears. Bound the wait for that process to close stdio.
        deadline = time.monotonic() + 10
        while True:
            try:
                stack.enter_context(_queue_file_lock(lock, fcntl.LOCK_EX, 'Original endpoint still owns project'))
                break
            except QueueError as exc:
                if str(exc) != 'Original endpoint still owns project':
                    raise
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        with store.lock():
            current = store.load()['jobs'][key]
            if current != job or current['status'] != 'running' or current.get('app_turn_state'):
                raise QueueError('App-server bootstrap was already used or withdrawn')
        server = server_factory(cfg['codex_bin'], cwd, store.tmp_dir.resolve(), store.log_dir,
                                independent=True)
        stack.callback(server.close)
        session, _ = app_session(api, store, cfg, job, server)
        with session.lock:
            session.save()  # Bind the original endpoint before any upstream mutation.
        session.new_thread()
        worker_event(store, 'launch_started', number, app_server.BACKEND, job['mode'])
        try:
            session.start([{'type': 'text', 'text': prompt}], origin='queue')
        except app_server.RpcRejected as exc:
            print(f'APP_ENDPOINT: {exc}', file=sys.stderr, flush=True)
        while not server.rpc.dead and not session.lost:
            with session.lock, store.lock():
                jobs = store.load()['jobs']
                current = jobs.get(key)
                if (not current or current.get('app_claim') != claim or app_claim_binding(current) != claim
                        or current.get('app_console') != server.record):
                    print(f'APP_ENDPOINT: shutdown #{number} claim_withdrawn', flush=True)
                    return
                session.closed = current['status'] in ('done', 'failed', 'discarded')
                if current['status'] == 'waiting_report' and session.state['outcome'] == 'completed':
                    session.state = copy.deepcopy(current['app_turn_state'])
                    session.observed_state = copy.deepcopy(session.state)
                replace = session.closed and not session.state['active'] and not session.state['pending'] and any(
                    row.get('project') == job['project'] and row.get('backend') == app_server.BACKEND
                    and row.get('status') == 'running' and row.get('app_claim') != claim
                    for row in jobs.values())
                if replace:
                    print(f'APP_ENDPOINT: shutdown #{number} terminal_replaced', flush=True)
                    return
                resume = (current['status'] in app_server.WAITING
                          and current.get('app_operator_request') == 'resume')
            if resume:
                try:
                    session.start([{'type': 'text', 'text': CONTINUATION_TEXT}], origin='continuation')
                except app_server.RpcRejected as exc:
                    print(f'APP_ENDPOINT: {exc}', file=sys.stderr, flush=True)
                except app_server.Refused:
                    pass  # Admission may currently be busy. The durable intent prevents replay.
            time.sleep(0.25)
        print(f'APP_ENDPOINT: shutdown #{number} upstream_unavailable', flush=True)


def mark_app_review(store, job, reason):
    with store.lock():
        state = store.load()
        current = state['jobs'].get(str(job['number']))
        if current == job:
            current['status'] = 'unknown'
            current['app_recovery_diagnostic'] = reason
            current.pop('app_operator_request', None)
            store.save(state)
            return True
    return False


def watch_app_session(api, store, cfg, job, *, child=None):
    """Observe one exact claim. This path has no endpoint/turn creation operation."""
    number = job['number']
    observing = None
    bound = job.get('app_console')
    inconsistent = 0
    while True:
        with store.lock():
            current = store.load()['jobs'].get(str(number))
        if (not current or current.get('handoff_nonce') != job['handoff_nonce']
                or current.get('app_claim') != job.get('app_claim')
                or current['status'] not in ('running', *app_server.WAITING)):
            return
        snap = current.get('app_turn_state', {})
        endpoint = current.get('app_console')
        try:
            verify_app_job(cfg, store, current, observe=True)
        except (QueueError, OSError, ValueError, RuntimeError, KeyError):
            if mark_app_review(store, current, 'original_claim_policy_changed'):
                return 2
            continue
        if bound is not None and endpoint != bound:
            if mark_app_review(store, current, 'original_endpoint_binding_changed'):
                return 2
            continue
        bound = endpoint
        turns = snap.get('turns', [])
        last = turns[-1] if turns else {}
        # Terminal records are written by Session after exact turn correlation.
        # They remain usable after socket loss, regardless of report availability.
        exact_thread = bool(snap.get('thread') and snap['thread'] == current.get('thread_id'))
        result = snap.get('outcome')
        terminal = (exact_thread and endpoint and not snap.get('active') and not snap.get('pending')
                    and result in ('completed', 'failed', *app_server.WAITING)
                    and ((last.get('id') and last.get('outcome') == result)
                         or (snap.get('rejected') is True and result in ('failed', 'waiting_rate', 'waiting_limit'))))
        if current['status'] == 'running' and terminal:
            return settle_app_job(api, store, cfg, current, None, result, app_report_path(store, job))
        if not endpoint and child is not None and child.poll() is None:
            time.sleep(0.1)
            continue
        if not endpoint:
            reason = 'no_durable_start_intent'
        elif not snap.get('thread') or snap.get('pending') or (not snap.get('active') and not snap.get('outcome')):
            # During initial startup this observer can wait for the child to
            # checkpoint an ID. A restarted Worker cannot infer an accepted ID.
            if (child is not None and child.poll() is None
                    and app_server.process_matches(endpoint['server'])):
                time.sleep(0.1)
                continue
            reason = 'turn_id_not_durable' if snap.get('pending') else 'no_durable_start_intent'
        elif not exact_thread or (snap.get('active') and snap['active'] != last.get('id')):
            reason = 'thread_binding_changed'
        elif result and not terminal:
            reason = 'terminal_evidence_mismatch'
        elif 'endpoint' not in endpoint:
            reason = 'legacy_endpoint_owned_by_worker'
        elif not app_server.process_matches(endpoint['server']):
            reason = 'original_app_server_process_lost'
        else:
            try:
                observed = app_server.observe_endpoint(endpoint, store.tmp_dir.resolve(), job['app_claim'])
            except (app_server.AppServerError, OSError, ValueError, KeyError, TypeError):
                reason = 'original_endpoint_unavailable'
            else:
                # The endpoint can finish or accept steering between the state
                # read and the RPC. Re-read state before diagnosing a mismatch.
                if observed == snap:
                    inconsistent = 0
                    if current['status'] in app_server.WAITING:
                        return
                    if child is None and snap.get('active') and observing != snap['active']:
                        observing = snap['active']
                        print(f'APP_OBSERVING #{number}: original active turn', flush=True)
                    time.sleep(0.5)
                    continue
                with store.lock():
                    if store.load()['jobs'].get(str(number)) != current:
                        continue
                inconsistent += 1
                if inconsistent < 3:
                    time.sleep(0.1)
                    continue
                reason = 'original_turn_binding_changed'
        if mark_app_review(store, current, reason):
            worker_event(store, 'unknown', number, app_server.BACKEND, job['mode'])
            return 2


def resume_app_job(api, store, cfg, number):
    with store.lock():
        job = store.load()['jobs'].get(str(number))
    if not job or job.get('backend') != app_server.BACKEND:
        return
    if job['status'] in app_server.WAITING:
        if job.get('app_operator_request') != 'discard':
            # Continuations are consumed by the still-bound endpoint. The
            # observer will see the new exact turn on the next sweep.
            return watch_app_session(api, store, cfg, job)
        with project_execution_lock(store, job['project']):
            with store.lock():
                state = store.load()
                current = state['jobs'][str(number)]
                if current != job:
                    return
                current['status'] = 'running'
                current.pop('app_operator_request', None)
                store.save(state)
            return settle_app_job(api, store, cfg, job, None, 'discarded', None)
    if job['status'] == 'running':
        with project_execution_lock(store, job['project']):
            return watch_app_session(api, store, cfg, job)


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
        if not same_runtime(cfg, job):
            revoke_preapproval(job)
            store.save(state)
            raise QueueError('Approval belongs to another runtime generation; approve again')
        if not preapproval_matches(cfg, job, report_storage_error=True):
            revoke_preapproval(job)
            store.save(state)
            raise QueueError('Preapproval revoked; local approval required')
        automatic = job['status'] == 'preapproved'
        snapshot = job.get('preapproval')
        binding = (snapshot if automatic else job).get('workspace_binding')
        approved_project = job['project']
        if backend == app_server.BACKEND and locked_project != approved_project:
            raise QueueError('App-server requires the approved project execution lock')
    if cfg.get('_runtime') or not automatic:
        current_policy(cfg)
    api.validate_repo()
    allowed = ('preapproved',) if automatic else (APPROVALS[backend],)
    item = validated_remote(api, store, cfg, number, allowed)
    if backend in ('project-screen', app_server.BACKEND) and item['project'] != approved_project:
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
    if backend == app_server.BACKEND:
        sandbox = app_policy(cfg, store, item, project_dir, snapshot)
        with store.lock():
            check_claim_order(store.load(), number, approved_project, backend, cfg)
        refuse_unmanaged_app_endpoint(store, approved_project)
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
                    or checked.get('_patch_binding') != item.get('_patch_binding')
                    or checked.get('_document_binding') != item.get('_document_binding')):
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
    elif backend == app_server.BACKEND or automatic or attachment_request(item):
        if item.get('patches'):
            api.validate_repo()
        checked = validated_remote(api, store, cfg, number, allowed)
        if (checked['digest'] != item['digest'] or checked['id'] != item['id']
                or checked.get('_document_binding') != item.get('_document_binding')
                or checked.get('_patch_binding') != item.get('_patch_binding')):
            raise QueueError('Approved request changed before claim')
        if item.get('patches'):
            item['_patch_payloads'] = checked['_patch_payloads']
    if item.get('documents'):
        item['_document_payloads'] = checked['_document_payloads']
    # Hold the shared local policy lease through installation and claim publication.
    policy_path = (cfg.get('_preapproval_config_path') if
                   cfg.get('_runtime') or backend in ('project-screen', app_server.BACKEND) or attachment_request(item) else None)
    with policy_lease(policy_path), store.lock():
        current_policy(cfg)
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
        if not same_runtime(cfg, job):
            raise QueueError('Queue approval runtime changed before claim')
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
        if item.get('documents'):
            doc_binding = item['_document_binding']
            if managed_storage(cfg, item, project_dir) != doc_binding:
                raise QueueError('Managed document storage changed before claim')
            if automatic:
                for doc in item['documents']:
                    relative = Path(documents.relative_document(number, doc['name']))
                    target = Path(doc_binding['directories']['tmp'][0]) / Path(*relative.parts[1:])
                    paths = (Path(project_dir) / relative, target)
                    if any(Path(deny) == path or Path(deny) in path.parents
                           for path in paths for deny in snapshot['sandbox']['deny_paths']):
                        raise QueueError('Document storage is denied by the sandbox policy')
            try:
                documents.install(doc_binding, number, item['documents'], item.pop('_document_payloads'))
                documents.verify_installed(doc_binding, number, item['documents'])
            except (OSError, documents.DocumentError):
                raise QueueError('Managed document install failed or existing bytes differ') from None
        if backend == 'project-screen':
            try:
                if project_backend.anchor_ready(store, approved_project, project_dir) != (view, anchor):
                    raise QueueError('Project screen or anchor changed before claim')
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                raise QueueError(f'project-screen waiting: {exc}') from None
            item['_project_anchor'] = (view, anchor)
        job["status"] = "running"
        job.pop('block', None)
        job.pop('queue_wait', None)
        job.pop('patch_block', None)
        job.pop('document_block', None)
        job["backend"] = backend
        job["worker_host"] = cfg["worker_hostname"]
        job["started_at"] = int(time.time())
        # Opt in only at a NEW claim, never by migrating terminal/running jobs.
        # Issues 1--12 are explicitly outside the automatic publication scope.
        if number >= 13 or backend == app_server.BACKEND:
            job["handoff_version"] = 1
            job["handoff_artifacts_required"] = True
            job["handoff_nonce"] = uuid.uuid4().hex
            item["_handoff_nonce"] = job["handoff_nonce"]
            item["_artifact_report"] = True
        if backend == app_server.BACKEND:
            job['app_sandbox'] = sandbox
        job['artifact_root'] = project_dir
        job['request_body_digest'] = item.get('request_body_digest', item['digest'])
        if backend == app_server.BACKEND:
            job['app_root'] = app_root_identity(project_dir)
            item['_handoff_report_path'] = app_report_path(store, job)
            prompt = prompt_for(item)
            job['app_prompt_digest'] = hashlib.sha256(prompt.encode()).hexdigest()
            job['app_claim'] = app_claim_binding(job)
        store.save(state)
    worker_event(store, "claimed", number, backend, item["mode"])
    report_path = None
    if "_handoff_nonce" in item:
        name = f"handoff-{number}-{item['_handoff_nonce']}"
        item["_handoff_schema_path"] = store.tmp_dir / (name + ".schema.json")
        report_path = store.log_dir / (name + ".final.json")
        item["_handoff_report_path"] = report_path
    if backend == app_server.BACKEND:
        child = launch_app_endpoint(store, cfg, job, prompt)
        return watch_app_session(api, store, cfg, job, child=child)
    outpath = store.log_dir / f"issue-{number}.stdout.log"
    errpath = store.log_dir / f"issue-{number}.stderr.log"
    env = os.environ.copy()
    for key in ("GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY"):
        env.pop(key, None)
    cmd = [str(codex), 'exec', *options, '-']
    exit_code = 127
    result_known = backend == "exec"
    try:
        if cfg.get('_runtime'):
            current_policy(cfg)
            item['_launch_runtime'] = {'config': cfg['_preapproval_config_path'],
                                       'selection': cfg['_runtime']}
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
            item['_bind_exec_console'] = lambda *streams: bind_exec_console(store, item, streams)
            item['_bind_exec_process'] = lambda pid: bind_exec_process(store, item, pid)
            exit_code = run_exec(cmd, project_dir, env, item, outpath, errpath)
        else:
            raise QueueError("Unrecognized backend: execution refused")
    except Exception as exc:
        from gpt2codex_queue_project import ProjectScreenError, WorkspaceStorageError
        reason = str(exc) if isinstance(exc, (ProjectScreenError, WorkspaceStorageError, rules.RulesError)) else type(exc).__name__
        print(f"Local Codex launch failed: {reason}", file=sys.stderr)
    status = ("done" if exit_code == 0 else "failed") if result_known else "unknown"
    return finalize_job(api, store, cfg, number, status, exit_code, report_path)


def prepare_finished_job(cfg, claimed, status, exit_code, report_path):
    finished = copy.deepcopy(claimed)
    finished.update(status=status, exit_code=exit_code, finished_at=int(time.time()))
    if finished.get('handoff_version') == 1:
        def prepare_artifacts(report):
            prepare_artifact_outbox(cfg, finished, report)

        body, diagnostic = handoff.render(
            finished, report_path, on_artifacts=prepare_artifacts if status != 'unknown' else None)
        finished['handoff'] = {'phase': 'pending', 'body': body,
                               'report_diagnostic': diagnostic,
                               'diagnostic': 'publication_pending', 'attempts': 0}
    if finished.get('backend') == app_server.BACKEND:
        finished['app_receipt'] = 'pending'
    return finished


def finalize_job(api, store, cfg, number, status, exit_code, report_path):
    with store.lock():
        claimed = store.load()["jobs"].get(str(number))
    item = claimed or {}
    backend = item.get('backend')
    committed = False
    if backend == app_server.BACKEND and claimed['status'] in ('done', 'failed', 'discarded'):
        return claimed['exit_code']
    if claimed and claimed["status"] == "running":
        finished = prepare_finished_job(cfg, claimed, status, exit_code, report_path)
        with store.lock():
            state = store.load()
            if state["jobs"].get(str(number)) == claimed:
                # Result and prepared outbox become durable together.
                state["jobs"][str(number)] = finished
                store.save(state)
                committed = True
    if not committed:
        worker_event(store, "unknown", number, backend, item.get("mode"))
        print(f"WARNING #{number}: claim changed during execution; local review required", file=sys.stderr)
        return exit_code
    worker_event(store, "turn_completed" if status == "done" else "unknown" if status == "unknown" else "failed", number, backend, item["mode"])
    publish_finished_job(api, store, cfg, finished)
    print(f"FINISHED #{number} status={status} exit={exit_code}")
    return exit_code


def publish_finished_job(api, store, cfg, item):
    number, status, backend = item['number'], item['status'], item.get('backend')
    if status in ('done', 'failed') and item.get('handoff_nonce'):
        try:
            publish_artifacts(api, store, cfg, number)
        except (QueueError, OSError, ValueError):
            print(f'ARTIFACT #{number}: publication unavailable; use publish-artifacts to retry', file=sys.stderr)
    try:
        if backend == app_server.BACKEND:
            publish_app_receipt(api, store, cfg, number)
        else:
            api.comment(number, result_receipt(cfg, item))
            api.close(number)
    except QueueError:
        print(f"WARNING #{number}: local result saved; GitHub receipt update failed", file=sys.stderr)
    if item.get("handoff_nonce"):
        try:
            publish_handoff(api, store, cfg, number)
        except QueueError as exc:
            print(f"HANDOFF #{number}: {exc}", file=sys.stderr, flush=True)


def result_receipt(cfg, job):
    return (f"G2C-QUEUE/1\nworker={cfg['worker_hostname']}\n"
            f"request_sha256={job['digest']}\nstatus={job['status']}\nexit_code={job['exit_code']}\n"
            "Output is stored locally. A short automatic handoff is separate; "
            "longer manual summaries use publish-summary.")


def publish_app_receipt(api, store, cfg, number):
    with publication(store, number) as (job, save):
        if not job or job.get('app_receipt') in (None, 'closed'):
            return
        api.validate_repo()
        issue = api.issue(number)
        if (issue.get('id'), issue.get('number')) != (job['id'], number):
            raise QueueError('App-server receipt Issue identity mismatch')
        if job.get('app_report_recovered'):
            check_recovery_issue(issue, cfg, job)
        note = result_receipt(cfg, job)
        if job['app_receipt'] == 'pending':
            job['app_receipt'] = 'posting'
            save()
            try:
                api.comment(number, note)
            except PostRejected:
                job['app_receipt'] = 'pending'
                save()
                raise
            job['app_receipt'] = 'posted'
            save()
        elif job['app_receipt'] == 'posting':
            actor = api.actor_id()
            if not any((row.get('user') or {}).get('id') == actor and row.get('body') == note
                       for row in api.issue_comments(number)):
                raise QueueError('App-server receipt delivery uncertain; no repost')
        if issue.get('state') != 'closed':
            api.close(number)
        job['app_receipt'] = 'closed'
        save()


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
            if item.get('_launch_runtime'):
                runtime.verify_launch(item['_launch_runtime'])
            if item.get('documents'):
                documents.verify_installed(item['_document_binding'], item['number'], item['documents'])
            if item.get('patches'):
                patches.verify_installed(item['_patch_binding'], item['number'], item['patches'])
            if item['mode'] == 'workspace-write':
                from gpt2codex_queue_project import require_workspace_binding
                require_workspace_binding(item.get('_workspace_binding'), item['project'], project_dir)
            if '_bind_exec_console' in item:
                item['_bind_exec_console'](fout, ferr)
            proc = subprocess.Popen(cmd, cwd=project_dir, env=env, stdin=subprocess.PIPE,
                                    stdout=fout, stderr=ferr, start_new_session=True)
            try:
                if '_bind_exec_process' in item:
                    try:
                        item['_bind_exec_process'](proc.pid)
                    except (OSError, ValueError, QueueError):
                        print('EXEC_PROCESS_OBSERVATION_UNAVAILABLE', file=sys.stderr, flush=True)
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
    except SchedulingDelay as exc:
        if not exc.claims and exc.issue is None:
            # A different Worker may have claimed between scheduling and flock.
            with store.lock():
                state = store.load()
                job = state['jobs'].get(str(number))
            if not job or job['status'] not in APPROVED_STATES:
                return
            try:
                check_claim_order(state, number, job['project'], backend, cfg)
            except SchedulingDelay as delay:
                exc = delay
            else:
                # Flock identifies the occupied scope, not the owning claim.
                # An unresolved claim in that scope prevents an assumption
                # that another Worker is just doing normal preflight.
                claims = [row for row in state['jobs'].values()
                          if row['number'] != number and unresolved_claim(row)
                          and row['status'] not in app_server.WAITING
                          and (row['project'] == job['project'] if exc.code == 'project_busy'
                               else not shared_backend(backend, cfg) or not shared_backend(row.get('backend'), cfg))]
                exc = SchedulingDelay(str(exc), exc.code, claims=claims)
        remember_delay(store, cfg, number, backend, exc, {})
    except QueueError as exc:
        _remember_block(store, number, backend, str(exc))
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
    """Submit only work with a slot. The claim transaction rechecks durable admission."""
    _reap_parallel(inflight)
    with store.lock():
        state = copy.deepcopy(store.load())
    claims = [job for job in state['jobs'].values() if unresolved_claim(job)]
    parallel = uses_parallel_slots(cfg, [*jobs, *((j['number'], j) for j in claims)])
    capacity = parallel_capacity(cfg) if parallel else 1
    occupying = [job for job in claims if job['status'] not in app_server.WAITING]
    claimed = {job['number'] for job in occupying}
    occupied = len(occupying) + sum(number not in claimed for number, _ in inflight.values())
    legacy_active = None in inflight or any(not shared_backend(job.get('backend'), cfg) for job in occupying)
    for claim in sorted(claims, key=lambda row: row['number']):
        if claim.get('backend') != app_server.BACKEND or claim['project'] in inflight:
            continue
        number, project = claim['number'], claim['project']
        if claim['status'] == 'running' or (
                claim['status'] in app_server.WAITING and claim.get('app_operator_request')
                and (claim['app_operator_request'] == 'discard' or not legacy_active and occupied < capacity)):
            inflight[project] = (number, pool.submit(run_app_recovery_logged, api, store, cfg, number))
    verified = {}
    for number, job in sorted(jobs):
        if state['jobs'].get(str(number)) != job:
            continue
        project = job.get('project')
        try:
            backend = approved_backend(job)
        except QueueError:
            continue
        if any(number == running for running, _ in inflight.values()):
            continue
        approval_issue = None
        if job.get('worker_host', cfg['worker_hostname']) != cfg['worker_hostname']:
            approval_issue = 'Approval backend/host mismatch'
        elif not same_runtime(cfg, job):
            approval_issue = 'Approval belongs to another runtime generation; approve again'
        if approval_issue:
            _remember_block(store, number, backend, approval_issue)
            # Keep the existing admission path responsible for invalidating
            # this approval once it can take the execution lock.
        shared = shared_backend(backend, cfg)
        try:
            check_claim_order(state, number, project, backend, cfg)
            if project in inflight:
                raise SchedulingDelay('Project execution lease held', 'project_busy', issue=inflight[project][0])
            if None in inflight or (not shared and inflight):
                predecessor = inflight[None][0] if None in inflight else (
                    min(n for n, _ in inflight.values()) if inflight else None)
                raise SchedulingDelay('Exclusive execution lease held', 'execution_busy', issue=predecessor)
            if shared and occupied >= capacity:
                raise SchedulingDelay('Queue execution capacity occupied', 'capacity')
        except SchedulingDelay as delay:
            if not approval_issue:
                remember_delay(store, cfg, number, backend, delay, verified)
            continue
        if attempted is not None and number in attempted:
            continue
        inflight[project if shared else None] = (
            number, pool.submit(_run_one_logged, api, store, cfg, number, backend))
        if attempted is not None:
            attempted.add(number)
        occupied += 1


def _approved_jobs(store):
    with store.lock():
        return [(job['number'], dict(job)) for job in store.load()['jobs'].values()
                if job['status'] in APPROVED_STATES]


def run_approved(api, store, cfg, *, pool=None, inflight=None, attempted=None):
    if pool is None:
        require_runnable_backend(execution_backend(cfg), cfg)
        reconcile_handoffs(api, store, cfg)
    jobs = _approved_jobs(store)
    with store.lock():
        claims = [(job['number'], job) for job in store.load()['jobs'].values() if unresolved_claim(job)]
    parallel = uses_parallel_slots(cfg, [*jobs, *claims])
    if parallel:
        validate_parallel_roots(cfg)
    if pool is not None:
        if inflight is None:
            raise QueueError('Worker flight registry missing')
        if attempted is not None:
            attempted.intersection_update(number for number, _ in jobs)
            attempted.difference_update(number for number, job in jobs
                                        if job.get('queue_wait') or (isinstance(job.get('block'), dict)
                                        and job['block'].get('code') == 'claim_unverified'))
        _dispatch_parallel(api, store, cfg, pool, inflight, jobs, attempted)
        if attempted is not None and not inflight:
            # Retry a blocked head after each sweep, after other projects had a chance.
            attempted.clear()
        return
    if not parallel:
        for number, job in sorted(jobs):
            try:
                backend = approved_backend(job)
            except QueueError:
                continue
            _run_one_logged(api, store, cfg, number, backend)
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
            recovering = [number for number, _ in local.values() if number not in attempted]
            for number, future in list(local.values()):
                future.result()
            _reap_parallel(local)
            if len(attempted) == before:
                with store.lock():
                    state = store.load()
                if not any(not unresolved_claim(state['jobs'][str(number)]) for number in recovering):
                    break
            jobs = _approved_jobs(store)


def artifact_view(job):
    return {'error': job.get('artifact_selection_error'),
            'files': [{key: row.get(key) for key in
                       ('name', 'remote_name', 'size', 'type', 'sha256', 'number',
                        'phase', 'notice', 'diagnostic')}
                      for row in job.get('artifact_outbox', [])]}


def prepare_artifact_outbox(cfg, job, report):
    try:
        paths = documents.selections(report)
        if not paths:
            return
        if job.get('artifact_outbox'):
            raise documents.DocumentError('This Issue already has an artifact outbox')
        rows = []
        for path in paths:
            try:
                rows.append(documents.entry(cfg, job, path))
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
                job['artifact_selection_error'] = 'Selected files unavailable or invalid; review and use publish-artifact'
        if rows:
            job['artifact_outbox'] = rows
            job['artifact_repository'] = cfg['repository'].casefold()
            job['artifact_request_digest'] = job['digest']
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        job['artifact_selection_error'] = 'Selected files unavailable or invalid; review and use publish-artifact'


def artifact_notice(cfg, job, row):
    return (f"Queue #{job['number']} · artifact:{row['number']} · {row['name']}\n"
            f"Type: {row['type']} · {row['size']} bytes · SHA256: {row['sha256']}\n"
            f"Remote name: {row['remote_name']}\n"
            f"Issue: https://github.com/{cfg['repository']}/issues/{job['number']}\n"
            f"Use the Issue number and artifact:{row['number']} to retrieve the file.")


@contextlib.contextmanager
def publication(store, number):
    """Serialize per Issue, keeping the global state lock off the network path."""
    key = str(number)
    with _queue_file_lock(store.state_dir / f'issue-{number}.publication.lock',
                          fcntl.LOCK_EX, 'Issue publication already active', blocking=True):
        with store.lock():
            snapshot = store.load()['jobs'].get(key)
        job = copy.deepcopy(snapshot)

        def save():
            nonlocal snapshot
            with store.lock():
                state = store.load()
                if state['jobs'].get(key) != snapshot:
                    raise QueueError('Issue changed during publication')
                state['jobs'][key] = job
                store.save(state)
                snapshot = copy.deepcopy(job)

        yield job, save


def publish_artifact_notice(api, save, cfg, job, row, actor):
    if row['notice'] == 'published':
        return
    body = artifact_notice(cfg, job, row)
    number = job['number']
    matches = [comment for comment in api.issue_comments(number)
               if (comment.get('user') or {}).get('id') == actor and comment.get('body') == body]
    if matches:
        row['notice'] = 'published'
    elif row['notice'] in ('posting', 'uncertain'):
        row['notice'] = 'uncertain'
    else:
        row['notice'] = 'posting'
        save()
        try:
            api.comment(number, body)
        except PostRejected:
            row['notice'] = 'pending'
        except QueueError:
            row['notice'] = 'uncertain'
        else:
            row['notice'] = 'published'
    save()


def publish_artifacts(api, store, cfg, number, path=None):
    """Explicit selection or publication-only retry. No Codex execution."""
    with publication(store, number) as (job, save):
        if not job or job['status'] in ('running', 'unknown'):
            raise QueueError('Artifact publication requires a known Issue without an unresolved claim')
        rows = job.get('artifact_outbox', [])
        if path is None and not rows:
            return not job.get('artifact_selection_error')
        api.validate_repo()
        issue = api.issue(number)
        if (not isinstance(issue, dict) or issue.get('number') != number or issue.get('id') != job['id']
                or issue.get('state') not in ('open', 'closed')):
            raise QueueError('Artifact Issue identity unavailable or changed')
        if job.get('app_report_recovered'):
            check_recovery_issue(issue, cfg, job)
        require_attachment_repository(api, issue, cfg)
        request = parse_issue({**issue, 'state': 'open'}, cfg)
        if not request or (request['project'], request['author']) != (job['project'], job['author']):
            raise QueueError('Artifact Issue project or author changed')
        if job.get('request_body_digest') not in (None, request['digest']):
            raise QueueError('Issue request changed; publication refused')
        repo = cfg['repository'].casefold()
        if job.get('artifact_request_digest', job['digest']) != job['digest']:
            raise QueueError('Artifact outbox belongs to an earlier Issue request; review locally')
        if job.get('artifact_repository', repo) != repo:
            raise QueueError('Artifact outbox belongs to another repository')
        if path is not None:
            current_request = remote_item(api, {**issue, 'state': 'open'}, cfg)
            if not current_request or current_request['digest'] != job['digest']:
                raise QueueError('Issue or attachment identity changed; refresh the Queue before selection')
            current_root = secure_project_dir(cfg['project_roots'][job['project']])
            job.setdefault('artifact_root', current_root)
            entry = documents.entry(cfg, job, path)
            previous = next((row for row in rows if row['path'] == path), None)
            if previous and previous['sha256'] != entry['sha256']:
                raise QueueError('File changed since first selection; use a distinct filename')
            if previous is None:
                if len(rows) >= documents.MAX_FILES:
                    raise QueueError('Artifact outbox already contains four files')
                rows.append(entry)
                job['artifact_outbox'] = rows
                job['artifact_repository'] = repo
                job['artifact_request_digest'] = job['digest']
                save()
        actor = api.actor_id()
        for row in rows:
            if path is not None and row['path'] != path:
                continue
            if row['phase'] == 'published' and row['notice'] == 'published':
                continue
            try:
                publish_artifact_row(api, save, cfg, job, row, actor)
            except PostRejected as exc:
                row['phase'] = 'pending'
                row['diagnostic'] = str(exc)
            except (documents.DocumentError, ArtifactPreviewUnavailable) as exc:
                row['diagnostic'] = str(exc)
            except (QueueError, OSError, ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError):
                row['diagnostic'] = ('Delivery unknown; reconciliation only' if row['phase'] in ('posting', 'uncertain')
                                     else 'Publication or notice unavailable; use publish-artifacts')
            save()
            print(f"ARTIFACT #{number}: {row['name']} {row['phase']} ({row['diagnostic']})", flush=True)
        chosen = [row for row in rows if path is None or row['path'] == path]
        return bool(chosen) and all(row['phase'] == row['notice'] == 'published' for row in chosen)


def publish_artifact_row(api, save, cfg, job, row, actor):
    number = job['number']
    if row['phase'] != 'published':
        entries = list(api.issue_artifacts(number))
        if any(not isinstance(artifact, dict) or not isinstance(artifact.get('name'), str)
               for artifact in entries):
            raise QueueError('Artifact list lacks complete identities')
        found = [artifact for artifact in entries if artifact['name'] == row['remote_name']]
        if len(found) > 1:
            raise documents.DocumentError('Multiple matching Issue Artifacts; review locally')
        if found:
            artifact_number = found[0].get('number')
            if type(artifact_number) is not int or artifact_number < 1:
                raise documents.DocumentError('Invalid Issue Artifact number')
        elif row['phase'] in ('posting', 'uncertain'):
            row['phase'] = 'uncertain'
            row['diagnostic'] = 'Delivery unknown; reconciliation only'
            return
        else:
            payload, body = documents.output_file(cfg, job, row['path'])
            if len(payload) != row['size'] or hashlib.sha256(payload).hexdigest() != row['sha256']:
                raise documents.DocumentError('Selected file changed; POST refused')
            row['phase'] = 'posting'
            row['diagnostic'] = 'post_in_flight'
            save()
            response = api.post_artifact(number, row['remote_name'], body)
            artifact_number = response.get('number') if isinstance(response, dict) else None
            if type(artifact_number) is not int or artifact_number < 1:
                raise QueueError('Artifact POST outcome unknown')
        row['number'] = documents.validate_remote(api, number, row, actor, artifact_number)
        row['phase'] = 'published'
        row['diagnostic'] = 'remote_verified'
        save()
    publish_artifact_notice(api, save, cfg, job, row, actor)
    if row['notice'] != 'published':
        row['diagnostic'] = 'Artifact verified; notice publication pending or uncertain'


def check_recovery_issue(issue, cfg, job):
    if not isinstance(issue, dict) or issue.get('state') not in ('open', 'closed'):
        raise QueueError('Recovery Issue unavailable')
    request = parse_issue({**issue, 'state': 'open'}, cfg)
    if not request or (request['id'], request['number'], request['digest']) != (
            job['id'], job['number'], job.get('request_body_digest', job['digest'])):
        raise QueueError('Issue request changed; recovery publication refused')


def original_app_answer(sessions, job, thread, turn):
    """Read the original rollout without opening a Codex connection."""
    limit = 256 * 1024 * 1024
    try:
        paths = sessions.rglob(f'rollout-*-{thread}.jsonl')
        path = next(paths, None)
        if path is None or next(paths, None) is not None:
            raise QueueError('Original Codex session is missing or ambiguous')
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                    or before.st_mode & 0o022 or before.st_nlink != 1
                    or before.st_size > limit):
                raise QueueError('Original Codex session file is unsafe or oversized')
            started = completed = prompt_verified = False
            answer = None
            consumed = 0
            lines = iter(lambda: stream.readline(MAX_RESPONSE + 1), b'')
            for index, line in enumerate(lines):
                consumed += len(line)
                if consumed > limit or len(line) > MAX_RESPONSE or not line.endswith(b'\n'):
                    raise QueueError('Original Codex session is oversized or incomplete')
                row = json.loads(line.decode('utf-8'), object_pairs_hook=unique_object)
                kind, payload = row['type'], row['payload']
                if index == 0 or kind == 'session_meta':
                    if (index != 0 or kind != 'session_meta'
                            or (payload['id'], payload['cwd']) != (thread, job['artifact_root'])):
                        raise QueueError('Original Codex session thread or project mismatch')
                elif kind == 'turn_context':
                    if (payload.get('turn_id'), payload.get('cwd')) != (turn, job['artifact_root']):
                        raise QueueError('Original Codex turn context does not match the Queue claim')
                elif kind == 'event_msg':
                    event = payload.get('type')
                    if event in ('task_started', 'task_complete') and payload.get('root_turn_id', turn) != turn:
                        raise QueueError('Original Codex session event is not from the root turn')
                    if event == 'task_started':
                        if started or payload.get('turn_id') != turn:
                            raise QueueError('Original Codex session has a different or additional turn')
                        started = True
                    elif event == 'task_complete':
                        if not started or completed or payload.get('turn_id') != turn:
                            raise QueueError('Original Codex session completion does not match the turn')
                        completed = True
                        answer = payload.get('last_agent_message')
                    elif event == 'turn_aborted':
                        raise QueueError('Original Codex session has an aborted turn')
                elif kind == 'response_item' and started and not completed:
                    if payload.get('type') == 'message' and payload.get('role') == 'user':
                        for item in payload['content']:
                            if item.get('type') == 'input_text' and hashlib.sha256(
                                    item['text'].encode('utf-8')).hexdigest() == job['app_prompt_digest']:
                                prompt_verified = True
            after = path.lstat()
            if any(getattr(before, field) != getattr(after, field) for field in
                   ('st_dev', 'st_ino', 'st_size', 'st_ctime_ns', 'st_mtime_ns')):
                raise QueueError('Original Codex session changed while being read')
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise QueueError('Original Codex session evidence is unreadable or malformed') from None
    if not completed or not isinstance(answer, str) or not answer:
        raise QueueError('Original Codex task_complete does not contain a final answer')
    if not prompt_verified:
        raise QueueError('Original Codex prompt digest does not match the Queue claim')
    return answer


def recover_app_report(api, store, cfg, number, digest, thread, turn, sessions):
    """Preview or adopt one completed original turn without entering the execution path."""
    try:
        app_server.identifier(thread)
        app_server.identifier(turn)
    except app_server.AppServerError:
        raise QueueError('Full App-server thread and turn UUIDs are required') from None
    key = str(number)
    # State files are replaced atomically. Preview needs neither a writable
    # state lock nor any credentials.
    claim = store.load()['jobs'].get(key)
    if (not claim or claim.get('backend') != app_server.BACKEND
            or claim.get('number') != number or claim.get('digest') != digest
            or claim.get('worker_host') != cfg['worker_hostname']
            or claim.get('project') not in cfg['project_roots']
            or claim.get('handoff_version') != 1
            or not re.fullmatch(r'[0-9a-f]{32}', claim.get('handoff_nonce') or '')
            or not re.fullmatch(r'[0-9a-f]{64}', claim.get('app_prompt_digest') or '')
            or claim.get('app_claim') != app_claim_binding(claim)):
        raise QueueError('Exact Issue digest and local App-server claim required')
    cwd = secure_project_dir(cfg['project_roots'][claim['project']])
    if claim.get('artifact_root') != cwd or claim.get('app_root') != app_root_identity(cwd):
        raise QueueError('App-server claim project changed')
    snapshot = claim.get('app_turn_state', {})
    if snapshot.get('thread') != thread or claim.get('thread_id') != thread:
        raise QueueError('Queue claim thread mismatch')
    adopted = claim['status'] == 'done' and claim.get('app_report_recovered') == turn
    expected = 'completed' if adopted else 'waiting_report'
    if ((not adopted and claim['status'] != 'waiting_report')
            or snapshot.get('outcome') != expected or snapshot.get('active') is not None
            or snapshot.get('pending') is not False or snapshot.get('rejected') is not False
            or claim.get('app_operator_request') or claim.get('app_closed_turn')
            or snapshot.get('turns') != [{'id': turn, 'origin': 'queue', 'outcome': expected}]):
        raise QueueError('Queue claim must match the original terminal turn with no active or pending turn')

    def verified_report():
        try:
            private_dir(store.log_dir, create=False)
        except OSError:
            raise QueueError('Private Queue report directory unavailable') from None
        answer = original_app_answer(sessions, claim, thread, turn)
        try:
            return validate_app_report(claim, answer)
        except handoff.ReportRejected as exc:
            raise QueueError(f'Original Codex report rejected: {exc}') from None

    if api is None:
        diagnostic = claim['handoff']['report_diagnostic'] if adopted else verified_report()[1]
        if store.load()['jobs'].get(key) != claim:
            raise QueueError('Queue claim changed during preview; retry')
        print(f"REPORT RECOVERY #{number}: {diagnostic} ({'already adopted' if adopted else 'preview only'})")
        return True

    with project_execution_lock(store, claim['project']):
        api.validate_repo()
        check_recovery_issue(api.issue(number), cfg, claim)
        if not adopted:
            raw, _ = verified_report()
            with store.lock():
                state = store.load()
                if state['jobs'].get(key) != claim:
                    raise QueueError('Queue claim changed during recovery; retry')
                try:
                    private_dir(store.log_dir, create=False)
                    path = write_app_report(store, claim, raw)
                except OSError:
                    raise QueueError('Could not save the recovered App-server report') from None
                finished = prepare_finished_job(cfg, claim, 'done', 0, path)
                if not handoff.has_detail(finished['handoff']['report_diagnostic']):
                    raise QueueError('Saved report could not be verified for the handoff')
                finished['app_turn_state']['outcome'] = 'completed'
                finished['app_turn_state']['turns'][0]['outcome'] = 'completed'
                finished['app_report_recovered'] = turn
                state['jobs'][key] = finished
                try:
                    store.save(state)
                except OSError:
                    raise QueueError('Could not commit App-server report recovery to Queue state') from None
            worker_event(store, 'turn_completed', number, app_server.BACKEND, claim['mode'])
        publish_finished_job(api, store, cfg, claim if adopted else finished)
    current = store.load()['jobs'][key]
    published = (current['app_receipt'] == 'closed' and current['handoff']['phase'] == 'published')
    print(f"REPORT RECOVERY #{number}: {'published' if published else 'saved; publication pending'}")
    return published


def recover_result(api, store, cfg, number, digest):
    """Local operator action. Without an API, only preview the verified result."""
    from gpt2codex_queue_recovery import late_project_result

    def check_claim(job):
        if (not job or job.get('number') != number or job.get('digest') != digest
                or job.get('backend') != 'project-screen'
                or job.get('worker_host') != cfg['worker_hostname']
                or job.get('project') not in cfg['project_roots']):
            raise QueueError('Exact Issue digest, local host and project-screen claim required')
        if job.get('status') == 'unknown':
            return True
        if job.get('status') in ('done', 'failed') and job.get('previous_unknown'):
            return False
        raise QueueError('An unresolved UNKNOWN claim is required')

    def verify(job):
        old = job.get('handoff')
        if old is not None and old.get('phase') != 'published':
            raise QueueError('Reconcile the original UNKNOWN handoff before recovery')
        try:
            slot, spec = queue_console_slot(store, job, cfg)
            return late_project_result(store, job, slot, spec)
        except FileNotFoundError as exc:
            path = Path(exc.filename or '.')
            known = {'runner.claim', 'spec.json', 'window.json', 'phase.json', 'result.json'}
            detail = 'project screen socket directory'
            if path.name in known:
                detail = path.name
            elif path.name == job.get('screen_slot') or path.name == 'screens':
                detail = 'recorded task slot'
            elif path.name == 'project-anchors' or path.parent.name == 'project-anchors':
                detail = 'registered project anchor'
            elif path.parent.name == 'screen-sessions':
                detail = 'registered project screen'
            raise QueueError(f'Missing recovery evidence: {detail}') from None
        except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
            raise QueueError('Terminal evidence unavailable or malformed') from None
        except RuntimeError as exc:
            raise QueueError(str(exc)) from None

    with store.lock():
        claim = store.load()['jobs'].get(str(number))
    unresolved = check_claim(claim)
    if api is None:
        result = verify(claim) if unresolved else claim
        print(f"RECOVERY #{number}: verified exit={result['exit_code']}"
              + ('; preview only' if unresolved else '; already adopted'))
        return True

    lock = (project_execution_lock(store, claim['project']) if parallel_enabled(cfg)
            else execution_lock(store))
    with lock:
        with publication(store, number) as (job, save):
            unresolved = check_claim(job)
            if job['project'] != claim['project']:
                raise QueueError('Recovery project changed before execution lock')
            if unresolved:
                result = verify(job)
                api.validate_repo()
                check_recovery_issue(api.issue(number), cfg, job)
                if verify(job) != result:
                    raise QueueError('Terminal evidence changed during recovery')
                old = {key: copy.deepcopy(job[key]) for key in
                       ('status', 'exit_code', 'finished_at', 'handoff') if key in job}
                job.update(previous_unknown=old, exit_code=result['exit_code'],
                           finished_at=result['finished_at'],
                           status='done' if result['exit_code'] == 0 else 'failed')
                report = None
                nonce = job.get('handoff_nonce')
                if job.get('handoff_version') == 1 and isinstance(nonce, str) and re.fullmatch(r'[0-9a-f]{32}', nonce):
                    report = store.log_dir / f'handoff-{number}-{nonce}.final.json'
                body, diagnostic = handoff.render(job, report)
                correction = 'Oprava původního UNKNOWN po ověření ukončeného běhu.\n'
                if len((body + correction).encode('utf-8')) > handoff.MAX_HANDOFF:
                    body, _ = handoff.render(job)
                    diagnostic = 'report_rejected:correction_size'
                heading, rest = body.split('\n', 1)
                body = heading + '\n' + correction + rest
                job.update(handoff_version=1, handoff={'phase': 'pending', 'body': body,
                           'report_diagnostic': diagnostic, 'diagnostic': 'publication_pending', 'attempts': 0})
                save()
        return publish_handoff(api, store, cfg, number)


def publish_handoff(api, store, cfg, number):
    """Serialized publication/reconciliation ONLY. Never executes Codex.

    GitHub has no idempotency key for comments. Persist posting BEFORE POST;
    after uncertain delivery, a missing marker must NOT authorize another POST.
    """
    with publication(store, number) as (job, save):
        out = job.get("handoff") if job else None
        if not out or job.get("handoff_version") != 1:
            return False  # Legacy jobs, including already-running #13, untouched.
        if out["phase"] == "published":
            return True
        return deliver_handoff(api, cfg, store, job, out, save)


def deliver_handoff(api, cfg, store, job, out, save, *, original=None):
    number = job['number']
    recovery = original is not None or job.get('previous_unknown') or job.get('app_report_recovered')
    try:
        api.validate_repo()
        issue = api.issue(number)  # Standard handoffs also allow subsequently edited issues.
        if not isinstance(issue, dict) or issue.get("id") != job["id"] or issue.get("number") != number:
            raise QueueError("Issue identity mismatch")
        if recovery:
            check_recovery_issue(issue, cfg, job)
        actor = api.actor_id()
        # Consume ALL pages before deciding absence. A lookalike from another
        # account, partial body or raw task text cannot confirm publication.
        comments = list(api.issue_comments(number))
        if any(not isinstance(c, dict) or not isinstance(c.get("user"), dict) for c in comments):
            raise QueueError("Comment identity unavailable")
        authored = {c['body'] for c in comments if isinstance(c.get('body'), str)
                    and type(c['user'].get('id')) is int and c['user']['id'] == actor}
        if original is not None and original['body'] not in authored:
            raise QueueError('Original fallback missing or authored by another account')
        if out['body'] in authored:
            out["phase"] = "published"
            out["diagnostic"] = "remote_confirmed"
            save()
            worker_event(store, "handoff_published", number)
            return True
        if out["phase"] in ("posting", "uncertain"):
            out["phase"] = "uncertain"
            out["diagnostic"] = "delivery_unknown_no_repost"
            save()
            print(f"HANDOFF #{number}: delivery unknown; reconciliation only", file=sys.stderr)
            return False
        if recovery:
            check_recovery_issue(api.issue(number), cfg, job)
        out["phase"] = "posting"
        out["attempts"] += 1
        out["diagnostic"] = "post_in_flight"
        save()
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
        save()
    except (QueueError, OSError, ValueError, TypeError) as exc:
        if original is not None:
            if isinstance(exc, QueueError):
                raise
            raise QueueError('Correction publication evidence unavailable') from None
        out["diagnostic"] = "reconciliation_unavailable"
        save()
    if out["phase"] == "published":
        worker_event(store, "handoff_published", number)
    print(f"HANDOFF #{number}: {out['phase']} ({out['diagnostic']})", flush=True)
    return out["phase"] == "published"


def fallback_correction(job, store, cfg, number, digest):
    if not job:
        raise QueueError('Original local claim missing')
    if (job.get('number') != number or job.get('digest') != digest
            or type(job.get('id')) is not int or job['id'] <= 0
            or job.get('worker_host') != cfg['worker_hostname']
            or job.get('project') not in cfg['project_roots']
            or job.get('status') not in ('done', 'failed')
            or type(job.get('exit_code')) is not int or job.get('handoff_version') != 1
            or not isinstance(job.get('handoff_nonce'), str)
            or not re.fullmatch(r'[0-9a-f]{32}', job['handoff_nonce'])):
        raise QueueError('Completed claim with exact Issue digest, local host and turn nonce required')
    original = job.get('handoff')
    if (not original or original.get('phase') != 'published'
            or original.get('body') != handoff.fallback_body(job)):
        raise QueueError('An original published fallback is required')
    if 'handoff_correction' in job:
        return job['handoff_correction']
    root = secure_project_dir(cfg['project_roots'][job['project']])
    if job.get('artifact_root') != root:
        raise QueueError('Registered project root differs from the original claim')
    report = store.log_dir / f"handoff-{number}-{job['handoff_nonce']}.final.json"
    body, diagnostic = handoff.render(job, report)
    if not handoff.has_detail(diagnostic):
        raise QueueError(f'Original turn report unavailable for correction ({diagnostic})')
    heading, rest = body.split('\n', 1)
    body = (heading + '\nOprava původního stručného handoffu.\n' + rest).removesuffix(handoff.marker(job))
    body += handoff.marker(job).replace('g2c-handoff:', 'g2c-handoff-correction:', 1)
    if len(body.encode('utf-8')) > handoff.MAX_HANDOFF:
        raise QueueError('Corrected handoff exceeds the comment limit')
    return {'phase': 'pending', 'body': body, 'attempts': 0,
            'report_diagnostic': diagnostic, 'diagnostic': 'publication_pending'}


def correct_handoff(api, store, cfg, number, digest):
    """Preview without writes, or explicitly publish only a fallback correction."""
    if api is None:
        # State is atomically replaced. Reading this snapshot needs no lock file.
        job = store.load()['jobs'].get(str(number))
        out = fallback_correction(job, store, cfg, number, digest)
        print(f"HANDOFF CORRECTION #{number}: {out['phase']} report={out['report_diagnostic']}")
        print(out['body'])
        return True

    with publication(store, number) as (job, save):
        out = fallback_correction(job, store, cfg, number, digest)
        if out['phase'] == 'published':
            return True
        job['handoff_correction'] = out
        return deliver_handoff(api, cfg, store, job, out, save, original=job['handoff'])


def reconcile_handoffs(api, store, cfg):
    with store.lock():
        rows = list(store.load()['jobs'].values())
    for row in rows:
        if row.get('app_receipt') and any(
                artifact['phase'] != 'published' or artifact['notice'] != 'published'
                for artifact in row.get('artifact_outbox', [])):
            try:
                publish_artifacts(api, store, cfg, row['number'])
            except (QueueError, OSError, ValueError):
                print(f"ARTIFACT #{row['number']}: reconciliation pending", file=sys.stderr, flush=True)
        if row.get('app_receipt') in ('pending', 'posting', 'posted'):
            try:
                publish_app_receipt(api, store, cfg, row['number'])
            except (QueueError, OSError, ValueError):
                print(f"RECEIPT #{row['number']}: reconciliation pending", file=sys.stderr, flush=True)
    jobs = [j['number'] for j in rows if j.get('handoff') and j['handoff']['phase'] != 'published']
    for number in sorted(jobs):
        try:
            publish_handoff(api, store, cfg, number)
        except QueueError as exc:
            print(f"HANDOFF #{number}: {exc}", file=sys.stderr, flush=True)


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


def service_command(action):
    try:
        result = subprocess.run(
            ['systemctl', '--user', action, runtime.SERVICE,
             *(['--property=MainPID', '--value'] if action == 'show' else [])],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise QueueError(f'Cannot {action} the Queue user service; check its journal')
        return int(result.stdout.strip()) if action == 'show' else None
    except (OSError, ValueError, subprocess.SubprocessError):
        raise QueueError(f'Cannot {action} the Queue user service; check its journal') from None


def require_worker_process_stop():
    # A Queue-managed anchor or a finished legacy job's interactive TUI may
    # still be in the unit cgroup. The service must stop only its main process.
    try:
        result = subprocess.run(
            ['systemctl', '--user', 'show', runtime.SERVICE, '--property=KillMode', '--value'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
        if not result.returncode and result.stdout.strip() == 'process':
            return
    except (OSError, subprocess.SubprocessError):
        pass
    raise QueueError('The Queue unit must use KillMode=process to preserve screen sessions')


def legacy_resume_pending(store, job):
    name = job.get('screen_slot')
    if job.get('backend') != 'screen' or job['status'] != 'done' or name is None:
        return False
    import gpt2codex_queue_screen as slots

    number = job.get('number')
    if (type(number) is not int or number <= 0 or not isinstance(name, str)
            or not slots.SLOT_RE.fullmatch(name) or not name.startswith(f'q{number}-')):
        return True
    try:
        root = slots.private(store.log_dir, True) / 'screens'
        try:
            slot = slots.private(slots.private(root, True) / name, True)
        except FileNotFoundError:
            # A completed claim can outlive its slot. An old runner could
            # still be between the turn result and automatic TUI startup.
            return slots.legacy_slot_process_present(name)

        phase = slots.read(slot / 'phase.json')
        if job.get('thread_id') != phase.get('thread_id') or not slots.completed_turn(slot, phase):
            return True
        stage = phase.get('phase')
        if stage == 'tui_ready':
            slots.identity(slot)
            return False
        if stage in ('tui_exited', 'tui_failed'):
            return False
        return stage != 'turn_finished' or phase.get('automatic_resume') is not False
    except (OSError, RuntimeError, ValueError, AttributeError, KeyError, TypeError, IndexError):
        return True


def record_runtime(store, cfg, root):
    from gpt2codex_queue_project import bridge_executable, registry_config

    view = {'process': dispatch.process_identity(os.getpid()), 'runtime': cfg.get('_runtime'),
            'launcher': os.environ.get('G2C_QUEUE_LAUNCHER') == '1',
            'workspace': str(root), 'config': cfg['_preapproval_config_path'],
            'registry': str(registry_config(cfg))}
    if not view['runtime']:
        view['legacy_paths'] = {'queue_dir': str(Path(__file__).resolve().parent),
                                'bridge_cli': bridge_executable(cfg)}
    file = store.log_dir / 'worker-runtime.json'
    fd, staging = tempfile.mkstemp(dir=file.parent, prefix='.worker-runtime-')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(view, stream)
        os.replace(staging, file)
    finally:
        Path(staging).unlink(missing_ok=True)


def service_runtime(store, path, pid):
    if not pid:
        return None
    try:
        view = json.loads(secure_private_file(store.log_dir / 'worker-runtime.json').read_bytes())
        if (view.get('process', {}).get('pid') == pid
                and dispatch.inspect_process(view.get('process')) == 'live' and view.get('config') == str(path)
                and view.get('workspace') == str(store.tmp_dir.parents[1])):
            return view
    except (OSError, ValueError, QueueError, AttributeError):
        pass
    return None


def runtime_status(path, store):
    raw, _ = config_snapshot(path)
    cfg = decode_config(raw)
    view = {'revision': hashlib.sha256(raw).hexdigest(),
            'selected': cfg.get('runtime_mode', 'prod' if 'runtime_paths' in cfg else 'legacy'),
            'available': {}, 'running': None, 'service': 'unknown'}
    for mode in ('prod', 'dev'):
        try:
            view['available'][mode] = runtime.selection(cfg, mode)
        except runtime.RuntimeError as exc:
            view['available'][mode] = {'error': str(exc)}
    try:
        pid = service_command('show')
        active = service_runtime(store, path, pid)
        view['service'] = 'active' if active else 'unverified' if pid else 'inactive'
        view['running'] = active
    except QueueError as exc:
        view['service_error'] = str(exc)
    return view


def wait_runtime(store, path, selected):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        pid = service_command('show')
        active = service_runtime(store, path, pid)
        if active and active['launcher'] and active.get('runtime') == selected:
            return
        time.sleep(0.2)
    raise QueueError('Worker startup could not be verified; check its journal')


def app_process_may_be_live(record):
    if not isinstance(record, dict) or type(record.get('pid')) is not int or record['pid'] <= 0:
        return True
    if type(record.get('ticks')) is not int or not isinstance(record.get('boot'), str):
        return True
    pid = record['pid']
    if app_server.process_matches(record):
        return True
    try:
        # A generation change proves this is a different process only
        # within the namespace where the endpoint was registered.
        if 'pid_namespace' in record and record['pid_namespace'] != app_server.inode(Path('/proc/self/ns/pid').stat()):
            return True
    except OSError:
        return True
    try:
        current = app_server.generation(pid)
    except FileNotFoundError:
        try:
            Path(f'/proc/{pid}').lstat()
        except FileNotFoundError:
            return False
        except OSError:
            pass
        return True
    except (OSError, RuntimeError, ValueError, IndexError):
        return True
    return (current['boot'], current['ticks']) == (record['boot'], record['ticks'])


def guard_runtime_switch(store, cfg, leases):
    with store.lock():
        jobs = list(store.load()['jobs'].values())
        if any(job['status'] in APPROVED_STATES or unresolved_claim(job)
               or legacy_resume_pending(store, job) for job in jobs):
            raise QueueError('Queue has an approved job or unresolved claim')
        app_jobs = [job for job in jobs if job.get('backend') == app_server.BACKEND]
        projects = set(cfg['project_roots']) | {job['project'] for job in app_jobs if 'project' in job}
        for project in sorted(projects):
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', project):
                raise QueueError('Invalid app-server project identity; runtime switch refused')
            leases.enter_context(_queue_file_lock(
                store.state_dir / f'project-{project}.app-server.lock', fcntl.LOCK_EX,
                f'Live app-server session for {project}; close it before switching runtime'))
        for job in app_jobs:
            record = job.get('app_console')
            if record is not None and (not isinstance(record, dict) or app_process_may_be_live(record.get('server'))
                                       or ('endpoint' in record and app_process_may_be_live(record['endpoint']))):
                raise QueueError('A live or unverified app-server session prevents the runtime switch')


def switch_runtime(path, store, mode, revision):
    with execution_lock(store), policy_lease(path, exclusive=True) as directory, contextlib.ExitStack() as leases:
        raw, before = config_snapshot(path)
        if hashlib.sha256(raw).hexdigest() != revision:
            raise PermissionConflict('Queue configuration changed; refresh runtime status')
        cfg = decode_config(raw)
        selected = runtime.selection(cfg, mode)
        runtime.verify_gui_ui(selected)
        try:
            old = runtime.selection(cfg)
        except runtime.RuntimeError:
            old = {}  # The configured build is missing; determine rollback from the verified running set.
        pid = service_command('show')
        active = service_runtime(store, path, pid)
        if not active or not active['launcher']:
            raise QueueError('Migrate the existing Queue service to the stable launcher first')
        guard_runtime_switch(store, cfg, leases)
        previous = active['runtime']
        if previous == selected and old == selected:
            return
        if previous != old:
            if previous is None or runtime.selection(cfg, previous['mode']) != previous:
                raise QueueError('Running runtime no longer matches an available set; rollback cannot be guaranteed')
            previous_cfg = {**cfg, 'runtime_mode': previous['mode']}
            rollback = (json.dumps(previous_cfg, ensure_ascii=False, indent=2) + '\n').encode()
        else:
            rollback = raw
        cfg['runtime_mode'] = mode
        replacement = (json.dumps(cfg, ensure_ascii=False, indent=2) + '\n').encode()
        if len(replacement) > 65536:
            raise QueueError('Updated Queue config would exceed its size limit')
        if len(rollback) > 65536:
            raise QueueError('Rollback copy would exceed the Queue configuration limit')
        require_worker_process_stop()
        written = False
        try:
            service_command('stop')
            replace_config(path, directory, raw, before, replacement)
            written = True
            service_command('start')
            wait_runtime(store, path, selected)
        except PermissionRecoveryRequired:
            raise
        except (OSError, QueueError, KeyboardInterrupt) as exc:
            if written:
                try:
                    service_command('stop')
                    latest, info = config_snapshot(path)
                    if latest != replacement:
                        raise PermissionConflict('Queue configuration changed during switch')
                    replace_config(path, directory, latest, info, rollback)
                except (OSError, QueueError):
                    raise PermissionRecoveryRequired(
                        'Runtime switch rollback needs local service/config review') from None
            try:
                service_command('start')
                wait_runtime(store, path, previous)
            except (OSError, QueueError):
                raise QueueError('Previous Worker startup could not be verified; check its journal') from None
            raise QueueError(f'Runtime switch failed. Previous Worker restored. {exc}') from None


def worker_ready(cfg, store):
    backend = execution_backend(cfg)
    if backend == "project-screen" and cfg.get("project_screen_canary") is False:
        print("WORKER_READY=NO BACKEND=project-screen IDLE=UNKNOWN")
        print("Project-screen explicitly disabled; no launch or fallback")
        return 2
    codex = Path(cfg["codex_bin"])
    ready = codex.is_file() and os.access(codex, os.X_OK)
    if backend == app_server.BACKEND:
        try:
            app_server.transport_module()
        except app_server.AppServerError:
            ready = False
    if backend in ("screen", "project-screen"):
        ready = ready and shutil.which("screen") is not None
    with store.lock():
        jobs = list(store.load()["jobs"].values())
    idle = not any(j["status"] in (*APPROVED_STATES, *app_server.WAITING, "running", "unknown", "stale") for j in jobs)
    try:
        with execution_lock(store):
            pass
    except QueueError:
        idle = False
    print(f"WORKER_READY={'YES' if ready else 'NO'} BACKEND={backend} IDLE={'YES' if idle else 'NO'}")
    if backend == "project-screen":
        print("STATE=home-local-state PROJECT_SCREEN=automatic-anchor-preclaim")
    if backend == app_server.BACKEND:
        print(f"PROJECT_PARALLEL=YES CAPACITY={parallel_capacity(cfg)}")
    elif parallel_enabled(cfg):
        print(f"PROJECT_PARALLEL=CANARY CAPACITY={parallel_capacity(cfg)} (per worker)")
    else:
        print("STATE=home-local-state XDG_STATE_HOME=ignored SCREENDIR=isolated-per-slot")
    print("Readiness is offline only; native runtime, authentication and GUI E2E are NOT PROVEN")
    return 0 if ready else 2


def watch_poll(api, store, cfg, pool, inflight, attempted=None):
    try:
        added = scan(api, store, cfg)
    except QueueError:
        # Remote polling and new approvals may fail while an original
        # endpoint still owns a live turn and can checkpoint its result.
        _dispatch_parallel(api, store, cfg, pool, inflight, [], attempted)
        raise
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
    run_approved(api, store, cfg, pool=pool, inflight=inflight, attempted=attempted)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=str(default_config_path()))
    parser.add_argument("--repo-root")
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
    sub.add_parser("runtime-status", help="Selected and actual Worker runtime")
    switch = sub.add_parser("runtime-switch", help="Switch the idle local Worker service")
    switch.add_argument("mode", choices=("prod", "dev"))
    switch.add_argument("--revision", required=True)
    sub.add_parser("poll")
    sub.add_parser("list")
    sub.add_parser("list-active", help="Only pending, waiting, blocked and running jobs")
    sub.add_parser("gui-list", help="Full local queue metadata as JSON")
    sub.add_parser("gui-activity", help="Read-only sanitized activity of running project jobs")
    console = sub.add_parser("gui-console", help="Attach to the verified local Queue console")
    console.add_argument("number", type=int)
    console.add_argument("--key")
    for name in ("project-ready", "project-prepare-anchor"):
        project_command = sub.add_parser(name, help="Project-screen canary operator preflight")
        project_command.add_argument("project")
    show = sub.add_parser("show")
    show.add_argument("number", type=int)
    app = sub.add_parser("approve")
    app.add_argument("number", type=int)
    app.add_argument("digest_prefix")
    app.add_argument("--backend", choices=tuple(APPROVALS), default=None)
    rej = sub.add_parser("reject")
    rej.add_argument("number", type=int)
    gd = sub.add_parser('gui-detail', help='JSON full task, verified against local queue identity')
    gd.add_argument('number', type=int)
    ga = sub.add_parser('gui-approve', help='Local GUI operator approval, SHA-bound')
    ga.add_argument('number', type=int)
    ga.add_argument('--digest', required=True)
    ga.add_argument('--confirmation', required=True)
    renew = sub.add_parser('gui-reapprove-app-server', help='Local GUI reapproval for the current DEV runtime')
    renew.add_argument('number', type=int)
    renew.add_argument('--digest', required=True)
    renew.add_argument('--generation', required=True)
    renew.add_argument('--confirmation', required=True)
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
    recovery = sub.add_parser('recover-result', help='Verify/adopt a late local project-screen result')
    recovery.add_argument('number', type=int)
    recovery.add_argument('--expect-digest', required=True)
    recovery.add_argument('--apply', action='store_true', help='Adopt verified result and reconcile its correction')
    app_recovery = sub.add_parser('recover-app-report', help='Preview or adopt a completed original App-server report')
    app_recovery.add_argument('number', type=int)
    app_recovery.add_argument('--expect-digest', required=True)
    app_recovery.add_argument('--expect-thread', required=True)
    app_recovery.add_argument('--expect-turn', required=True)
    app_recovery.add_argument('--apply', action='store_true', help='Save the verified report and finalize the Issue')
    correction = sub.add_parser('correct-handoff', help='Preview or publish a correction of a published fallback')
    correction.add_argument('number', type=int)
    correction.add_argument('--expect-digest', required=True)
    correction.add_argument('--apply', action='store_true', help='Verify the remote fallback and publish its correction')
    pub_artifact = sub.add_parser('publish-artifact', help='Publish one explicit project-relative text file')
    pub_artifact.add_argument('number', type=int)
    pub_artifact.add_argument('file')
    retry_artifacts = sub.add_parser('publish-artifacts', help='Retry only the existing artifact outbox')
    retry_artifacts.add_argument('number', type=int)
    args = parser.parse_args(argv)
    if args.action == "init-config":
        init_config(args.config, args.repository)
        return 0
    if args.action == 'project-rules':
        try:
            if args.save != (args.revision is not None):
                raise rules.RulesError('Uložení vyžaduje revizi z místního načtení.')
            cfg = bind_runtime(load_config(args.config))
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
                                    (runtime.workspace(cfg, args.repo_root) if cfg.get('_runtime')
                                     else Path(args.repo_root or Path(__file__).resolve().parent).absolute()) / '.tmp',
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
    if args.action in ('runtime-status', 'runtime-switch'):
        path = Path(args.config).expanduser().absolute()
        raw, _ = config_snapshot(path)
        root = runtime.workspace(decode_config(raw), args.repo_root)
        if not (root / '.tmp').is_dir() or not (root / '.log').is_dir():
            raise QueueError('Queue workspace .tmp/.log unavailable')
        store = Store(root)
        if args.action == 'runtime-switch':
            switch_runtime(path, store, args.mode, args.revision)
        print(json.dumps(runtime_status(path, store)))
        return 0
    # This operator-only publication command may run from a patched checkout
    # with the selected workspace while the installed worker stays in place.
    cfg = bind_runtime(load_config(args.config),
                       require_local=args.action not in ('correct-handoff', 'recover-app-report'))
    cfg['_preapproval_config_path'] = str(Path(args.config).expanduser().absolute())
    repo_root = (runtime.workspace(cfg, args.repo_root) if cfg.get('_runtime')
                 else Path(args.repo_root or Path(__file__).resolve().parent).resolve(strict=True))
    if not (repo_root / ".tmp").is_dir() or not (repo_root / ".log").is_dir():
        raise QueueError("Project .tmp/.log managed directories missing; no bootstrap attempted")
    if args.action in ("list", "list-active"):
        show_jobs(Store(repo_root), active_only=args.action == "list-active")
        return 0
    if args.action == "gui-list":
        gui_list(Store(repo_root))
        return 0
    if args.action == "gui-console":
        gui_console(Store(repo_root), cfg, args.number, args.key)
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
    if args.action == 'correct-handoff':
        if args.number <= 0 or not re.fullmatch(r'[0-9a-f]{64}', args.expect_digest):
            raise QueueError('A positive Issue number and full approved digest are required')
        api = GitHub(read_token(cfg), cfg['repository']) if args.apply else None
        return 0 if correct_handoff(api, Store(repo_root, publication_only=True), cfg,
                                    args.number, args.expect_digest) else 2
    if args.action == 'recover-result':
        if args.number <= 0 or not re.fullmatch(r'[0-9a-f]{64}', args.expect_digest):
            raise QueueError('A positive Issue number and full approved digest are required')
        api = GitHub(read_token(cfg), cfg['repository']) if args.apply else None
        return 0 if recover_result(api, Store(repo_root), cfg, args.number, args.expect_digest) else 2
    if args.action == 'recover-app-report':
        if args.number <= 0 or not re.fullmatch(r'[0-9a-f]{64}', args.expect_digest):
            raise QueueError('A positive Issue number and full approved digest are required')
        api = GitHub(read_token(cfg), cfg['repository']) if args.apply else None
        sessions = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'sessions'
        return 0 if recover_app_report(api, Store(repo_root, publication_only=True), cfg,
                                       args.number, args.expect_digest, args.expect_thread,
                                       args.expect_turn, sessions) else 2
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
        if cfg.get('_runtime'):
            from gpt2codex_queue_project import registry_config
            active = service_runtime(store, Path(cfg['_preapproval_config_path']), service_command('show'))
            if (not active or active.get('runtime') != cfg['_runtime']
                    or active.get('registry') != str(registry_config(cfg))):
                raise QueueError('GUI and running Worker runtime or registry differ; check runtime status')
        api.validate_repo()
        gui_approve(api, store, cfg, args.number, args.digest, args.confirmation)
    elif args.action == 'gui-reapprove-app-server':
        gui_reapprove_app_server(api, store, cfg, args.number, args.digest,
                                 args.generation, args.confirmation)
    elif args.action == "run-screen":
        return run_one(api, store, cfg, args.number, backend="screen")
    elif args.action == "run-approved":
        run_approved(api, store, cfg)
    elif args.action == "publish-summary":
        publish_summary(api, store, cfg, args.number, args.file)
    elif args.action in ('publish-artifact', 'publish-artifacts'):
        with execution_lock(store), policy_lease(cfg.get('_preapproval_config_path')):
            current_policy(cfg)
            try:
                return 0 if publish_artifacts(api, store, cfg, args.number, getattr(args, 'file', None)) else 2
            except (documents.DocumentError, OSError, RuntimeError, subprocess.SubprocessError):
                raise QueueError('Artifact selection or publication failed; verify the registered file and preview') from None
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
            current_policy(cfg)
            worker_event(store, "worker_started", backend=execution_backend(cfg))
            record_runtime(store, cfg, repo_root)
            print("WATCHING private GitHub queue (manual or locally configured preapproval)", flush=True)
            slots = parallel_capacity(cfg)
            # One maintenance thread for publication reconciliation. Admission
            # counts execution slots separately and never submits above capacity.
            with ThreadPoolExecutor(max_workers=slots + 1, thread_name_prefix='g2c-q') as pool:
                inflight, attempted = {}, set()
                reconciliation = None
                while True:
                    if reconciliation is None or reconciliation.done():
                        if reconciliation is not None:
                            try:
                                reconciliation.result()
                            except (OSError, ValueError, QueueError) as exc:
                                print(f"HANDOFF_WARNING: {type(exc).__name__}", file=sys.stderr, flush=True)
                        reconciliation = pool.submit(reconcile_handoffs, api, store, cfg)
                    try:
                        watch_poll(api, store, cfg, pool, inflight, attempted)
                    except QueueError as exc:
                        worker_event(store, "poll_failed", backend=execution_backend(cfg))
                        print(f"QUEUE_WARNING: {exc}", file=sys.stderr, flush=True)
                    time.sleep(args.interval)
    return 0


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ['--app-endpoint']:
            try:
                app_endpoint_main()
            except (app_server.ProtocolError, app_server.Refused) as exc:
                print(f'APP_ENDPOINT: {exc}', file=sys.stderr, flush=True)
                sys.exit(2)
            except (OSError, ValueError, RuntimeError, QueueError, TypeError, KeyError) as exc:
                print(f'APP_ENDPOINT: {type(exc).__name__}', file=sys.stderr, flush=True)
                sys.exit(2)
        else:
            sys.exit(main())
    except (QueueError, runtime.RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        sys.exit(130)
