"""Stable local selector for the paired Queue runtime and Qt client."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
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


class RuntimeError(ValueError):
    pass


def config_path():
    return Path.home() / '.config/gpt2codex/github-queue/config.json'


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
                # Older installed bundles have no app-server import. Continue
                # resolving those bundles without weakening the new pairing.
                app_file = actual / APP_SERVER
                worker_file = actual / WORKER
                if (mode == 'prod' and not app_file.exists()
                        and stat.S_ISREG(worker_file.lstat().st_mode)
                        and b'import gpt2codex_queue_app_server' not in worker_file.read_bytes()):
                    checks.remove(app_file)
            for file in checks:
                st = file.lstat()
                if not stat.S_ISREG(st.st_mode) or not os.access(file, os.R_OK if key == 'queue_dir' else os.X_OK):
                    raise OSError()
                evidence[str(file)] = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
        except (OSError, ValueError):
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
            '--queue-config', str(filename), '--queue-repo-root', str(root), *args]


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



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=config_path())
    parser.add_argument('--repo-root')
    parser.add_argument('action', choices=('watch', 'gui', 'queue'))
    parser.add_argument('args', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    filename = args.config.expanduser().absolute()
    try:
        has_config = True
        try:
            cfg = launcher_config(filename)
        except FileNotFoundError:
            if args.action != 'gui':
                raise
            cfg = {}
            has_config = False
        command = args.args
        control = args.action == 'queue' and command[:1] in (['runtime-status'], ['runtime-switch'])
        # Management commands remain available to diagnose or recover a
        # missing selected build. All other commands enter the selected set.
        selected = None if control else selection(cfg)
        if args.action == 'gui':
            if selected:
                argv = gui_argv(selected, filename, workspace(cfg, args.repo_root), command)
            else:
                argv = [PROD['gui']]
                if has_config:
                    argv += ['--queue-config', str(filename)]
                if args.repo_root:
                    argv += ['--queue-repo-root', str(workspace(cfg, args.repo_root))]
                argv += command
        else:
            if args.action == 'watch':
                command = ['watch', *command]
            selected = selected or {'queue_dir': str(Path(__file__).resolve().parent)}
            argv = worker_argv(selected, filename, workspace(cfg, args.repo_root), command)
        env = os.environ.copy()
        env.pop('G2C_QUEUE_LAUNCHER', None)
        if args.action == 'watch':
            env['G2C_QUEUE_LAUNCHER'] = '1'
        os.execve(argv[0], argv, env)
    except (OSError, ValueError, TypeError) as exc:
        parser.exit(2, f'Queue runtime: {exc}\n')


if __name__ == '__main__':
    main()
