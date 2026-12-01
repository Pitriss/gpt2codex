"""Local editor and launch checks for the Queue-owned Codex rules file."""
import contextlib
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import tempfile
import time
import uuid

NAME = 'gpt2codex.rules'
LOCATION = Path('.codex/rules') / NAME
HEADER = b'# Managed by gpt2codex project command rules v1\n'
MAX_BYTES = 65536
RULE = re.compile(r'prefix_rule\(pattern=(\[.*\]), decision="(forbidden|prompt)"\)')
EXECUTABLE = re.compile(r'[\w./+@%-]+')
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class RulesError(RuntimeError):
    """A fixed, operator-facing diagnostic. Never includes config or argv."""


def normalize(rows):
    if type(rows) is not list or len(rows) > 64:
        raise RulesError('Neplatný seznam příkazových pravidel.')
    result = {}
    for row in rows:
        if type(row) is not dict or row.keys() != {'prefix', 'decision'}:
            raise RulesError('Každé pravidlo vyžaduje seznam argumentů a rozhodnutí.')
        argv, decision = row['prefix'], row['decision']
        if (type(argv) is not list or not 1 <= len(argv) <= 32
                or any(type(arg) is not str or len(arg) > 512
                       or (arg and not arg.isprintable()) for arg in argv)
                or not EXECUTABLE.fullmatch(argv[0]) or argv[0].startswith('-')
                or decision not in ('forbidden', 'prompt', 'default')):
            raise RulesError('Neplatný prefix argumentů nebo rozhodnutí.')
        key = tuple(argv)
        if key in result:
            raise RulesError('Každý prefix může být v seznamu jen jednou.')
        result[key] = decision
    return [{'prefix': list(argv), 'decision': result[argv]} for argv in sorted(result)
            if result[argv] != 'default']


def render(rows):
    encoded = HEADER + ''.join(
        'prefix_rule(pattern=' + json.dumps(row['prefix'], ensure_ascii=False)
        + ', decision="' + row['decision'] + '")\n' for row in rows).encode('utf-8')
    if len(encoded) > MAX_BYTES:
        raise RulesError('Příkazová pravidla překračují velikostní limit.')
    return encoded


def parse(raw):
    try:
        if len(raw) > MAX_BYTES or not raw.startswith(HEADER):
            raise ValueError
        rows = []
        for line in raw[len(HEADER):].decode('utf-8').split('\n')[:-1]:
            match = RULE.fullmatch(line)
            if not match:
                raise ValueError
            rows.append({'prefix': json.loads(match[1]), 'decision': match[2]})
        rows = normalize(rows)
        if not rows or render(rows) != raw:
            raise ValueError
        return rows
    except (ValueError, RecursionError, RulesError):
        raise RulesError('Cílový soubor má neznámý obsah. Vyřeš kolizi ručně.') from None


@contextlib.contextmanager
def rule_directory(root_fd, *, create=False):
    with contextlib.ExitStack() as opened:
        parent = root_fd
        created = []
        try:
            for name in ('.codex', 'rules'):
                if create:
                    try:
                        os.mkdir(name, mode=0o700, dir_fd=parent)
                        created.append((parent, name))
                    except FileExistsError:
                        pass
                try:
                    parent = os.open(name, DIRECTORY, dir_fd=parent)
                except FileNotFoundError:
                    if create:
                        raise
                    yield None
                    return
                opened.callback(os.close, parent)
            yield parent
        except Exception:
            for directory, name in reversed(created):
                with contextlib.suppress(OSError):
                    os.rmdir(name, dir_fd=directory)
            raise


def snapshot(directory):
    if directory is None:
        return None, None
    try:
        fd = os.open(NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None, None
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise RulesError('Cílový soubor pravidel musí být samostatný běžný soubor.')
        raw = stream.read(MAX_BYTES + 1)
        if os.fstat(fd).st_ctime_ns != before.st_ctime_ns:
            raise RulesError('Soubor pravidel se mezitím změnil. Načti ho znovu.')
    return raw, before


def stamp(raw, info):
    return hashlib.sha256(b'absent' if raw is None else repr(
        (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
         info.st_ctime_ns, info.st_mtime_ns)).encode() + raw).hexdigest()


def require_current(root_fd, directory, revision):
    with rule_directory(root_fd) as current:
        if (current is None or not os.path.samestat(os.fstat(directory), os.fstat(current))
                or stamp(*snapshot(current)) != revision):
            raise RulesError('Soubor pravidel se mezitím změnil. Načti ho znovu.')


def check_untracked(root):
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env['LC_ALL'] = 'C'
    out = subprocess.run(['git', '--literal-pathspecs', '-C', str(root), 'ls-files',
                          '-z', '--', str(LOCATION)], env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, timeout=5)
    if out.returncode:
        if out.returncode == 128 and out.stderr.startswith(b'fatal: not a git repository'):
            return
        raise RulesError('Nepodařilo se ověřit kolizi v indexu Git.')
    if out.stdout:
        raise RulesError('Cílový soubor sleduje Git. Vyřeš kolizi mimo editor.')


def check_native(codex, root, files, command=('g2c-rule-syntax-probe',), *, env=None):
    args = [str(codex), 'execpolicy', 'check']
    for file in files:
        args.extend(('--rules', str(file)))
    try:
        return subprocess.run([*args, '--', *command], cwd=root, env=env, check=True,
                              timeout=6, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        raise RulesError('Codex execpolicy check odmítl syntaxi nebo kontrolu souborů pravidel.') from None


def native_layers(codex, root, scratch, *, env=None):
    """Use Codex's own trust evaluation. Inspect only layer metadata."""
    child_env = dict(os.environ if env is None else env)
    for key in ('GITHUB_TOKEN', 'GH_TOKEN', 'GH_ENTERPRISE_TOKEN', 'OPENAI_API_KEY', 'CODEX_API_KEY'):
        child_env.pop(key, None)
    with tempfile.TemporaryDirectory(dir=scratch, prefix='g2c-rules-probe-') as state:
        args = [str(codex), 'app-server', '--listen', 'stdio://', '--disable', 'plugins',
                '-c', 'sqlite_home=' + json.dumps(os.path.abspath(state)),
                '-c', 'log_dir=' + json.dumps(os.path.abspath(state))]
        with subprocess.Popen(args, cwd=root, env=child_env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            def send(message):
                proc.stdin.write(json.dumps(message).encode() + b'\n')
                proc.stdin.flush()

            try:
                send({'id': 0, 'method': 'initialize',
                      'params': {'clientInfo': {'name': 'gpt2codex-rules', 'version': '1'}}})
                with selectors.DefaultSelector() as ready:
                    ready.register(proc.stdout, selectors.EVENT_READ)
                    deadline = time.monotonic() + 8
                    pending = b''
                    received = 0
                    while time.monotonic() < deadline and ready.select(max(0, deadline - time.monotonic())):
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        received += len(chunk)
                        if not chunk or received > 4 * 1024 * 1024:
                            break
                        lines = (pending + chunk).split(b'\n')
                        pending = lines.pop()
                        for line in lines:
                            response = json.loads(line)
                            if response.get('id') == 0 and 'result' in response:
                                send({'method': 'initialized'})
                                send({'id': 1, 'method': 'config/read',
                                      'params': {'cwd': str(root), 'includeLayers': True}})
                            if response.get('id') == 1:
                                layers = response['result']['layers']
                                if type(layers) is not list:
                                    raise RulesError('Codex config/read neposkytl seznam vrstev.')
                                return [{'name': layer['name'], 'disabledReason': layer.get('disabledReason')}
                                        for layer in layers]
            except (OSError, ValueError, KeyError, AttributeError, RecursionError):
                pass
            finally:
                if proc.poll() is None:
                    proc.kill()
    raise RulesError('Codex config/read neposkytl použitelné údaje o vrstvách.')


def active_policy_files(codex, root, scratch, *, candidate=None, env=None):
    layers = native_layers(codex, root, scratch, env=env)
    dot_codex = root / '.codex'
    target = root / LOCATION
    active = False
    files = []
    for layer in reversed(layers):  # config/read returns highest priority first
        source = layer['name']
        kind = source['type']
        if layer.get('disabledReason') is not None:
            continue
        if kind == 'project':
            folder = Path(source['dotCodexFolder'])
            active |= folder == dot_codex
        elif kind in ('user', 'system'):
            folder = Path(source['file']).parent
        elif kind in ('mdm', 'enterpriseManaged', 'sessionFlags', 'packagedDefaults',
                      'legacyManagedConfigTomlFromFile', 'legacyManagedConfigTomlFromMdm'):
            continue
        else:
            raise RulesError('Codex vrátil neznámý druh aktivní vrstvy.')
        if not folder.is_absolute():
            raise RulesError('Codex vrátil neplatnou cestu konfigurační vrstvy.')
        directory = folder / 'rules'
        try:
            with os.scandir(directory) as entries:
                paths = sorted(Path(entry.path) for entry in entries
                               if Path(entry.name).suffix == '.rules'
                               and entry.is_file(follow_symlinks=False))
        except FileNotFoundError:
            paths = []
        if folder == dot_codex and candidate is not None:
            paths = sorted({*paths, target})
        files.extend(candidate if path == target and candidate is not None else path for path in paths)
    if not active:
        raise RulesError('Projektová vrstva Codexu je vypnutá nebo chybí. Ověř důvěru projektu v Codexu.')
    if candidate is None and target not in files:
        raise RulesError('Nativní vrstva neobsahuje spravovaný soubor pravidel.')
    return files


def verify(codex, root, scratch, *, candidate=None, env=None):
    try:
        files = active_policy_files(codex, root, scratch, candidate=candidate, env=env)
        check_native(codex, root, files, env=env)
    except (OSError, subprocess.SubprocessError, TypeError, ValueError, KeyError, AttributeError):
        raise RulesError('Nepodařilo se bezpečně ověřit aktivní nativní pravidla Codexu.') from None


@contextlib.contextmanager
def locked_root(root, *, write=False):
    fd = os.open(root, DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        yield fd
    finally:
        os.close(fd)


def launch_check(codex, root, scratch, *, env=None):
    root = Path(root)
    try:
        with locked_root(root) as fd, rule_directory(fd) as directory:
            raw, info = snapshot(directory)
            if raw is not None and raw.startswith(HEADER):
                parse(raw)
                if scratch is None:
                    raise RulesError('Chybí vazba místního pracovního adresáře pro ověření pravidel.')
                verify(codex, root, scratch, env=env)
                require_current(fd, directory, stamp(raw, info))
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            return  # Another user's layout is outside the managed rule contract.
        raise RulesError('Cesta ke spravovaným pravidlům je nedostupná nebo koliduje.') from None


def install(root_fd, directory, revision, raw, info):
    # An unrecognized named entry is never used as scratch or adopted.
    temp = '.g2c-rules-' + uuid.uuid4().hex
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            if info is not None:
                if os.fstat(stream.fileno()).st_gid != info.st_gid:
                    os.fchown(stream.fileno(), -1, info.st_gid)
                os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode))
            os.fsync(stream.fileno())
        require_current(root_fd, directory, revision)
        if info is None:
            os.link(temp, NAME, src_dir_fd=directory, dst_dir_fd=directory)
        else:
            os.replace(temp, NAME, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=directory)


def settings(codex, root, scratch, *, rows=None, revision=None, env=None):
    root = Path(root)
    desired = normalize(rows) if rows is not None else None
    try:
        with locked_root(root, write=rows is not None) as fd, rule_directory(fd) as directory:
            root_info = os.fstat(fd)

            def project_revision(file_stamp):
                return hashlib.sha256(repr((root_info.st_dev, root_info.st_ino, root,
                                            file_stamp)).encode()).hexdigest()

            raw, info = snapshot(directory)
            current = parse(raw) if raw is not None else []
            original = stamp(raw, info)
            if desired is not None and revision != project_revision(original):
                raise RulesError('Soubor pravidel se mezitím změnil. Načti ho znovu.')
            if current != desired and desired is not None:
                check_untracked(root)
                if info is not None and info.st_uid != os.getuid():
                    raise RulesError('Cílový soubor má jiného vlastníka.')
                if desired:
                    data = render(desired)
                    with tempfile.TemporaryDirectory(dir=scratch, prefix='g2c-rules-') as work:
                        candidate = Path(work).absolute() / NAME
                        candidate.write_bytes(data)
                        check_native(codex, root, [candidate], env=env)
                        # Codex omits a project layer until .codex exists.
                        with rule_directory(fd, create=True) as destination:
                            verify(codex, root, scratch, candidate=candidate, env=env)
                            check_untracked(root)
                            install(fd, destination, original, data, info)
                            raw, info = snapshot(destination)
                else:
                    require_current(fd, directory, original)
                    os.unlink(NAME, dir_fd=directory)
                    raw, info = None, None
                current = desired
            status = ''
            if current and (desired is None or original == stamp(raw, info)):
                try:
                    verify(codex, root, scratch, env=env)
                except RulesError as exc:
                    status = str(exc)
            return {'rules': current, 'revision': project_revision(stamp(raw, info)), 'status': status}
    except (OSError, subprocess.SubprocessError):
        raise RulesError('Cesta k pravidlům koliduje nebo místní operace selhala.') from None
