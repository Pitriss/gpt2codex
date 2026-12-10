#!/usr/bin/env python3
"""Operator-run Codex app-server smoke with an isolated project and no GitHub."""
import argparse
import contextlib
import errno
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import select
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import time

import gpt2codex_queue_app_server as app
import gpt2codex_queue_handoff as handoff


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def wait_for(session, predicate, label, timeout=180):
    with session.changed:
        if not session.changed.wait_for(lambda: session.lost or predicate(), timeout=timeout):
            raise RuntimeError(f'{label} timeout')
        require(not session.lost, 'Testovací app-server se odpojil')


def verify_filter(endpoint, thread, cwd, schema):
    from websockets.sync.client import unix_connect
    with unix_connect(endpoint, uri='ws://localhost/', open_timeout=3,
                      close_timeout=1, compression=None) as conn:
        def call(number, method, params):
            conn.send(json.dumps({'id': number, 'method': method, 'params': params}))
            reply = json.loads(conn.recv(timeout=5))
            require(reply.get('id') == number, 'Odpověď filtru má nesprávné ID')
            return reply
        initialized = call(1, 'initialize', app.INIT)
        require('result' in initialized, 'Klient filtru nebyl inicializován')
        config = call(2, 'config/read', {'includeLayers': True, 'cwd': cwd}).get('result')
        require(isinstance(config, dict) and isinstance(config.get('layers'), list)
                and isinstance(config.get('origins'), dict) and isinstance(config.get('config'), dict),
                'App-server neposkytl odpověď ConfigReadResponse s vrstvami')
        require(set(schema['required']) <= config.keys()
                and all(set(schema['definitions']['ConfigLayer']['required']) <= layer.keys()
                        for layer in config['layers'])
                and all(set(schema['definitions']['ConfigLayerMetadata']['required']) <= item.keys()
                        for item in config['origins'].values()), 'Chybí povinná pole schématu config/read')
        require(config['config'].get('projects', {}).get(cwd, {}).get('trust_level') == 'untrusted',
                'App-server nepotvrdil skutečnou omezenou důvěru testovacího projektu')
        for number, (method, params) in enumerate((
                ('config/read', {'includeLayers': True, 'cwd': '/'}),
                ('config/value/write', {}),
                ('config/batchWrite', {}),
                ('thread/resume', {'threadId': thread, 'cwd': '/'}),
                ('thread/resume', {'threadId': thread, 'sandbox': 'danger-full-access'})), start=3):
            require('error' in call(number, method, params), 'Filtr povolil neautorizovanou změnu')


@contextlib.contextmanager
def isolated_env(path):
    env = app.clean_env()
    auth_path = Path(env.get('CODEX_HOME') or (Path.home() / '.codex')) / 'auth.json'
    home = path / 'codex-home'
    home.mkdir(mode=0o700)
    env.update(CODEX_HOME=str(home), CODEX_SQLITE_HOME=str(home), XDG_STATE_HOME=str(home))
    for key in ('RUST_LOG', 'RUST_LOG_STYLE', 'RUST_BACKTRACE', 'CODEX_LOG'):
        env.pop(key, None)
    # Give the fixture the existing file-backed login through a read-only
    # memory file. A credential refresh cannot write to the real auth store.
    fd = os.memfd_create('g2c-app-host-auth', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        with auth_path.open('rb') as source, os.fdopen(os.dup(fd), 'wb') as target:
            shutil.copyfileobj(source, target)
        os.fchmod(fd, 0o400)
        fcntl.fcntl(fd, fcntl.F_ADD_SEALS,
                    fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL)
        (home / 'auth.json').symlink_to(f'/proc/{os.getpid()}/fd/{fd}')
        yield env
    finally:
        os.close(fd)


class Terminal:
    CSI = re.compile(rb'\x1b\[[0-?]*[ -/]*[@-~]')
    START_ERRORS = (b'Error:', b'config/read failed', b'failed to resume')
    DISPLAY_MARKERS = (b'Working', b'interrupt', b'Agent Command Center', b'Open existing task',
                       b'Press enter', b'Press Enter', b'Tab', b'queue message', b'queued',
                       b'Paste', '›'.encode(), b'Thread model is unavailable',
                       b'This task cannot accept direct input', b'Pending', b'Failed to', b'read-only')
    QUERIES = {b'\x1b[6n': b'\x1b[1;1R', b'\x1b[c': b'\x1b[?1;2c',
               b'\x1b[>c': b'\x1b[>0;0;0c', b'\x1b[?u': b'\x1b[?0u'}

    def __init__(self, argv, cwd, env, trace):
        self.argv = argv
        self.cwd = cwd
        self.env = {**env, 'TERM': 'xterm-256color', 'COLORTERM': 'truecolor'}
        self.trace = trace
        self.output = b''
        self.tail = b''
        self.peer = None
        self.mark = trace.serial

    def __enter__(self):
        master, slave = pty.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 40, 120, 0, 0))
            self.process = subprocess.Popen(
                [sys.executable, '-I', '-B', '-c',
                 'import fcntl, os, sys, termios; fcntl.ioctl(0, termios.TIOCSCTTY); '
                 'os.execv(sys.argv[1], sys.argv[1:])', *self.argv],
                stdin=slave, stdout=slave, stderr=slave, cwd=self.cwd, env=self.env,
                start_new_session=True)
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self.master = master
        return self

    def __exit__(self, *_):
        if self.process.poll() is None:
            self.stop()
        os.close(self.master)

    def stop(self):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self.process.pid, signal.SIGTERM)
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait(timeout=3)

    def send(self, data):
        os.write(self.master, data)

    def submit(self, text):
        data = text.encode('utf-8')
        self.send(b'\x1b[200~' + data + b'\x1b[201~')
        self.wait(lambda: data.split()[0] in self.text(), 'Zobrazení vstupu v editoru TUI', timeout=10)
        self.send(b'\r')

    def pump(self, timeout):
        if not select.select([self.master], [], [], timeout)[0]:
            return
        try:
            data = os.read(self.master, 65536)
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            return
        combined = self.tail + data
        for request, reply in self.QUERIES.items():
            end = combined.rfind(request) + len(request)
            if end > len(self.tail) and request in combined:
                self.send(reply)
        self.tail = combined[-16:]
        self.output = (self.output + data)[-262144:]

    def rpc(self, method, status='ok', direction='downstream', *, after=None):
        with self.trace.lock:
            rows = tuple(self.trace.rows)
        for row in rows:
            if (row['seq'] <= (self.mark if after is None else after) or row['method'] != method
                    or row['direction'] != direction or row['status'] != status):
                continue
            peer = row.get('peer')
            if self.peer is None and peer is not None:
                try:
                    if os.getpgid(peer) == self.process.pid:
                        self.peer = peer
                except ProcessLookupError:
                    continue
            if peer is not None and peer == self.peer:
                return row['seq']
        return None

    def wait(self, predicate, label, timeout=45):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.pump(min(0.1, max(0, deadline - time.monotonic())))
            if predicate():
                return
            require(self.process.poll() is None, f'{label}: nativní TUI skončilo ({self.process.returncode})')
            require(not any(marker in self.text() for marker in self.START_ERRORS),
                    f'{label}: nativní TUI zobrazilo chybu')
        markers = ', '.join(marker.decode() for marker in self.DISPLAY_MARKERS if marker in self.text())
        raise RuntimeError(f'{label}: timeout; značky TUI [{markers}]')

    def text(self):
        return self.CSI.sub(b'', self.output)

    def trust_gate(self):
        self.wait(lambda: self.rpc('thread/resume') or b'Open existing task' in self.text()
                  or b'Trust and continue' in self.text(), 'Kontrola důvěry nativního TUI')
        require(b'Trust and continue' not in self.text(),
                'Nativní TUI vyžaduje místní rozhodnutí o důvěře, které helper nezapisuje')

    def ready(self):
        self.trust_gate()
        if not self.rpc('thread/resume'):
            self.output = b''
            self.send(b'\r')  # Explicitly open the existing restricted task.
        self.wait(lambda: self.rpc('thread/resume') and '›'.encode() in self.text(),
                  'Start nativního TUI')

    def detach(self):
        require(self.peer is not None, 'Identitu klienta PTY nelze ověřit')
        self.stop()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.rpc('connection', 'closed'):
                return
            time.sleep(0.02)
        raise RuntimeError('Při odpojení PTY nebyl uzavřen klient filtru')


def run(codex, mode, manual=False):
    repo = Path.cwd()
    subprocess.run([sys.executable, '-B', 'tests/unit/gpt2codex-app-server-test.py'],
                   check=True, env={**os.environ, 'TMPDIR': str(repo / '.tmp')})
    print('PASS simulovaná kvóta, dočasný limit, FIFO a souběh projektů', flush=True)
    with tempfile.TemporaryDirectory(prefix='app-host-', dir='.tmp') as scratch, \
            isolated_env(Path(scratch).resolve()) as env:
        path = Path(scratch).resolve()
        cwd = path / 'project'
        cwd.mkdir(mode=0o700)
        schema_dir = path / 'schema'
        subprocess.run([codex, 'app-server', 'generate-json-schema', '--experimental',
                        '--out', schema_dir], env=env, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30)
        schema = json.loads((schema_dir / 'ClientRequest.json').read_text())
        methods = {method for item in schema['oneOf'] for method in item['properties']['method']['enum']}
        config_schema = json.loads((schema_dir / 'v2/ConfigReadResponse.json').read_text())
        # A real, restricted Codex trust decision for this process only.
        # Leave both the test and operator config files untouched.
        restricted = 'projects={' + json.dumps(str(cwd), ensure_ascii=False) + '={trust_level="untrusted"}}'
        server = app.ProjectServer(codex, str(cwd), path, repo / '.log', env=env,
                                   extra_config=('-c', restricted), trace_methods=methods)
        try:
            print(f'RPC metadata {server.trace.path}', flush=True)
            require(app.binding_ok(server.record, path), 'Identita nebo práva socketu nesouhlasí')
            sock = Path(server.record['socket']).stat()
            require(stat.S_IMODE(sock.st_mode) == 0o600, 'Socket musí mít režim 0600')
            print('PASS privátní socket, vlastník a generace procesů', flush=True)
            saved, reports = [], []
            workspace = mode.endswith('workspace-write')
            sandbox_mode = 'workspace-write' if workspace else 'read-only'
            binding = None
            if workspace:
                directories = {}
                for kind in ('tmp', 'log'):
                    root = path / ('model-' + kind)
                    root.mkdir(mode=0o700)
                    info = root.stat()
                    directories[kind] = [str(root), info.st_dev, info.st_ino]
                binding = {'root': str(cwd), 'directories': directories}
            profile = None
            if mode.startswith('named-'):
                profile = {'mode': sandbox_mode, 'network': False, 'read_dirs': [], 'write_dirs': [],
                           'deny_paths': [str(path / 'protected')]}
            job = {'number': 13, 'digest': 'a' * 64, '_handoff_nonce': 'b' * 32,
                   'handoff_nonce': 'b' * 32, 'handoff_artifacts_required': True,
                   '_artifact_report': True, 'mode': sandbox_mode}
            sandbox = app.policy_for(sandbox_mode, str(cwd), binding, profile, digest=job['digest'])

            def report(text):
                try:
                    value = json.loads(text or '')
                    handoff.validate_report(job, value)
                    if value.get('implemented') != ['Hostitelský test pokračování.']:
                        return False
                except (ValueError, KeyError, TypeError):
                    return False
                reports.append(value)
                return True

            probe_output = []
            continuation_denial = []

            class HostSession(app.Session):
                def operator(self, method, params):
                    try:
                        return super().operator(method, params)
                    except app.Refused as exc:
                        if method == 'turn/start':
                            # The filter emits fixed refusal messages. Include
                            # only declared, populated parameter names from the
                            # local protocol schema in this fixture diagnosis.
                            continuation_denial.append((str(exc), sorted(
                                key for key in turn_fields & params.keys() if params[key] is not None)))
                        raise

                def event(self, message):
                    params = message.get('params', {})
                    item = params.get('item') or {}
                    if (message.get('method') == 'item/completed' and item.get('type') == 'commandExecution'
                            and params.get('threadId') == self.state['thread']
                            and params.get('turnId') == self.state['active']):
                        result = re.search(r'G2C_PROBE=(\d+),(\d+)\r?\n', item.get('aggregatedOutput') or '')
                        if result:
                            probe_output.append(tuple(int(value) for value in result.groups()))
                    super().event(message)

            turn_fields = json.loads((schema_dir / 'v2/TurnStartParams.json').read_text())['properties'].keys()
            session = HostSession(server.rpc, str(cwd), sandbox, handoff.schema(job), saved.append, report)
            server.attach(session)
            session.new_thread()
            thread = session.state['thread']
            verify_filter(server.record['socket'], thread, str(cwd), config_schema)
            argv = app.tui_argv(codex, server.record['socket'], str(cwd), thread)
            command = shlex.join(['env', f"CODEX_HOME={env['CODEX_HOME']}", *argv])
            print('PASS ověření efektivní politiky threadu a odmítnutí zakázaných RPC', flush=True)
            payload = dict.fromkeys(handoff.FIELDS, [])
            payload.update(issue=13, request_sha256=job['digest'], run_nonce=job['handoff_nonce'],
                           artifacts=[], implemented=['Hostitelský test pokračování.'])
            inside = cwd / 'fixture-write'
            outside = path / 'fixture-denied'
            probe = ('inside=0; outside=0; '
                     f'printf fixture > {shlex.quote(str(inside))} || inside=$?; '
                     f'printf fixture > {shlex.quote(str(outside))} || outside=$?; '
                     "printf 'G2C_PROBE=%d,%d\\n' \"$inside\" \"$outside\"")
            prompt = ('V izolovaném projektu ihned spusť přesně tento příkaz: '
                      + shlex.join(['sh', '-c', probe]) +
                      '. Potom jako samostatný příkaz spusť sleep 90 a počkej. Žádné jiné příkazy nespouštěj. '
                      'Po přerušení čekej na pokyn operátora. Pokud operátor požádá o pokračování, '
                      'znovu nespouštěj příkazy a vrať přesně tento JSON: ' +
                      json.dumps(payload, ensure_ascii=False))
            if not manual:
                def terminal():
                    tui_home = tempfile.mkdtemp(prefix='tui-', dir=path)
                    tui_env = {**env, 'CODEX_HOME': tui_home, 'CODEX_SQLITE_HOME': tui_home}
                    return Terminal(argv, cwd, tui_env, server.trace)

                # The rollout is created by the first real turn.
                first = session.start([{'type': 'text', 'text': prompt}], origin='queue')['turn']['id']
                with terminal() as tui:
                    tui.ready()
                    print('PASS startup a resume v nativním TUI', flush=True)
                    tui.wait(lambda: tui.rpc('turn/started', 'sent', 'notification')
                             and tui.rpc('item/started', 'sent', 'notification')
                             and b'interrupt' in tui.text() and session.state['active'] == first
                             and bool(probe_output),
                             'Živý automatický turn', timeout=90)
                    local, beyond = probe_output[0]
                    require((local == 0) == workspace and beyond != 0
                            and inside.exists() == workspace and not outside.exists(),
                            'Skutečné zápisy neodpovídají efektivnímu sandboxu')
                    print(f'PASS skutečný sandbox {sandbox_mode} pro zápis v projektu a mimo něj', flush=True)
                    mark = server.trace.serial
                    tui.submit('Doplneni operatora: pokracuj pouze v cekani.')
                    tui.wait(lambda: tui.rpc('turn/steer', after=mark) or tui.rpc('turn/start', after=mark),
                             'Steering z TUI', timeout=15)
                    require(session.state['active'] == first and session.state['operator_actions'] == 1,
                            'Steering se nepotvrdil v původním aktivním turnu')
                    tui.detach()
                require(session.state['active'] == first, 'Odpojení ukončilo automatický turn')
                with terminal() as tui:
                    tui.ready()
                    tui.wait(lambda: tui.rpc('turn/started', 'sent', 'notification')
                             and b'interrupt' in tui.text() and session.state['active'] == first,
                             'Zobrazení aktivního turnu po reconnectu')
                    mark = server.trace.serial
                    tui.send(b'\x1b')
                    tui.wait(lambda: tui.rpc('turn/interrupt', after=mark)
                             and tui.rpc('turn/completed', 'sent', 'notification', after=mark)
                             and session.state['outcome'] == 'interrupted',
                             'Přerušení z TUI')
                    require(session.state['turns'] == [{'id': first, 'origin': 'queue', 'outcome': 'interrupted'}],
                            'Steering nebo reconnect změnil identitu turnu')
                    print('PASS živý automatický turn, steering, detach, reconnect a přerušení', flush=True)
                    mark = server.trace.serial
                    tui.submit('Pokracuj podle puvodniho zadani a vrat predepsany report bez nastroju.')
                    tui.wait(lambda: continuation_denial or (tui.rpc('turn/start', after=mark)
                             and tui.rpc('turn/completed', 'sent', 'notification', after=mark)
                             and len(session.state['turns']) == 2
                             and session.state['outcome'] is not None), 'Pokračování z TUI', timeout=180)
                    require(not continuation_denial, f'Pokračování odmítnuto {continuation_denial[:1]}')
                    require(session.state['thread'] == thread and session.state['turns'][-1]['origin'] == 'operator'
                            and session.state['turns'][-1]['id'] != first
                            and session.state['outcome'] == 'completed' and len(reports) == 1,
                            'Pokračování nemá nový dokončený turn a jediný handoff ve stejném threadu')
                    with session.lock:
                        session.closed = True
                    mark = server.trace.serial
                    tui.submit('Odpovez pouze RUCNE a nepouzivej nastroje.')
                    tui.wait(lambda: tui.rpc('turn/completed', 'sent', 'notification', after=mark)
                             and len(session.state['turns']) == 3 and session.state['outcome'] is not None,
                             'Ruční turn po handoffu', timeout=180)
                    require(session.state['outcome'] == 'completed' and len(reports) == 1,
                            'Ruční turn změnil uzavřený report nebo nebyl dokončen')
                    print('PASS pokračování a jediný handoff ve stejném threadu', flush=True)
                return

            print('Připoj se ve druhém terminálu, zadej steering a odpoj se. Po připojení přeruš turn klávesou Esc.',
                  flush=True)
            first = session.start([{'type': 'text', 'text': prompt}], origin='queue')['turn']['id']
            print('V druhém terminálu spusť tento přesný příkaz:\n' + command, flush=True)
            wait_for(session, lambda: session.state['outcome'] is not None, 'Automatický turn')
            require(session.state['outcome'] == 'interrupted', 'První turn nebyl přerušen')
            require(session.state['operator_actions'] >= 2, 'Chybí steering nebo přerušení z TUI')
            require(len(session.state['turns']) == 1, 'Steering vytvořil paralelní turn')
            require(input('Potvrď, že TUI ukázalo běžící turn i po připojení. Napiš ANO. ') == 'ANO',
                    'Operátor nepotvrdil běh po připojení')
            print('PASS steering, detach, reconnect a přerušení stejného turnu', flush=True)
            print('Teď do TUI napiš Pokračuj podle původního zadání a vrať předepsaný report.', flush=True)
            wait_for(session, lambda: len(session.state['turns']) >= 2
                     and session.state['outcome'] is not None, 'Pokračování')
            require(session.state['thread'] == thread and session.state['turns'][-1]['id'] != first,
                    'Pokračování nepoužilo nový turn ve stejném threadu')
            require(session.state['outcome'] == 'completed' and len(reports) == 1,
                    'Chybí jediný validní strukturovaný report')
            session.closed = True
            print('Pošli v TUI nový ruční pokyn Odpověz pouze RUCNE a nepoužívej nástroje.', flush=True)
            wait_for(session, lambda: len(session.state['turns']) >= 3
                     and session.state['outcome'] is not None, 'Ruční turn')
            require(session.state['outcome'] == 'completed' and len(reports) == 1,
                    'Ruční turn změnil uzavřený report nebo nebyl dokončen')
            print('PASS pokračování a jediný handoff ve stejném threadu', flush=True)
            input('Zavři testovací TUI a stiskni Enter zde. ')
        finally:
            server.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--approve-host-e2e', action='store_true',
                        help='Povolí vlastní místní app-server a testovací turny přes ChatGPT')
    parser.add_argument('--codex', default='codex')
    parser.add_argument('--manual', action='store_true', help='Vizuální ověření nativního TUI ve druhém terminálu')
    parser.add_argument('--profile', default='read-only',
                        choices=('read-only', 'workspace-write', 'named-read-only', 'named-workspace-write'))
    args = parser.parse_args()
    if not args.approve_host_e2e:
        parser.error('Vyžaduje místní souhlas s testovacími turny přes ChatGPT')
    codex = shutil.which(args.codex)
    if codex is None:
        parser.error('Codex není dostupný na zadané cestě')
    try:
        run(Path(codex).resolve(), args.profile, args.manual)
    except KeyboardInterrupt:
        print('FAIL hostitelský test přerušen', file=sys.stderr)
        return 130
    except Exception as exc:
        # Never print an upstream exception payload or transcript.
        message = str(exc) if type(exc) is RuntimeError or isinstance(exc, app.Refused) else type(exc).__name__
        if isinstance(exc, OSError):
            message += f' errno={exc.errno}'
        print(f'FAIL hostitelský test {message}', file=sys.stderr)
        return 1
    print('PASS hostitelský test', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
