"""Stable local selector for the paired Queue runtime and Qt client."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

WORKER = 'gpt2codex-github-queue.py'
SCREEN = 'gpt2codex_queue_screen.py'
APP_SERVER = 'gpt2codex_queue_app_server.py'
MODULES = (
    WORKER, SCREEN, APP_SERVER, 'gpt2codex_queue_codex.py', 'gpt2codex_queue_dispatch.py',
    'gpt2codex_queue_documents.py', 'gpt2codex_queue_handoff.py', 'gpt2codex_queue_patches.py',
    'gpt2codex_queue_project.py', 'gpt2codex_queue_recovery.py',
    'gpt2codex_queue_rules.py', 'gpt2codex_queue_runtime.py',
)
PROD = {'bridge_cli': '/usr/bin/gpt2codex', 'queue_dir': '/usr/share/gpt2codex',
        'gui': '/usr/bin/gpt2codex-gui'}
SERVICE = 'gpt2codex-github-queue.service'
MANIFEST = 'runtime-manifest.json'
BACKENDS = ('konsole', 'qtermwidget')


class RuntimeError(ValueError):
    pass


def config_path():
    return Path.home() / '.config/gpt2codex/github-queue/config.json'


def digest_file(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def production_files(paths):
    queue = Path(paths['queue_dir'])
    files = {name: queue / name for name in MODULES}
    files.update({key: Path(paths[key]) for key in ('bridge_cli', 'gui')})
    # Package resources are relative to the data directory, including when
    # Debian's inspection runs against an unpacked package.
    prefix = queue.parent.parent
    files.update({
        'backends.json': queue / 'backends.json',
        'desktop': queue.parent / 'applications/gpt2codex.desktop',
        'launcher': prefix / 'bin/gpt2codex-open',
    })
    for backend in BACKENDS:
        name = f'libgpt2codex-backend-{backend}.so'
        candidates = sorted(prefix.glob(f'lib/*/gpt2codex/backends/{name}'))
        if len(candidates) != 1:
            raise RuntimeError(f'PROD requires exactly one {backend} backend at {prefix / "lib"}')
        files[backend] = candidates[0]
    if len({files[backend].parent for backend in BACKENDS}) != 1:
        raise RuntimeError('PROD Qt backends must be installed together')
    return files


def production_manifest(files, revision, version):
    hashes = {}
    for name, file in files.items():
        try:
            if not stat.S_ISREG(file.lstat().st_mode):
                raise OSError()
            if name == 'launcher' and not os.access(file, os.X_OK):
                raise OSError()
            hashes[name] = digest_file(file)
        except OSError:
            raise RuntimeError(f'PROD runtime missing or unusable: {file}') from None
    return {'format': 1, 'source_revision': revision, 'package_version': version, 'files': hashes}


def manifest_bytes(manifest):
    return (json.dumps(manifest, sort_keys=True, indent=2) + '\n').encode()


def verify_production(paths):
    path = Path(paths['queue_dir']) / MANIFEST
    try:
        if not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_size > 16384:
            raise ValueError()
        raw = path.read_bytes()
        manifest = json.loads(raw)
        revision, version = manifest['source_revision'], manifest['package_version']
        if (len(revision) != 64 or any(c not in '0123456789abcdef' for c in revision)
                or not isinstance(version, str) or not version
                or raw != manifest_bytes(manifest)):
            raise ValueError()
    except FileNotFoundError:
        raise RuntimeError(f'PROD package is missing its runtime manifest: {path}') from None
    except (OSError, ValueError, TypeError, KeyError):
        raise RuntimeError(f'Invalid PROD runtime manifest: {path}') from None
    files = production_files(paths)
    actual = production_manifest(files, revision, version)
    if actual.keys() != manifest.keys() or manifest.get('format') != 1 or not isinstance(manifest.get('files'), dict):
        raise RuntimeError(f'Invalid PROD runtime manifest: {path}')
    for name in sorted(actual['files'].keys() | manifest['files'].keys()):
        if actual['files'].get(name) != manifest['files'].get(name):
            raise RuntimeError(f'PROD generation mismatch: {name}; reinstall the complete package')
    return {'generation': hashlib.sha256(raw).hexdigest(),
            'source_revision': revision, 'package_version': version,
            'backend_dir': str(files[BACKENDS[0]].parent)}


def selection(cfg, mode=None):
    if 'runtime_mode' not in cfg and 'runtime_paths' not in cfg and mode is None:
        return None
    if mode is None:
        mode = cfg.get('runtime_mode', 'prod')
    if mode not in ('prod', 'dev'):
        raise RuntimeError('runtime_mode must be prod or dev')
    sets = cfg.get('runtime_paths', {})
    if not isinstance(sets, dict) or set(sets) - {'prod', 'dev'}:
        raise RuntimeError('runtime_paths must contain only prod/dev sets')
    paths = sets.get(mode, PROD if mode == 'prod' else None)
    if not isinstance(paths, dict) or paths.keys() != PROD.keys():
        raise RuntimeError(f'Incomplete runtime_paths.{mode}: bridge_cli, queue_dir and gui required')
    result = {}
    evidence = {}
    production = sets.get('prod', PROD)
    for key, raw in paths.items():
        if not isinstance(raw, str) or not Path(raw).is_absolute():
            raise RuntimeError(f'runtime_paths.{mode}.{key} must be absolute')
        path = Path(raw)
        try:
            actual = path.resolve(strict=True)
            checks = [actual]
            if key == 'queue_dir':
                checks = [actual / name for name in MODULES]
            for file in checks:
                try:
                    st = file.lstat()
                except OSError:
                    raise RuntimeError(f'{mode.upper()} runtime missing or unusable: {file}') from None
                if not stat.S_ISREG(st.st_mode) or not os.access(file, os.R_OK if key == 'queue_dir' else os.X_OK):
                    raise RuntimeError(f'{mode.upper()} runtime missing or unusable: {file}')
                evidence[str(file)] = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
        except (OSError, ValueError) as exc:
            if isinstance(exc, RuntimeError):
                raise
            raise RuntimeError(f'{mode.upper()} runtime missing or unusable: {key}: {path}') from None
        # DEV must actually use a development bundle. An incomplete or
        # missing inactive DEV set must never prevent PROD from running.
        counterpart = production.get(key) if isinstance(production, dict) else None
        if mode == 'dev' and isinstance(counterpart, str) and Path(counterpart).is_absolute():
            try:
                shared = actual.samefile(counterpart)
            except OSError:
                shared = False
            if shared:
                raise RuntimeError(f'DEV runtime shares PROD component: {key}')
        result[key] = str(actual)
    result['mode'] = mode
    if mode == 'prod':
        return {**result, **verify_production(result)}
    result['generation'] = hashlib.sha256(
        json.dumps([result, evidence], sort_keys=True).encode()).hexdigest()
    return result


def workspace(cfg, repo_root):
    root = Path(repo_root or cfg.get('project_roots', {}).get('gpt2codex', ''))
    if not root.is_absolute() or not root.is_dir():
        raise RuntimeError('Use --repo-root or configure the absolute gpt2codex workspace in project_roots')
    return root.resolve()


def worker_argv(selected, filename, root, command):
    return [sys.executable, '-E', '-s', '-B', str(Path(selected['queue_dir']) / WORKER),
            '--config', str(filename), '--repo-root', str(root), *command]


def gui_argv(selected, filename, root, args):
    return [selected['gui'], '--bridge-cli', selected['bridge_cli'],
            '--queue-helper', str(Path(selected['queue_dir']) / SCREEN),
            '--queue-config', str(filename),
            *(['--queue-repo-root', str(root)] if root is not None else []), *args]


def launcher_config(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise RuntimeError('Invalid private Queue configuration')
        raw = stream.read(65537)
        if len(raw) > 65536:
            raise RuntimeError('Queue configuration too large')
        def unique(pairs):
            obj = dict(pairs)
            if len(obj) != len(pairs):
                raise RuntimeError('Duplicate local configuration key')
            return obj
        cfg = json.loads(raw, object_pairs_hook=unique)
        if not isinstance(cfg, dict) or cfg.get('version') != 1:
            raise RuntimeError('Invalid Queue configuration version')
        return cfg


def verify_launch(proof):
    current = selection(launcher_config(proof['config']))
    if (current != proof['selection'] or current is None
            or Path(__file__).resolve().parent != Path(current['queue_dir'])):
        raise RuntimeError('Selected runtime changed before launch')


def verify_gui_ui(selected):
    if selected['mode'] != 'dev':
        return
    try:
        probe = subprocess.run([selected['gui'], '--runtime-ui-protocol'], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=4)
        if probe.returncode == 0 and probe.stdout == b'gpt2codex-runtime-ui-1\n':
            return
    except (OSError, subprocess.SubprocessError):
        pass
    raise RuntimeError(f'DEV GUI cannot show the runtime identity; rebuild or update {selected["gui"]}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=config_path())
    parser.add_argument('--repo-root')
    parser.add_argument('--expect-generation', help='Require this selected GUI generation before launch')
    parser.add_argument('--desktop', action='store_true', help='Show desktop notifications for launch errors')
    parser.add_argument('action', choices=('watch', 'gui', 'queue'))
    parser.add_argument('args', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    filename = args.config.expanduser().absolute()
    try:
        try:
            cfg = launcher_config(filename)
        except FileNotFoundError:
            if args.action != 'gui':
                raise
            cfg = {}
        command = args.args
        control = args.action == 'queue' and command[:1] in (['runtime-status'], ['runtime-switch'])
        # Management commands remain available to diagnose or recover a
        # missing selected build. All other commands enter the selected set.
        selected = None if control else selection(cfg)
        env = os.environ.copy()
        for key in ('G2C_QUEUE_LAUNCHER', 'G2C_GUI_RUNTIME', 'G2C_GUI_LAUNCHER'):
            env.pop(key, None)
        if args.action == 'gui':
            managed = selected is not None
            selected = selected or selection({}, 'prod')
            if args.expect_generation and selected['generation'] != args.expect_generation:
                raise RuntimeError('Selected GUI generation changed; refresh runtime status and reopen')
            verify_gui_ui(selected)
            env['G2C_GUI_RUNTIME'] = json.dumps({**selected, 'managed': managed})
            env['G2C_GUI_LAUNCHER'] = str(Path(__file__).resolve())
            if managed or args.repo_root:
                root = workspace(cfg, args.repo_root)
            else:
                root = None
            argv = gui_argv(selected, filename, root, command)
        else:
            if args.action == 'watch':
                command = ['watch', *command]
            selected = selected or {'queue_dir': str(Path(__file__).resolve().parent)}
            argv = worker_argv(selected, filename, workspace(cfg, args.repo_root), command)
        if args.action == 'watch':
            env['G2C_QUEUE_LAUNCHER'] = '1'
        os.execve(argv[0], argv, env)
    except (OSError, ValueError, TypeError) as exc:
        if args.desktop:
            try:
                subprocess.run(['/usr/bin/notify-send', 'gpt2codex', str(exc)],
                               stdin=subprocess.DEVNULL, timeout=3, check=False)
            except (OSError, subprocess.SubprocessError):
                pass
        parser.exit(2, f'Queue runtime: {exc}\n')


if __name__ == '__main__':
    main()
