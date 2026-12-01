"""Codex options for locally approved, allowlisted queue roots only."""
import hashlib
import json
import os
import re
from pathlib import Path
import stat


def non_git_root(cwd):
    """Only ENOENT for .git means non-Git; never follow metadata symlinks."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    root = os.open(cwd, flags | os.O_DIRECTORY)
    try:
        try:
            metadata = os.stat('.git', dir_fd=root, follow_symlinks=False)
        except FileNotFoundError:
            return True
        if not (stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode)):
            raise RuntimeError('Ambiguous Git metadata; no trust bypass')
        fd = os.open('.git', flags | os.O_NONBLOCK, dir_fd=root)
        try:
            current = os.fstat(fd)
            if (current.st_dev, current.st_ino, current.st_mode) != (
                    metadata.st_dev, metadata.st_ino, metadata.st_mode):
                raise RuntimeError('Git metadata changed; no trust bypass')
        finally:
            os.close(fd)
        return False
    finally:
        os.close(root)


def git_check_options(cwd, approved_project_root=None):
    # This binding is supplied only after Queue allowlist + local approval
    # validation, then persisted in its private, single-use screen slot.
    if approved_project_root is not None:
        if (approved_project_root != cwd or not Path(cwd).is_absolute()
                or str(Path(cwd).resolve(strict=True)) != cwd):
            raise RuntimeError('Approved project root mismatch')
        if non_git_root(cwd):
            return ['--skip-git-repo-check']
    return []


SANDBOX_MODES = ('read-only', 'workspace-write')
PATH_FIELDS = ('read_dirs', 'write_dirs', 'deny_paths')


def _absolute_path(value):
    # Codex filesystem profiles accept globs and special paths. These settings
    # deliberately accept exact filesystem paths only, not profile syntax.
    if (type(value) is not str or len(value) > 4096
            or not Path(value).is_absolute()
            or any(ord(ch) < 32 or ord(ch) == 127 or ch in '*?[]' for ch in value)):
        raise ValueError('Sandbox paths must be exact absolute paths')
    value.encode('utf-8')  # reject unpaired Unicode surrogates
    return value


def normalize_sandbox(raw, *, max_paths=64):
    if type(raw) is not dict or set(raw) - {'mode', 'network', *PATH_FIELDS}:
        raise ValueError('Invalid project sandbox fields')
    mode, network = raw.get('mode', 'workspace-write'), raw.get('network', False)
    if mode not in SANDBOX_MODES or type(network) is not bool:
        raise ValueError('Invalid project sandbox mode or network setting')
    result = {'mode': mode, 'network': network}
    for key in PATH_FIELDS:
        paths = raw.get(key, [])
        if type(paths) is not list or len(paths) > max_paths:
            raise ValueError('Sandbox path list invalid')
        result[key] = sorted(set(_absolute_path(path) for path in paths))
    if mode == 'read-only' and result['write_dirs']:
        raise ValueError('Read-only project policy cannot grant writable paths')
    return result


def _contains(parent, child):
    return parent == child or parent in child.parents


def sandbox_snapshot(raw, protected_paths=(), *, pinned=False):
    """Resolve local policy to exact paths; never accept paths from an Issue.

    Positive directory grants must exist. Deny paths may not exist yet, e.g.
    a future configuration file. Preserve both lexical and resolved deny
    spellings when a path is a symlink.
    """
    result = normalize_sandbox(raw, max_paths=160 if pinned else 64)
    for key in ('read_dirs', 'write_dirs'):
        paths = set()
        for value in result[key]:
            path = Path(value).resolve(strict=True)
            if not path.is_dir():
                raise ValueError('Sandbox directory grant is not a directory')
            paths.add(_absolute_path(str(path)))
        result[key] = sorted(paths)
    denied = set()
    for value in [*result['deny_paths'], *protected_paths]:
        value = _absolute_path(value)
        denied.add(str(Path(os.path.abspath(value))))
        denied.add(_absolute_path(str(Path(value).resolve(strict=False))))
    result['deny_paths'] = sorted(denied)
    if len(denied) > 160:
        raise ValueError('Too many resolved deny paths')
    if set(result['read_dirs']) & set(result['write_dirs']):
        raise ValueError('Conflicting sandbox read/write rules')
    for value in result['read_dirs'] + result['write_dirs']:
        path = Path(value)
        if any(_contains(Path(deny), path) for deny in denied):
            raise ValueError('Sandbox grant overlaps a denied path')
    return result


def sandbox_allows_mode(policy, mode):
    return (mode in SANDBOX_MODES and
            (mode == 'read-only' or policy['mode'] == 'workspace-write'))


def managed_write_dirs(mode, binding):
    if mode != 'workspace-write' or binding is None:
        return []
    return [binding['directories'][kind][0] for kind in ('tmp', 'log')]


def legacy_write_options(mode, binding):
    return [arg for path in managed_write_dirs(mode, binding) for arg in ('--add-dir', path)]


def profile_options(mode, cwd, approved_project_root, policy, digest, binding=None):
    """Render a pinned, invocation-local Codex permissions profile.

    This is filesystem/network sandbox policy, not an execpolicy command
    allowlist. Built-in profiles retain their default read access. Existing
    trusted native rules/hooks/MCP configuration remain separate mechanisms.
    """
    if approved_project_root is None or approved_project_root != cwd:
        raise RuntimeError('Missing approved root for sandbox profile')
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise RuntimeError('Invalid sandbox approval digest')
    normalized = sandbox_snapshot(policy, pinned=True)
    if normalized != policy or not sandbox_allows_mode(normalized, mode):
        raise RuntimeError('Sandbox profile changed or exceeds approved mode')
    managed = [_absolute_path(path) for path in managed_write_dirs(mode, binding)]
    for path in map(Path, managed):
        if any(_contains(Path(deny), path) for deny in normalized['deny_paths']):
            raise RuntimeError('Managed Queue storage is denied by the sandbox policy')
        if any(_contains(Path(read), path) for read in normalized['read_dirs']):
            raise RuntimeError('Managed Queue storage is read-only in the sandbox policy')
    normalized['write_dirs'] = sorted(set(normalized['write_dirs']) | set(managed))
    profile = 'g2c_preapproved_' + hashlib.sha256(
        (digest + json.dumps(normalized, sort_keys=True, ensure_ascii=False)).encode('utf-8')
    ).hexdigest()[:32]
    base = ':read-only' if mode == 'read-only' else ':workspace'
    entries = {path: 'read' for path in normalized['read_dirs']}
    if mode == 'workspace-write':
        entries.update({path: 'write' for path in normalized['write_dirs']})
    entries.update({path: 'deny' for path in normalized['deny_paths']})
    quote = lambda value: json.dumps(value, ensure_ascii=False)
    filesystem = ','.join(quote(path) + '=' + quote(access)
                          for path, access in sorted(entries.items()))
    network = 'true' if normalized['network'] else 'false'
    config = ('{extends=' + quote(base) + ',network={enabled=' + network
              + '},filesystem={' + filesystem + '}}')
    if len(config.encode('utf-8')) > 96 * 1024:
        raise ValueError('Sandbox profile exceeds command argument limit')
    # Do NOT pass --sandbox alongside default_permissions: the legacy flag
    # takes precedence over named permission profiles in Codex 0.172.0.
    return ['--strict-config', '-c', 'model_provider="openai"',
            '-c', 'approval_policy="never"', '-c', 'default_permissions=' + quote(profile),
            '-c', 'permissions.' + profile + '=' + config,
            '-C', cwd, *git_check_options(cwd, approved_project_root)]


def codex_options(mode, cwd, approved_project_root=None, *, policy=None, digest=None,
                  binding=None, resume=False):
    if mode not in SANDBOX_MODES:
        raise RuntimeError('Invalid sandbox')
    if policy is not None:
        options = profile_options(mode, cwd, approved_project_root, policy, digest, binding)
    else:
        options = ['-c', 'model_provider="openai"', '-c', 'approval_policy="never"',
                   '--sandbox', mode, '-C', cwd, *legacy_write_options(mode, binding),
                   *git_check_options(cwd, approved_project_root)]
    # The non-Git exec gate has no equivalent flag on interactive resume.
    if resume and '--skip-git-repo-check' in options:
        options.remove('--skip-git-repo-check')
    return options
