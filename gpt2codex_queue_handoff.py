"""Bounded, fail-closed projection of an untrusted per-turn final JSON report.

No logs, issue text, diffs or cumulative handoff files are inputs. This is a
same-UID, trusted-author queue, not a DLP system or proof of model honesty.
"""
import html
import json
import os
import re
import stat
import unicodedata

MAX_HANDOFF = 6 * 1024
MAX_REPORT = 8 * 1024
FIELDS = ('implemented', 'files', 'tests', 'limitations', 'next_step')
# Common prose dashes (including the em dash in the real read-only #14 final).
# Czech prose quotes occurred around SCREEN_WORKER_OK in the real #18 final.
# Keep the allowlist narrow; quotes do not bypass the content/path checks below.
PROSE_PUNCTUATION = ' .,;:!?()/+%_*-–—„“'
SENSITIVE = re.compile(
    r'github_pat_|gh[pousr]_|sk-|xox[baprs]-|AKIA|ASIA|eyJ|'
    r'(?i:secret|password|passwd|credential|authorization|bearer|token|'
    r'private[ _-]?key|BEGIN.*KEY|api[ _-]?key|client[ _-]?secret|'
    r'access[ _-]?key|connection[ _-]?string|db[ _-]?(?:host|user|pass)|'
    r'database[ _-]?(?:url|host|user)|smtp[ _-]?(?:host|user|pass)|'
    r'\.env|\.ssh|\.aws|\.codex|\.config|auth|kubeconfig|netrc|'
    r'internal[ _-]?config|priv[aá]tn[ií].*konfigur|heslo|tajemstv|'
    r'id_rsa|id_ed25519|\.git/|\.npmrc|\.pypirc|\.pem\b|\.key\b|\.kube)'
)
PATCH_DIGEST = re.compile(r'[a-f0-9]{64}')
LONG_WORD = re.compile(r'[A-Za-z0-9_+-]{32,}')
PATH_COMPONENT = re.compile(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*')
PRIVATE_PATH = re.compile(r'(?:private|netrc|passwd|shadow|secrets?|credentials?)(?:[._-]|$)', re.I)
DESCRIPTIVE_WORDS = re.compile(r'[a-z]{2,16}(?:[-_][a-z]{2,16}){2,11}')
CAPITALIZED_WORDS = re.compile(r'[a-z]{2,16}(?:[A-Z][a-z]{2,15}){2,11}|(?:[A-Z][a-z]{2,15}){3,12}')
OPAQUE_NAME = re.compile(r'(?i)^[a-f_-]+$|([a-z])\1{3}')
SOURCE_SUFFIXES = {'.java', '.kt', '.scala', '.py', '.sh', '.rs', '.c', '.cpp', '.h',
                   '.hpp', '.go', '.js', '.ts', '.cs', '.md', '.xml', '.json', '.toml',
                   '.yaml', '.yml', '.properties', '.gradle', '.sql', '.txt'}
# Allow structured filenames, including in prose. Protocol markers are not
# filenames: their versions, fields and multiline syntax remain rejected.
G2C_FILE = re.compile(
    r'(?<![\w.-])g2c(?:-[a-z]{1,16}){1,6}\.[a-z]{1,8}(?![\w-]|\.[\w.])')
AMBIGUOUS = re.compile(r'(?i)G2C[ –—-]|https?:|(?<![A-Za-z0-9_.-])/|[A-Za-z]:/|\.\.')


class ReportRejected(ValueError):
    """Only fixed diagnostic codes and known field locations."""


def schema(item):
    text = {'type': 'string'}
    properties = {k: {'type': 'array', 'items': text} for k in FIELDS}
    properties['tests'] = {'type': 'array', 'items': {
        'type': 'object', 'additionalProperties': False,
        'properties': {'name': text, 'status': {'type': 'string', 'enum': ['PASS', 'FAIL', 'NOT RUN']}},
        'required': ['name', 'status']}}
    properties.update({
        'issue': {'type': 'integer', 'enum': [item['number']]},
        'request_sha256': {'type': 'string', 'enum': [item['digest']]},
        'run_nonce': {'type': 'string', 'enum': [item['_handoff_nonce']]},
    })
    if item.get('_artifact_report'):
        properties['artifacts'] = {'type': 'array', 'items': text}
    return {'type': 'object', 'additionalProperties': False,
            'properties': properties, 'required': list(properties)}


def instruction(item):
    artifact_instruction = (
        'Use artifacts for up to four explicitly authorized project-relative text files to publish. '
        'Use an empty list if no files were requested for publication. Paths may point to existing '
        'files in read-only tasks. Never select secrets, private configuration, or unrequested files.\n'
        if item.get('_artifact_report') else '')
    return (
        '\nWORKER REPORT CONTRACT (not part of the issue task):\n'
        'Your final answer MUST be one JSON object matching the supplied output schema. '
        'It is automatically projected into a short comment on THIS private queue Issue. '
        'Report only work actually performed in this turn; never copy task instructions, '
        'previous history, logs, code, diffs, configuration values or secrets. '
        'Use short Czech plain-text sentences (at most 220 characters each, 8 entries per list). '
        'The saved JSON is limited to 8 KiB and the rendered comment to 6 KiB in UTF-8. '
        'In prose and test names avoid runs of 32 or more ASCII letters, digits, underscores, '
        'hyphens or plus signs. Describe the action in ordinary words. '
        'implemented describes actual work or read-only findings; files contains only relative '
        'paths changed BY THIS JOB (empty for read-only). Put long descriptive filenames '
        'in files as exact project-relative paths, one per entry, without Markdown. '
        'A long name must refer to an existing regular source or documentation file '
        'inside the project, with descriptive separated or CamelCase words. '
        'Unsafe text entries may be omitted by the worker. tests contains short test names '
        'and their actual PASS/FAIL/NOT RUN status, never guessed results. '
        'limitations and next_step describe unverified work and next action. '
        'Use empty arrays when unknown. Do not use Markdown, URLs, absolute paths, '
        'credentials, private configuration, code or protocol markers. '
        'Use plain text without backticks, brackets, or multiline entries. '
        'Describe patch verification without copying hashes or other identifiers into prose. '
        'Keep the whole report short enough for a 6 KiB rendered comment. '
        'Do not write a report file yourself: the CLI saves this final answer outside '
        'the model tool sandbox, including for read-only jobs. '
        'Preserve any separately required local historical handoff only if writes are authorized.\n'
        + artifact_instruction
        + f"issue={item['number']} request_sha256={item['digest']} run_nonce={item['_handoff_nonce']}\n"
    )


def check_path(value, root, legacy_helper):
    parts = value.split('/')
    if any(not PATH_COMPONENT.fullmatch(part) for part in parts
           if part not in {'.github', '.gitignore', '.gitattributes'}):
        raise ReportRejected('relative_path')
    if any(PRIVATE_PATH.match(part) for part in parts):
        raise ReportRejected('sensitive_or_ambiguous')
    long_name = LONG_WORD.search(value) and not legacy_helper
    if long_name:
        stem, suffix = os.path.splitext(parts[-1])
        names = [*parts[:-1], stem]
        if suffix not in SOURCE_SUFFIXES or any(
                LONG_WORD.search(name) and (
                    OPAQUE_NAME.search(name) or not (
                        DESCRIPTIVE_WORDS.fullmatch(name) or CAPITALIZED_WORDS.fullmatch(name)))
                for name in names):
            raise ReportRejected('long_word')
    if root is None:
        if long_name:
            raise ReportRejected('path_unverified')
        return
    flags = os.O_PATH | os.O_NOFOLLOW
    try:
        fd = os.open(root, flags | os.O_DIRECTORY)
    except OSError:
        raise ReportRejected('path_unverified') from None
    try:
        for index, part in enumerate(parts):
            leaf = index == len(parts) - 1
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            mode = os.fstat(fd).st_mode
            if not (stat.S_ISREG(mode) if leaf else stat.S_ISDIR(mode)):
                raise ReportRejected('path_unverified')
    except FileNotFoundError:
        # A short path may name a deleted source file. Long names need evidence.
        if long_name:
            raise ReportRejected('path_unverified') from None
    except OSError:
        raise ReportRejected('path_unverified') from None
    finally:
        os.close(fd)


def safe_text(value, path=False, patch_digests=(), *, root=None, legacy=False):
    if not isinstance(value, str) or not 1 <= len(value) <= 220:
        raise ReportRejected('text_size')
    normalized = unicodedata.normalize('NFKC', value)
    if path and not legacy and (normalized != value or value != value.strip()):
        raise ReportRejected('relative_path')
    value = normalized
    if len(value) > 220:
        raise ReportRejected('normalized_size')
    # Reject controls, hidden/bidi text and non-prose syntax rather than trying
    # to salvage arbitrary code/configuration by replacing known token strings.
    if any(not (unicodedata.category(c)[0] in 'LN' or c in PROSE_PUNCTUATION) for c in value):
        raise ReportRejected('text_syntax')
    value = ' '.join(value.split())
    if path and (not re.fullmatch(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*', value)
                 or any(p in ('.', '..') for p in value.split('/'))):
        raise ReportRejected('relative_path')
    # Root helper filenames are deliberately descriptive. #24's real final
    # report was rejected solely for gpt2codex-supervisor-admission-test.py.
    # Exempt only this project's lower-case, short-word Python/shell helper
    # naming convention in the files field, never arbitrary prose or blobs.
    helper_path = (path and len(value) <= 80 and re.fullmatch(
        r'gpt2codex(?:-[a-z]{1,16}){2,6}\.(?:py|sh)', value))
    # Mask just the filename prefix for the protocol check. Run independent
    # secret and path checks on the original characters.
    protocol_text = G2C_FILE.sub(lambda match: 'file' + match[0][3:], value)
    if not any(c.isalnum() for c in value) or SENSITIVE.search(value) or AMBIGUOUS.search(protocol_text):
        raise ReportRejected('sensitive_or_ambiguous')
    if not path and patch_digests:
        value = LONG_WORD.sub(
            lambda match: 'otisk z manifestu' if match[0] in patch_digests else match[0],
            value)
    if path and not legacy:
        check_path(value, root, helper_path)
    elif LONG_WORD.search(value) and not helper_path:
        raise ReportRejected('long_word')
    # Escaping is defense in depth after rejecting multiline/protocol syntax.
    return re.sub(r'([\\`*_{}\[\]()#+.!|>-])', r'\\\1', html.escape(value))


def read_report(path):
    parent, name = os.path.split(path)
    try:
        directory = os.open(parent or '.', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise ReportRejected('report_directory') from None
    try:
        st = os.fstat(directory)
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ReportRejected('report_directory')
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, 'rb') as f:
        st = os.fstat(f.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_mode & 0o077 or st.st_nlink != 1):
            raise ReportRejected('report_file')
        if st.st_size > MAX_REPORT:
            raise ReportRejected('report_size')
        raw = f.read(MAX_REPORT + 1)
        after = os.fstat(f.fileno())
        if (st.st_size, st.st_mtime_ns, st.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ReportRejected('report_changed')
    if len(raw) > MAX_REPORT:
        raise ReportRejected('report_size')

    def unique(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise ReportRejected('duplicate_field')
            result[k] = v
        return result
    return json.loads(raw.decode('utf-8'), object_pairs_hook=unique)


def marker(job):
    return f"<!-- g2c-handoff:issue={job['number']}:id={job['id']}:sha256={job['digest']} -->"


def worker_result(job):
    exit_code = job['exit_code'] if job['status'] != 'unknown' else 'nedostupný'
    header = (f"G2C-HANDOFF/1\nIssue: #{job['number']}\nStatus: {job['status'].upper()}\n"
              f"Exit code: {exit_code}\nRequest SHA256: {job['digest']}\n")
    # This describes the worker result, never a claim about tests or findings.
    outcome = f"Výsledek: {job['status'].upper()}, exit code: {exit_code}\n"
    return header, outcome


def fallback_body(job):
    header, outcome = worker_result(job)
    return (header + 'Podrobný handoff: nedostupný\n'
            + 'Provedeno: Nelze ověřit.\n' + outcome
            + 'Změněné soubory: Nelze ověřit.\nTesty: Neuvedeno.\n'
            + 'Omezení: Věcný report není dostupný nebo bezpečně ověřitelný.\n'
            + 'Další krok: Lokálně ověřit výstup úlohy.\n' + marker(job))


def validate_report(job, obj):
    required = set(FIELDS) | {'issue', 'request_sha256', 'run_nonce'}
    if job.get('handoff_artifacts_required'):
        required.add('artifacts')
    if not isinstance(obj, dict) or not required <= obj.keys() <= required | {'artifacts'}:
        raise ReportRejected('schema')
    if (type(obj['issue']) is not int or obj['issue'] != job['number']
            or obj['request_sha256'] != job['digest'] or obj['run_nonce'] != job['handoff_nonce']):
        raise ReportRejected('identity')
    if job['mode'] not in ('read-only', 'workspace-write'):
        raise ReportRejected('mode')
    if 'artifacts' in obj:
        paths = obj['artifacts']
        if not isinstance(paths, list) or len(paths) > 4 or any(
                not isinstance(path, str) or not 1 <= len(path) <= 220 for path in paths):
            raise ReportRejected('artifact_schema')
    for key in FIELDS:
        if not isinstance(obj[key], list) or len(obj[key]) > 8:
            raise ReportRejected(f'list_size:{key}')
        for index, value in enumerate(obj[key]):
            if key == 'tests':
                if (not isinstance(value, dict) or set(value) != {'name', 'status'}
                        or value['status'] not in ('PASS', 'FAIL', 'NOT RUN')):
                    raise ReportRejected(f'test_schema:{key}:{index}')
                value = value['name']
            if not isinstance(value, str) or not 1 <= len(value) <= 220:
                raise ReportRejected(f'text_size:{key}:{index}')
    if job['mode'] == 'read-only' and obj['files']:
        raise ReportRejected('readonly_changes:files')


def project_report(job, obj, *, legacy=False):
    if legacy and not obj['implemented']:
        raise ReportRejected('empty_report:implemented')
    header, outcome = worker_result(job)
    # Digest exceptions are pinned by the worker, never provided by the report.
    patch_digests = {patch['sha256'] for patch in job.get('patches', ())
                     if PATCH_DIGEST.fullmatch(patch['sha256'])}
    parts = [header, 'Zdroj detailu: strukturovaný report Codexu; nezávisle neověřen.\n', outcome]
    errors = []
    has_result = False
    for key, label in zip(FIELDS, ('Provedeno', 'Změněné soubory', 'Testy',
                                  'Omezení', 'Další krok')):
        parts.append(label + ':\n')
        errors_before = len(errors)
        for index, value in enumerate(obj[key]):
            try:
                if key == 'tests':
                    text = safe_text(value['name']) + ': ' + value['status']
                else:
                    text = safe_text(value, path=key == 'files', patch_digests=patch_digests,
                                     root=job.get('artifact_root'), legacy=legacy)
            except ReportRejected as exc:
                diagnostic = f'{exc}:{key}:{index}'
                if legacy:
                    raise ReportRejected(diagnostic) from None
                errors.append(diagnostic)
            else:
                parts.append('- ' + text + '\n')
                has_result |= key in ('implemented', 'files', 'tests')
        if not obj[key]:
            parts.append('- Žádné dle reportu.\n' if key == 'files' else '- Neuvedeno.\n')
        elif len(errors) != errors_before:
            parts.append('- Položky vynechány po bezpečnostní kontrole.\n')
    if not has_result:
        raise ReportRejected(','.join(errors) if errors else 'empty_report')
    body = ''.join(parts) + marker(job)
    if len(body.encode('utf-8')) > MAX_HANDOFF:
        raise ReportRejected('comment_size')
    return body, 'structured_report_partial:' + ','.join(errors) if errors else 'structured_report'


def has_detail(diagnostic):
    return diagnostic == 'structured_report' or diagnostic.startswith('structured_report_partial:')


def render(job, report_path=None, *, on_artifacts=None):
    """Project one verified report. Artifact selection requires the old full projection too."""
    fallback = fallback_body(job)
    try:
        if report_path is None:
            return fallback, 'missing_report'
        obj = read_report(report_path)
        validate_report(job, obj)
        body, diagnostic = project_report(job, obj)
        if on_artifacts is not None and diagnostic == 'structured_report' and obj.get('artifacts'):
            try:
                project_report(job, obj, legacy=True)
            except ReportRejected:
                pass
            else:
                on_artifacts(obj)
        return body, diagnostic
    except ReportRejected as exc:
        return fallback, f'report_rejected:{exc}'
    except FileNotFoundError:
        return fallback, 'report_rejected:report_missing'
    except OSError:
        return fallback, 'report_rejected:report_open'
    except (ValueError, TypeError, KeyError, RecursionError):
        return fallback, 'report_rejected:report_format'
