#!/usr/bin/env python3
"""Opt-in Queue backend for verified, idle Rust-managed project screens."""
import os
import contextlib
import errno
import fcntl
import hashlib
import json
import shutil
from pathlib import Path
import pwd
import re
import socket
import stat
import struct
import subprocess
import sys
import time
import uuid

import gpt2codex_queue_screen as slots

PROJECT_RE = re.compile(r'[a-z0-9_-]{1,64}\Z')
WINDOW_RE = re.compile(r'[0-9]+:[a-zA-Z0-9_-]+\Z')
ANCHOR_TITLE = 'g2c-anchor'


class ProjectScreenError(RuntimeError):
    pass


class ProjectBusy(ProjectScreenError):
    pass


class ScreenQueryUnavailable(ProjectScreenError):
    pass


class WorkspaceStorageError(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise ProjectScreenError(reason)


def registry_config(cfg):
    base = os.environ.get('XDG_CONFIG_HOME', '')
    default = (Path(base) if Path(base).is_absolute() else Path.home() / '.config')
    path = Path(cfg.get('registry_config', default / 'chatgpt2codex/config.toml'))
    require(path.is_absolute(), 'Rust registry config must be absolute')
    return path


def descriptor_stamp(stream):
    before = os.fstat(stream.fileno())
    require(stat.S_ISREG(before.st_mode), 'Executable must be a regular file')
    stream.seek(0)
    digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    after = os.fstat(stream.fileno())
    require((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) ==
            (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns),
            'Executable changed during validation')
    return [after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, digest]


@contextlib.contextmanager
def pinned_executable(path, expected=None):
    path = Path(path)
    require(path.is_absolute() and os.access(path, os.X_OK), 'Verified executable unavailable')
    with path.open('rb') as stream:
        stamp = descriptor_stamp(stream)
        require(expected is None or stamp == expected, 'Executable changed since preclaim; no retry')
        # Execute the verified descriptor, never reopen a checked pathname.
        yield {'executable': '/proc/self/fd/' + str(stream.fileno()),
               'pass_fds': (stream.fileno(),)}


def executable_stamp(path):
    require(Path(path).is_absolute() and os.access(path, os.X_OK), 'Verified executable unavailable')
    with Path(path).open('rb') as stream:
        return descriptor_stamp(stream)


def registered_metadata(cli, config, project, root, expected=None):
    with pinned_executable(cli, expected) as pinned:
        completed = subprocess.run([cli, 'project', 'metadata', '--config', str(config), '--id', project],
                               env=slots.clean_env(), stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=10, check=False, **pinned)
    require(completed.returncode == 0 and len(completed.stdout) <= 4096,
            'Rust project metadata unavailable; update the bridge CLI')
    try:
        value = json.loads(completed.stdout)
    except (ValueError, UnicodeError):
        raise ProjectScreenError('Invalid Rust project metadata') from None
    require(isinstance(value, dict) and set(value) == {'id', 'root', 'type'}
            and value['id'] == project and value['root'] == str(Path(root).resolve(strict=True))
            and value['type'] in ('standard', 'non-git'),
            'Rust registry type/root mismatch')
    return value


def bridge_executable(cfg):
    return ((cfg.get('_runtime') or {}).get('bridge_cli')
            or cfg.get('bridge_cli') or shutil.which('gpt2codex'))


def workspace_binding(cfg, project, root, *, cli_stamp=None):
    cli = bridge_executable(cfg)
    require(isinstance(cli, str) and Path(cli).is_absolute(), 'Rust bridge CLI unavailable')
    config = str(registry_config(cfg))
    with pinned_executable(cli, cli_stamp) as pinned:
        result = subprocess.run(
            [cli, 'workspace', 'queue-storage', '--config', config, '--id', project],
            env=slots.clean_env(), stdin=subprocess.DEVNULL, capture_output=True,
            timeout=10, **pinned)
    if result.returncode:
        diagnostic = result.stderr[:4096].decode('utf-8', 'replace').strip()
        raise ProjectScreenError('Managed Queue storage unavailable: ' + diagnostic)
    require(len(result.stdout) <= 16384, 'Invalid managed Queue storage response')
    try:
        value = json.loads(result.stdout)
        directories = value['directories']
        require(value['id'] == project and value['root'] == root
                and str(Path(root).resolve(strict=True)) == root
                and set(directories) == {'tmp', 'log'},
                'Managed Queue storage registry/root mismatch')
        for kind, (target, dev, ino) in directories.items():
            path = Path(target)
            info = path.lstat()
            require(path.is_absolute() and target == str(path.resolve(strict=True))
                    and path.name == kind and path.parent.name == project
                    and str((Path(root) / ('.' + kind)).resolve(strict=True)) == target
                    and stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == (dev, ino),
                    f'Managed .{kind} changed during validation')
    except (KeyError, TypeError, ValueError, UnicodeError) as exc:
        raise ProjectScreenError('Invalid managed Queue storage response') from exc
    return {'bridge_cli': cli, 'registry_config': config, 'root': root, 'directories': directories}


def require_workspace_binding(binding, project, root, cfg=None):
    if not isinstance(binding, dict):
        raise WorkspaceStorageError('Managed Queue storage approval missing; approve again')
    try:
        observed = workspace_binding(cfg if cfg is not None else binding, project, root)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise WorkspaceStorageError(f'Managed Queue storage validation failed: {exc}') from None
    if observed != binding:
        raise WorkspaceStorageError('Managed Queue storage changed since approval; approve again')


@contextlib.contextmanager
def registry_lease(config):
    # Same directory lock as Rust preference/upgrade transactions. Shared leases
    # permit different projects; upgrades cannot race an admitted Queue turn.
    directory = Path(config).parent / 'projects'
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        require(info.st_uid == os.getuid(), 'Foreign registry directory')
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def preclaim(cfg, project, root, codex):
    cli = bridge_executable(cfg)
    require(isinstance(cli, str) and Path(cli).is_absolute(),
            'Rust bridge CLI unavailable; set bridge_cli')
    config = registry_config(cfg)
    proof = {'cli': cli, 'config': str(config), 'codex': str(codex),
             'cli_stamp': executable_stamp(cli), 'codex_stamp': executable_stamp(codex)}
    proof['metadata'] = registered_metadata(cli, config, project, root, proof['cli_stamp'])
    if proof['metadata']['type'] == 'non-git':
        with pinned_executable(codex, proof['codex_stamp']) as pinned:
            completed = subprocess.run([str(codex), 'exec', '--help'], env=slots.clean_env(),
                                       stdin=subprocess.DEVNULL, capture_output=True, timeout=10, **pinned)
        require(completed.returncode == 0 and len(completed.stdout) <= 262144
                and re.search(rb'(?<![\w-])--skip-git-repo-check(?![\w-])', completed.stdout),
                'Non-git requires codex exec --skip-git-repo-check support; approval not claimed')
    validate_start(proof, project, root, codex)
    return proof


def validate_start(proof, project, root, codex):
    require(isinstance(proof, dict) and proof.get('codex') == str(codex),
            'Missing immutable preclaim validation')
    require(executable_stamp(proof['cli']) == proof['cli_stamp']
            and executable_stamp(codex) == proof['codex_stamp'],
            'Executable changed since preclaim; no retry')
    require(registered_metadata(proof['cli'], proof['config'], project, root, proof['cli_stamp']) == proof['metadata'],
            'Rust registry changed since preclaim; no retry')
    return proof['metadata']['type']


def _proc_stat(pid):
    raw = (Path('/proc') / str(pid) / 'stat').read_text()
    fields = raw.rsplit(')', 1)[1].split()
    return int(fields[1]), int(fields[19])  # parent pid, start ticks


def _children(pid):
    raw = (Path('/proc') / str(pid) / 'task' / str(pid) / 'children').read_text()
    return [int(value) for value in raw.split()]


def _same_binary(pid, path):
    observed = (Path('/proc') / str(pid) / 'exe').stat()
    expected = Path(path).stat()
    return (observed.st_dev, observed.st_ino) == (expected.st_dev, expected.st_ino)


def _socket_directory():
    # Queue canary currently supports Debian's user-owned GNU screen sockets.
    user = pwd.getpwuid(os.getuid()).pw_name
    base = Path('/run/screen') / ('S-' + user)
    info = base.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and not info.st_mode & 0o077 and base.resolve() == base,
            'Project screen socket directory is not verified')
    return base


def _peer(socket_path, server_pid):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(0.5)
        conn.connect(str(socket_path))
        pid, uid, _gid = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        require(pid == server_pid and uid == os.getuid(), 'GNU screen socket peer changed')


def session(project, root):
    """Only the Rust-registered PID/full socket is accepted, never name search."""
    require(isinstance(project, str) and PROJECT_RE.fullmatch(project), 'Project ID invalid')
    root = Path(root).resolve(strict=True)
    record_path = Path.home() / '.local/state/gpt2codex/screen-sessions' / (project + '.json')
    record = slots.read(record_path)
    require(isinstance(record, dict) and record.get('version') == 1
            and record.get('multiplexer', 'screen') == 'screen'
            and record.get('project_id') == project and record.get('root') == str(root)
            and not record.get('tmux') and not record.get('tmux_lifecycle'),
            'Project screen registry identity mismatch')
    expected_name = 'g2c-' + project
    pid = record.get('pid')
    require(type(pid) is int and pid > 0 and record.get('screen_name') == expected_name
            and record.get('full_id') == f'{pid}.{expected_name}',
            'Project screen server identity mismatch')
    gen = slots.generation(pid)
    require(gen['ticks'] == record.get('process_start_ticks') and _same_binary(pid, '/usr/bin/screen'),
            'Project screen process generation/executable changed')
    directory = _socket_directory()
    socket_path = directory / record['full_id']
    st = socket_path.lstat()
    require(stat.S_ISSOCK(st.st_mode) and st.st_uid == os.getuid(),
            'Project screen socket identity invalid')
    _peer(socket_path, pid)
    # A second registry read closes the read-then-connect identity race.
    require(slots.read(record_path) == record and slots.generation(pid) == gen,
            'Project screen changed during verification')
    after = socket_path.lstat()
    require((after.st_dev, after.st_ino) == (st.st_dev, st.st_ino),
            'Project screen socket changed during verification')
    return {'project': project, 'root': str(root), 'pid': pid, 'generation': gen,
            'full_id': record['full_id'], 'socket': [st.st_dev, st.st_ino],
            'directory': str(directory)}


def _recheck(view):
    current = session(view['project'], view['root'])
    require(current == view, 'Project screen server/socket changed')


def _screen(view, arguments):
    _recheck(view)
    env = slots.clean_env()
    env.update({'SCREENDIR': view['directory'], 'LC_ALL': 'C', 'TERM': 'xterm'})
    completed = subprocess.run(['/usr/bin/screen', '-S', view['full_id'], *arguments],
                               cwd=view['root'], env=env, stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=6, check=False)
    if arguments[0] == '-Q':
        _recheck(view)
        if completed.returncode:
            raise ScreenQueryUnavailable('Scoped screen query unavailable')
    require(completed.returncode == 0, 'Scoped screen command rejected')
    require(len(completed.stdout) <= 4096, 'Screen response oversized')
    return completed.stdout.decode('utf-8', 'strict').strip()


def windows(view):
    output = _screen(view, ['-Q', 'windows', '%n:%t '])
    values = output.split()
    if not values:
        raise ScreenQueryUnavailable('Empty screen window inventory')
    require(len(values) <= 32 and all(WINDOW_RE.fullmatch(v) for v in values)
            and len({v.split(':')[0] for v in values}) == len(values),
            'Unverified GNU screen window inventory')
    return values


def _anchor_file(store, project, create=False):
    anchors = store.state_dir / 'project-anchors'
    if create:
        anchors.mkdir(mode=0o700, exist_ok=True)
    slots.private(anchors, True)
    return anchors / (project + '.json')


def _anchor_pid(view):
    # Other windows/children may exist during opt-in setup, but only ONE
    # directly-owned /usr/bin/sleep infinity may be adopted by this helper.
    candidates = []
    for pid in _children(view['pid']):
        try:
            if not _same_binary(pid, '/usr/bin/sleep'):
                continue
            argv = (Path('/proc') / str(pid) / 'cmdline').read_bytes().split(b'\0')
            cwd = os.readlink(f'/proc/{pid}/cwd')
            if argv[-2:] not in ([b'infinity', b''], [b'--', b'infinity']):
                continue
            if cwd != view['root'] or _proc_stat(pid)[0] != view['pid']:
                continue
            candidates.append(pid)
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            raise ProjectScreenError('Cannot verify anchor process') from None
    require(len(candidates) == 1, 'Expected exactly one private screen anchor')
    return candidates[0]


def _old_process_gone(pid, generation):
    """Only an absent PID or a provably different generation is safe to retire."""
    require(type(pid) is int and pid > 0 and isinstance(generation, dict)
            and generation.get('pid') == pid
            and type(generation.get('ticks')) is int
            and isinstance(generation.get('boot'), str),
            'Unsafe old anchor generation; manual inspection required')
    try:
        current = slots.generation(pid)
    except (FileNotFoundError, ProcessLookupError):
        return True
    return current != generation


def _archive_stale_anchor(path, project, view):
    """Preserve a dead predecessor's record; do not overwrite/reuse it."""
    try:
        old = slots.read(path)
    except FileNotFoundError:
        return
    before = old.get('view') if isinstance(old, dict) else None
    require(isinstance(before, dict) and before.get('project') == project
            and before.get('root') == view['root']
            and isinstance(before.get('generation'), dict)
            and before != view and _old_process_gone(before.get('pid'), before['generation'])
            and _old_process_gone(old.get('pid'), old.get('generation')),
            'Old anchor record is live, ambiguous or unrelated; refuse replacement')
    archive = path.with_name(f'{project}.stale-{uuid.uuid4().hex}.json')
    slots.private(path)
    os.link(path, archive, follow_symlinks=False)  # Exclusive, never overwrite evidence.
    os.unlink(path)
    # A failed write afterwards leaves the old record archived and re-runnable.
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def prepare_anchor(store, project, root, *, expected_session=None):
    """Record an existing *anchor-first* Rust-managed project screen only.

    No Codex, screen window, or server is started, replaced or stopped here.
    An authorized caller may preserve and replace a dead predecessor record.
    """
    view = session(project, root)
    if expected_session is not None:
        require(view['full_id'] == expected_session, 'Project screen changed before anchor registration')
    before = windows(view)
    if before != [f'0:{ANCHOR_TITLE}']:
        raise ProjectBusy('project_busy: project screen is not anchor-first or has another window')
    pid = _anchor_pid(view)
    if _children(view['pid']) != [pid]:
        raise ProjectBusy('project_busy: project screen has another process')
    path = _anchor_file(store, project, create=True)
    _archive_stale_anchor(path, project, view)
    try:
        path.lstat()
    except FileNotFoundError:
        pass
    else:
        raise ProjectScreenError('Anchor record still exists after archival')
    saved = {'view': view, 'number': 0, 'pid': pid,
             'generation': slots.generation(pid)}
    slots.write(path, saved)
    return saved


def anchor_ready(store, project, root, *, idle=True):
    view = session(project, root)
    record = slots.read(_anchor_file(store, project))
    require(isinstance(record, dict) and record.get('view') == view
            and type(record.get('number')) is int and 'pid' in record and 'generation' in record,
            'Anchor registry/server mismatch')
    pid = record['pid']
    require(type(pid) is int and pid > 0 and slots.generation(pid) == record['generation']
            and _same_binary(pid, '/usr/bin/sleep')
            and _proc_stat(pid)[0] == view['pid']
            and os.readlink(f'/proc/{pid}/cwd') == view['root'],
            'Anchor process identity mismatch')
    values = windows(view)
    title = f"{record['number']}:{ANCHOR_TITLE}"
    require(title in values, 'Anchor window lost')
    if idle:
        if values != [title] or _children(view['pid']) != [pid]:
            raise ProjectBusy('project_busy: existing manual screen window/process')
        _no_external_codex(view['root'])
    return view, record


def _is_verified_app_server_daemon(proc, daemon_dir):
    """Ignore ONLY a recorded Codex App Server daemon/updater, never a TUI.

    PID files alone are insufficient: a stale PID could identify an unrelated
    Codex process. Require a private owned directory, a regular PID record,
    daemon stdio, and the exact open stderr log inode before exempting it.
    Any missing/ambiguous evidence is fail-closed (the process stays busy).
    """
    import json

    daemon_dir = Path(daemon_dir)
    try:
        st = daemon_dir.lstat()
        # Codex creates PID/log files with the caller's umask (commonly 0664).
        # A strictly private 0700 directory prevents group/other access to them.
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid()
                or st.st_mode & 0o077):
            return False
        if (os.readlink(proc / 'fd' / '0') != '/dev/null'
                or os.readlink(proc / 'fd' / '1') != '/dev/null'):
            return False
        stderr_name = os.readlink(proc / 'fd' / '2')
    except (OSError, ValueError):
        return False

    for name, log_name in (('daemon', 'daemon.stderr.log'),
                           ('daemon-updater', 'daemon-updater.stderr.log')):
        record = daemon_dir / (name + '.pid')
        logfile = daemon_dir / log_name
        try:
            info = record.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1
                    or not 0 < info.st_size <= 4096):
                continue
            data = json.loads(record.read_text(encoding='utf-8'))
            if (not isinstance(data, dict) or type(data.get('pid')) is not int
                    or data['pid'] != int(proc.name) or stderr_name != str(logfile)):
                continue
            log_info = logfile.lstat()
            fd_info = (proc / 'fd' / '2').stat()
            if (stat.S_ISREG(log_info.st_mode) and log_info.st_uid == os.getuid()
                    and (log_info.st_dev, log_info.st_ino)
                    == (fd_info.st_dev, fd_info.st_ino)):
                return True
        except (OSError, ValueError, UnicodeError):
            continue
    return False


def _no_external_codex(root, *, proc_root=None, daemon_directory=None):
    """Best-effort managed-process admission, never an arbitrary kill API.

    proc_root/daemon_directory injection is for isolated regression tests only.
    The live path always inspects the host's /proc and the user's PID records.
    """
    base = Path(root)
    if proc_root is None:
        proc_root = Path('/proc')
    if daemon_directory is None:
        daemon_directory = Path.home() / '.codex' / 'app-server-daemon'
    for proc in Path(proc_root).iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if (proc / 'status').stat().st_uid != os.getuid():
                continue
            comm = (proc / 'comm').read_text().strip()
            if not comm.startswith('codex'):
                continue
            cwd = Path(os.readlink(proc / 'cwd'))
            if cwd == base or base in cwd.parents:
                if _is_verified_app_server_daemon(proc, daemon_directory):
                    continue
                raise ProjectBusy('project_busy: Codex already running in workspace')
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            raise ProjectScreenError('Codex process inspection denied') from None


def launch(store, item, codex, root, prompt, env=None):
    """Single-use launch into a verified idle project screen."""
    if env and any(k.startswith('G2C_PROJECT_SUPERVISOR') for k in env):
        raise ProjectScreenError('Supervisor STOP gate set; project canary forbidden')
    slots.require_legacy_launch_allowed(env)
    proof = item.get("_project_validation")
    validate_start(proof, item["project"], root, codex)
    if item['mode'] == 'workspace-write':
        require_workspace_binding(item.get('_workspace_binding'), item['project'], root)
    view, anchor = anchor_ready(store, item['project'], root)
    require(item.get('_project_anchor', (view, anchor)) == (view, anchor),
            'Project screen or anchor changed since claim')
    slots.require_chatgpt(codex, slots.clean_env())
    # A second check immediately before launch prevents the common manual race.
    require(anchor_ready(store, item['project'], root) == (view, anchor),
            'Project screen or anchor changed before launch')
    slot = slots.prepare_slot(store, item, codex, str(Path(root).resolve()), prompt,
                              backend='project-screen')
    spec = slots.read(slot / 'spec.json')
    title = 'q' + str(item['number']) + '-' + slot.name.rsplit('-', 1)[1]
    require(re.fullmatch(r'q[0-9]+-[0-9a-f]{12}', title), 'Invalid project job title')
    spec.update(project_session=view['full_id'], project_window_title=title,
                project_anchor=anchor)
    slots.write(slot / 'spec.json', spec)
    _screen(view, ['-X', 'screen', '-t', title, sys.executable, '-E', '-s', '-B',
                   str(Path(slots.__file__).resolve()), '--repo-root',
                   str(store.log_dir.parent.parent), 'project-runner', slot.name])
    # Never resubmit this command, even if the runner did not start: the claim
    # and slot have already been committed to durable local state.
    deadline = time.monotonic() + 8
    observation = Observation(slot)
    while time.monotonic() < deadline:
        if (slot / 'runner.claim').exists() or (slot / 'result.json').exists():
            return slot, view, anchor, title
        observation.check(_recheck, view)
        time.sleep(0.05)
    raise ProjectScreenError('Project runner startup unknown; no replay')


class Observation:
    """Retry transport/procfs availability only. Identity mismatches propagate."""
    RETRY_ERRNOS = frozenset((errno.EAGAIN, errno.ECONNABORTED, errno.ECONNREFUSED,
                              errno.ECONNRESET, errno.EINTR, errno.ENOENT, errno.EPIPE,
                              errno.ESRCH, errno.ETIMEDOUT))

    def __init__(self, slot):
        self.slot = slot.name
        self.unavailable = False

    def check(self, operation, *args):
        try:
            verified = operation(*args)
        except (ScreenQueryUnavailable, subprocess.TimeoutExpired, OSError) as exc:
            if isinstance(exc, OSError) and not isinstance(exc, TimeoutError) and exc.errno not in self.RETRY_ERRNOS:
                raise
            if not self.unavailable:
                detail = errno.errorcode.get(getattr(exc, 'errno', None), type(exc).__name__)
                print(f'QUEUE_SCREEN {self.slot}: observation unavailable ({detail}); waiting',
                      file=sys.stderr, flush=True)
            self.unavailable = True
            return False
        self.unavailable = False
        return verified is not False


def _closed_window(view, anchor, title):
    current = windows(view)
    if any(w.endswith(':' + title) for w in current):
        return False
    expected_anchor = f"{anchor['number']}:{ANCHOR_TITLE}"
    require(expected_anchor in current and slots.generation(anchor['pid']) == anchor['generation'],
            'Project anchor identity changed after job window closed')
    return current == [expected_anchor] and _children(view['pid']) == [anchor['pid']]


def wait_turn(slot, view, anchor, title):
    deadline = time.monotonic() + 3660
    observation = Observation(slot)
    while time.monotonic() < deadline:
        if (slot / 'result.json').exists():
            result = slots.read(slot / 'result.json')
            require(result.get('phase') == 'turn_finished', 'Project result identity invalid')
            # The runner writes the result before exiting; wait for only its
            # own screen window to disappear and the anchor to remain.
            close_deadline = min(deadline, time.monotonic() + 10)
            while time.monotonic() < close_deadline:
                if observation.check(_closed_window, view, anchor, title):
                    return result
                time.sleep(0.05)
            raise ProjectScreenError('Project result recorded but exclusive idle state unverified')
        observation.check(_recheck, view)
        time.sleep(0.2)
    raise ProjectScreenError('Project result unknown after timeout; no replay')
