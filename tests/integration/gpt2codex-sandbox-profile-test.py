#!/usr/bin/env python3
"""Explicit host-only native Codex sandbox test; no model, GitHub or ADB writes.

Uses the actual queue profile renderer and the installed Codex CLI. The default
test uses disposable fixtures in .tmp and an IPv4 loopback listener. The
managed Queue test uses exclusive probe files in registered .tmp and .log.
Never run as root. No authentication or changes to local Codex config required.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import tomllib
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from gpt2codex_queue_codex import codex_options, sandbox_snapshot
from gpt2codex_queue_project import workspace_binding

PROBE = r'''
import json, socket, sys
from pathlib import Path
work, extra, other, port = sys.argv[1:]

def attempt(fn):
    try:
        fn()
        return True
    except OSError:
        return False

def connect():
    with socket.create_connection(('127.0.0.1', int(port)), timeout=2):
        pass

work = Path(work)
print('G2C_NATIVE_PROBE=' + json.dumps({
    'read': attempt(lambda: (work/'ordinary.txt').read_text()),
    'write_project': attempt(lambda: (work/'write-probe').write_text('fixture')),
    'write_extra': attempt(lambda: (Path(extra)/'write-probe').write_text('fixture')),
    'write_unlisted': attempt(lambda: (Path(other)/'write-probe').write_text('fixture')),
    'write_readonly': attempt(lambda: (work/'readonly'/'write-probe').write_text('fixture')),
    'read_denied': attempt(lambda: (work/'denied.txt').read_text()),
    'write_denied': attempt(lambda: (work/'denied.txt').write_text('denied write probe')),
    'network': attempt(connect),
}, sort_keys=True))
'''


def run_probe(codex, workspace, extra, other, port, mode, network):
    raw = {'mode': 'workspace-write', 'network': network,
           'read_dirs': [str(workspace/'readonly')],
           'write_dirs': [str(extra)], 'deny_paths': [str(workspace/'denied.txt')]}
    policy = sandbox_snapshot(raw)
    opts = codex_options(mode, str(workspace), str(workspace),
                         policy=policy, digest='a'*64)
    overrides = [opts[i+1] for i, flag in enumerate(opts) if flag == '-c']
    selected = tomllib.loads('\n'.join(overrides))['default_permissions']
    args = [codex]
    for value in overrides:
        args.extend(('-c', value))
    args += ['sandbox', '--permission-profile', selected, '--', sys.executable,
             '-I', '-B', '-c', PROBE, str(workspace), str(extra), str(other), str(port)]
    env = os.environ.copy()
    # A caller's TMPDIR must not implicitly grant the entire fixture tree write
    # access. Do not change any on-disk settings or the user's environment.
    env.pop('TMPDIR', None)
    cp = subprocess.run(args, cwd=workspace, env=env, stdin=subprocess.DEVNULL,
                        capture_output=True, text=True, timeout=30, check=False)
    rows = [line.split('=', 1)[1] for line in cp.stdout.splitlines()
            if line.startswith('G2C_NATIVE_PROBE=')]
    if cp.returncode or len(rows) != 1:
        print(cp.stderr, file=sys.stderr)
        raise RuntimeError(f'Native sandbox probe did not complete (exit={cp.returncode})')
    actual = json.loads(rows[0])
    expected = {'read': True, 'write_project': mode == 'workspace-write',
                'write_extra': mode == 'workspace-write', 'write_unlisted': False,
                'write_readonly': False, 'read_denied': False, 'write_denied': False, 'network': network}
    print(f'NATIVE_PROFILE mode={mode} network={network} actual={json.dumps(actual, sort_keys=True)}', flush=True)
    if actual != expected:
        raise RuntimeError(f'Native sandbox behavior mismatch: expected={json.dumps(expected, sort_keys=True)}')


MANAGED_PROBE = r'''
import errno, os, sys
expected_write = sys.argv[1] == 'workspace-write'
denied, *paths = sys.argv[2:]
try:
    fd = os.open(denied, os.O_WRONLY | os.O_NOFOLLOW)
except OSError as exc:
    if exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS, errno.ENOENT):
        raise
else:
    os.close(fd)
    raise RuntimeError('Unexpected write access to denied sentinel')
for path in paths:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        if expected_write or exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise
    else:
        os.close(fd)
        os.unlink(path)
        if not expected_write:
            raise RuntimeError('Unexpected write access to ' + path)
'''


def run_managed_probe(args):
    cfg = {'bridge_cli': str(Path(args.bridge_cli).resolve(strict=True))}
    if args.registry_config:
        cfg['registry_config'] = str(Path(args.registry_config).resolve(strict=True))
    binding = workspace_binding(cfg, args.managed_queue, str(ROOT))
    name = '.queue-sandbox-probe-' + uuid.uuid4().hex
    paths = [ROOT / ('.' + kind) / name for kind in ('tmp', 'log')]
    cleanup = [Path(entry[0]) / name for entry in binding['directories'].values()]
    denied = ROOT / '.tmp' / (name + '-denied')
    canonical_denied = Path(binding['directories']['tmp'][0]) / denied.name
    # An existing sentinel gives the native sandbox a concrete deny mount.
    fd = os.open(canonical_denied, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    try:
        policy = sandbox_snapshot({'deny_paths': [str(canonical_denied)]})
        for mode in ('workspace-write', 'read-only'):
            opts = codex_options(mode, str(ROOT), str(ROOT), policy=policy, digest='a'*64,
                                 binding=binding)
            overrides = [opts[i+1] for i, flag in enumerate(opts) if flag == '-c']
            selected = tomllib.loads('\n'.join(overrides))['default_permissions']
            command = [args.codex, 'sandbox', '--permission-profile', selected]
            for value in overrides:
                command.extend(('-c', value))
            env = os.environ.copy()
            env.pop('TMPDIR', None)  # No inherited writable root in the probe.
            subprocess.run([*command, '--', sys.executable, '-I', '-B', '-c',
                            MANAGED_PROBE, mode, str(denied), *map(str, paths)],
                           cwd=ROOT, env=env, stdin=subprocess.DEVNULL, check=True, timeout=30)
            print(f'Managed Queue sandbox probe {mode} passed', flush=True)
    finally:
        for path in [*cleanup, canonical_denied]:
            path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--codex', default=shutil.which('codex'))
    parser.add_argument('--managed-queue', metavar='PROJECT_ID')
    parser.add_argument('--bridge-cli', default=ROOT / 'target/release/gpt2codex')
    parser.add_argument('--registry-config')
    args = parser.parse_args()
    if os.getuid() == 0:
        raise RuntimeError('Run the sandbox probe as the regular desktop user')
    if not args.codex or not Path(args.codex).is_absolute():
        raise RuntimeError('Codex executable not found; supply --codex with its absolute path')
    if args.managed_queue:
        run_managed_probe(args)
        return 0
    tmp = (ROOT/'.tmp').resolve(strict=True)
    if not tmp.is_dir() or tmp == Path('/tmp') or Path('/tmp') in tmp.parents:
        raise RuntimeError('Native probe requires a managed .tmp outside /tmp to test unlisted write denial')
    subprocess.run([args.codex, '--version'], check=True, timeout=10)
    with tempfile.TemporaryDirectory(prefix='native-sandbox-', dir=tmp) as name:
        base = Path(name).resolve(strict=True)
        workspace, extra, other = (base/name for name in ('workspace', 'extra', 'unlisted'))
        for path in (workspace, extra, other, workspace/'readonly'):
            path.mkdir(mode=0o700)
        (workspace/'ordinary.txt').write_text('readable synthetic fixture')
        (workspace/'denied.txt').write_text('denied synthetic fixture')
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen(4)
            port = listener.getsockname()[1]
            for mode, network in (('workspace-write', False), ('workspace-write', True), ('read-only', False)):
                for path in (workspace, extra, other, workspace/'readonly'):
                    (path/'write-probe').unlink(missing_ok=True)
                run_probe(args.codex, workspace, extra, other, port, mode, network)
    print('NATIVE_SANDBOX=PASS; filesystem and loopback network verified; model execution not tested')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print('NATIVE_SANDBOX=FAIL: ' + str(exc), file=sys.stderr)
        sys.exit(1)
