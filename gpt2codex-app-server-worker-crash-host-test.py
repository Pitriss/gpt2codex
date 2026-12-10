#!/usr/bin/env python3
"""Opt-in host test for one real turn, isolated Workers and Qt Console clients."""
import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid

import gpt2codex_queue_app_server as app
import gpt2codex_queue_handoff as handoff

ROOT = Path(__file__).resolve().parent
NUMBER = 13


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


queue = load('isolated_queue', 'gpt2codex-github-queue.py')
host = load('isolated_host', 'gpt2codex-app-server-host-test.py')


class FixtureGitHub:
    """Local receipt and handoff outbox sink. This helper has no GitHub client."""
    def __init__(self, path):
        self.path = path

    def validate_repo(self):
        pass

    def issue(self, number):
        return {'number': number, 'id': number, 'state': 'open'}

    def actor_id(self):
        return 1

    def issue_comments(self, number):
        if self.path.is_file():
            return [json.loads(line) for line in self.path.read_text().splitlines()]
        return []

    def comment(self, number, body):
        with self.path.open('a') as stream:
            stream.write(json.dumps({'body': body, 'user': {'id': self.actor_id()}}) + '\n')

    def close(self, number):
        pass


def current_job(store):
    with store.lock():
        return store.load()['jobs'][str(NUMBER)]


def fixture_worker(path, phase):
    if Path.home() != path / 'home':
        raise RuntimeError('Testovací Worker potřebuje izolovaný domov')
    store = queue.Store(path)
    request = json.loads((path / 'fixture.json').read_text())
    cfg = request['cfg']
    api = FixtureGitHub(store.log_dir / 'fixture-comments.jsonl')
    if phase == 'start':
        job = current_job(store)
        with queue.project_execution_lock(store, job['project']):
            child = queue.launch_app_endpoint(store, cfg, job, request['prompt'])
            return queue.watch_app_session(api, store, cfg, job, child=child)
    result = queue.resume_app_job(api, store, cfg, NUMBER)
    queue.reconcile_handoffs(api, store, cfg)
    return result


@contextlib.contextmanager
def fixture_process(path, env, name, args):
    with (path / '.log' / f'{name}.log').open('wb') as log:
        child = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    with contextlib.ExitStack() as stack:
        pidfd = os.pidfd_open(child.pid)
        stack.callback(os.close, pidfd)
        generation = app.endpoint_generation(child.pid)

        def terminate():
            if child.poll() is None:
                host.require(app.process_matches(generation), 'Generace testovacího procesu se změnila')
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            child.wait(timeout=10)

        try:
            yield child, terminate
        finally:
            terminate()


def worker_process(path, env, phase):
    args = [sys.executable, '-B', str(Path(__file__).resolve()), '--fixture-worker', phase, str(path)]
    return fixture_process(path, env, f'worker-{phase}', args)


def trace_rows(store):
    paths = list(store.log_dir.glob('app-rpc-*.jsonl'))
    host.require(len(paths) == 1, 'Očekáván právě jeden RPC audit')
    return [json.loads(line) for line in paths[0].read_bytes().split(b'\n')[:-1]]


def child_of(pid, parent):
    try:
        while pid > 1:
            fields = (Path('/proc') / str(pid) / 'stat').read_text().rsplit(')', 1)[1].split()
            pid = int(fields[1])
            if pid == parent:
                return True
    except (OSError, ValueError, IndexError):
        pass
    return False


@contextlib.contextmanager
def gui_console(path, env, gui_tests, backend, store, key, phase):
    trace_start = trace_rows(store)[-1]['seq']
    gui_env = {**env, 'QT_QPA_PLATFORM': 'offscreen', 'QT_QPA_PLATFORMTHEME': 'generic',
               'G2C_CRASH_FIXTURE': str(path), 'G2C_CRASH_TERMINAL': backend,
               'G2C_CRASH_CONSOLE_KEY': key, 'XDG_CONFIG_HOME': str(path / 'gui-config'),
               'XDG_DATA_HOME': str(path / 'gui-data'), 'XDG_CACHE_HOME': str(path / 'gui-cache')}
    # Keep display and application state inside the fixture. The opt-in
    # Qt test creates a real QueueActivityPage and launches the real CLI.
    with fixture_process(path, gui_env, 'gui-' + phase,
                         [gui_tests, 'queueConsoleCrashClient']) as (gui, kill_gui):
        def subscribed():
            host.require(gui.poll() is None, f'Testovací GUI {phase} skončilo před připojením')
            rows = [r for r in trace_rows(store) if r['seq'] > trace_start]
            started = {r.get('peer') for r in rows if r['direction'] == 'notification'
                       and r['method'] == 'turn/started' and r['status'] == 'sent'}
            return next((r['peer'] for r in rows if r['direction'] == 'downstream'
                         and r['method'] == 'thread/resume' and r['status'] == 'ok'
                         and r.get('peer') in started and child_of(r['peer'], gui.pid)), None)

        peer = wait_for(subscribed, f'GUI {phase} neobnovilo odběr aktivního turnu', timeout=18)
        with contextlib.ExitStack() as stack:
            pidfd = os.pidfd_open(peer)
            stack.callback(os.close, pidfd)
            host.require(child_of(peer, gui.pid), 'TUI nepatří testovacímu GUI')
            try:
                yield gui, kill_gui, peer
            finally:
                if gui.poll() is None:
                    (path / f'gui-exit-{gui.pid}').touch()
                    gui.wait(timeout=10)
                # The pidfd belongs to the already confirmed fixture client.
                with contextlib.suppress(ProcessLookupError):
                    signal.pidfd_send_signal(pidfd, signal.SIGKILL)


def wait_for(predicate, label, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.1)
    raise RuntimeError(label)


def run(codex, manual, gui_tests=None, backend='qtermwidget'):
    try:
        version = subprocess.run([codex, '--version'], check=True, capture_output=True,
                                 timeout=10).stdout.decode(errors='replace').strip()
    except (OSError, subprocess.SubprocessError):
        version = ''
    print(f'Verze Codex CLI (diagnostika): {version[:160]!r}' if version else
          'Verze Codex CLI (diagnostika): nedostupná', flush=True)
    with tempfile.TemporaryDirectory(prefix='app-crash-', dir=ROOT / '.tmp') as scratch:
        path = Path(scratch).resolve()
        with host.isolated_env(path) as env:
            for name in ('home', 'project', '.tmp', '.log'):
                (path / name).mkdir(mode=0o700)
            cwd = str(path / 'project')
            # Use a fixture-only config. No read or write of the active Queue configuration.
            trust = 'projects={' + json.dumps(cwd) + '={trust_level="untrusted"}}'
            (Path(env['CODEX_HOME']) / 'config.toml').write_text(trust + '\n')
            env['HOME'] = str(path / 'home')
            previous_home = os.environ.get('HOME')
            os.environ['HOME'] = env['HOME']
            try:
                store = queue.Store(path)
            finally:
                if previous_home is None:
                    os.environ.pop('HOME', None)
                else:
                    os.environ['HOME'] = previous_home
            config = {'version': queue.VERSION, 'repository': 'fixture/local',
                      'allowed_authors': ['fixture'], 'worker_hostname': socket.gethostname(),
                      'codex_bin': codex, 'token_file': str(path / 'unused-token'),
                      'project_roots': {'fixture': cwd}}
            config_path = path / 'queue-config.json'
            config_path.touch(mode=0o600)
            config_path.write_text(json.dumps(config))
            cfg = {**config, '_preapproval_config_path': str(config_path)}
            job = {'number': NUMBER, 'id': NUMBER, 'project': 'fixture', 'status': 'running',
                   'backend': app.BACKEND, 'mode': 'read-only', 'digest': 'a' * 64,
                   'handoff_nonce': uuid.uuid4().hex, 'handoff_version': 1,
                   'handoff_artifacts_required': True, 'worker_host': cfg['worker_hostname'],
                   'artifact_root': cwd, 'app_root': queue.app_root_identity(cwd),
                   'app_sandbox': {'type': 'readOnly', 'networkAccess': False}}
            report = dict.fromkeys(handoff.FIELDS, [])
            report.update(issue=NUMBER, request_sha256=job['digest'], run_nonce=job['handoff_nonce'],
                          implemented=['Izolovaný test dokončen.'], artifacts=[])
            host.require(handoff.project_report({**job, 'status': 'done', 'exit_code': 0},
                                                report)[1] == 'structured_report',
                         'Očekávaný report fixture se nedá bezpečně publikovat')
            seconds = 45 if gui_tests else 35 if manual else 12
            prompt = (f'Run sleep {seconds} in the command tool and wait for that command to exit. '
                      'Then report the result in the final answer. Use these exact report values: '
                      + json.dumps(report, ensure_ascii=False) + handoff.instruction({
                          **job, '_artifact_report': True, '_handoff_nonce': job['handoff_nonce']}))
            job['app_prompt_digest'] = hashlib.sha256(prompt.encode()).hexdigest()
            job['app_claim'] = queue.app_claim_binding(job)
            (path / 'fixture.json').write_text(json.dumps({'cfg': cfg, 'prompt': prompt}))
            with store.lock():
                store.save({'version': 1, 'jobs': {str(NUMBER): job}})
            endpoint = None
            try:
                with contextlib.ExitStack() as clients:
                    first, kill_first = clients.enter_context(worker_process(path, env, 'start'))
                    def active():
                        host.require(first.poll() is None, 'První testovací Worker předčasně skončil')
                        current = current_job(store)
                        return current if current.get('app_turn_state', {}).get('active') else None

                    before = wait_for(active, 'Chybí aktivní testovací turn')
                    endpoint = before['app_console']
                    snapshot = before['app_turn_state']
                    binding = (snapshot['thread'], snapshot['active'])
                    def check_active(label):
                        observed = app.observe_endpoint(endpoint, store.tmp_dir.resolve(), job['app_claim'])
                        host.require((observed['thread'], observed['active']) == binding,
                                     f'{label}: chybí přesný aktivní turn')

                    if gui_tests:
                        key = queue.console_key(before)
                        with gui_console(path, env, gui_tests, backend, store, key, 'first') as (first_gui, kill_gui, peer):
                            check_active('Před pádem GUI')
                            kill_gui()
                            host.require(first_gui.returncode == -signal.SIGKILL, 'GUI nepřijalo SIGKILL')
                            wait_for(lambda: any(r['direction'] == 'downstream' and r['method'] == 'connection'
                                                 and r['status'] == 'closed' and r.get('peer') == peer
                                                 for r in trace_rows(store)),
                                     'Pád GUI neodpojil jeho klienta', timeout=8)
                            check_active('Po pádu GUI')
                            host.require(first.poll() is None, 'Pád GUI ukončil i testovací Worker')
                        second_gui, _, _ = clients.enter_context(
                            gui_console(path, env, gui_tests, backend, store, key, 'second'))
                        check_active('Po připojení druhého GUI')
                        print('PASS pád GUI a nové připojení ke stejnému aktivnímu turnu', flush=True)

                    kill_first()
                    host.require(first.returncode == -signal.SIGKILL, 'Testovací Worker nepřijal SIGKILL')
                    check_active('Po pádu Workeru')
                    if gui_tests:
                        host.require(second_gui.poll() is None, 'Pád Workeru ukončil druhé testovací GUI')
                    print(f'Po ukončení testovacího Workeru běží turn {binding[1]} v threadu {binding[0]}',
                          flush=True)
                    if manual:
                        print('Ve druhém terminálu lze připojit nativní TUI pomocí příkazu níže.', flush=True)
                        print(shlex.join(app.tui_argv(codex, endpoint['socket'], cwd, binding[0])),
                              flush=True)
                        input('Potvrď aktivní turn a stiskni Enter do vypršení krátkého příkazu. ')
                    with worker_process(path, env, 'recover') as (second, _):
                        wait_for(lambda: 'original active turn' in
                                 (path / '.log' / 'worker-recover.log').read_text(),
                                 'Druhý Worker nezaznamenal původní aktivní turn', timeout=10)
                        try:
                            recovered = second.wait(timeout=100)
                        except subprocess.TimeoutExpired:
                            raise RuntimeError('Druhý testovací Worker se nedočkal výsledku původního turnu '
                                               '(turn/completed)') from None
                        host.require(recovered == 0, 'Druhý testovací Worker nedokončil úlohu')
                    after = current_job(store)
                    host.require(after['app_console'] == endpoint and after['thread_id'] == binding[0],
                                 'Endpoint nebo thread se změnil')
                    report_path = queue.app_report_path(store, after)
                    _, diagnostic = handoff.render({**after, 'status': 'done', 'exit_code': 0}, report_path)
                    host.require(after['app_turn_state']['turns'] == [
                        {'id': binding[1], 'origin': 'queue', 'outcome': 'completed'}],
                        f"Původní turn má outcome {after['app_turn_state']['outcome']!r}; report {diagnostic}")
                    host.require(diagnostic == 'structured_report', 'Chybí ověřený report původního turnu')
                    api = FixtureGitHub(store.log_dir / 'fixture-comments.jsonl')
                    host.require(after['status'] == 'done' and after['handoff']['phase'] == 'published'
                                 and sum(row['body'] == after['handoff']['body']
                                         for row in api.issue_comments(NUMBER)) == 1,
                                 'Chybí jediný lokální handoff')
                rows = trace_rows(store)
                host.require(not any(r['direction'] == 'upstream' and r['method'] == 'turn/interrupt'
                                     for r in rows), 'Odpojení vyvolalo přerušení turnu')
                for method in ('initialize', 'account/read', 'thread/start', 'turn/start', 'turn/completed'):
                    calls = [r['status'] for r in rows
                             if r['direction'] == 'upstream' and r['method'] == method]
                    # Console clients can read the account over the same endpoint.
                    expected = {'account/read': 'ok' in calls, 'turn/completed': calls == ['received']}
                    host.require(expected.get(method, calls == ['ok']),
                                 f'Neočekávaný výsledek nebo počet volání {method}')
                host.require(app.binding_ok(endpoint, store.tmp_dir.resolve()),
                             'Zavření Console ukončilo endpoint')
                print('PASS stejný app-server, thread, turn a jeden lokální handoff', flush=True)
            finally:
                for log in store.log_dir.glob('app-endpoint-*.log'):
                    with contextlib.suppress(OSError):
                        for line in log.read_text(errors='replace').splitlines():
                            if line.startswith('APP_ENDPOINT:'):
                                print(line, file=sys.stderr, flush=True)
                with store.lock():
                    state = store.load()
                    row = state['jobs'].pop(str(NUMBER), None)
                    endpoint = endpoint or (row or {}).get('app_console')
                    store.save(state)
                if endpoint:
                    wait_for(lambda: not app.process_matches(endpoint['endpoint'])
                             and not app.process_matches(endpoint['server']),
                             'Izolovaný endpoint neukončil testovací relaci', timeout=15)


def main():
    if len(sys.argv) == 4 and sys.argv[1] == '--fixture-worker':
        return fixture_worker(Path(sys.argv[3]), sys.argv[2])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--approve-host-e2e', action='store_true', required=True)
    parser.add_argument('--manual', action='store_true')
    parser.add_argument('--gui-tests', type=Path, help='Built gpt2codex-gui-tests for the Qt-only crash phase')
    parser.add_argument('--terminal-backend', choices=('konsole', 'qtermwidget'), default='qtermwidget')
    parser.add_argument('--codex', default=shutil.which('codex'))
    args = parser.parse_args()
    if not args.codex:
        parser.error('Zadej cestu k hostitelskému Codexu pomocí --codex')
    if args.gui_tests is not None and not os.access(args.gui_tests, os.X_OK):
        parser.error('--gui-tests vyžaduje spustitelný gpt2codex-gui-tests')
    run(str(Path(args.codex).absolute()), args.manual,
        str(args.gui_tests.resolve()) if args.gui_tests else None, args.terminal_backend)
    return 0


if __name__ == '__main__':
    sys.exit(main())
