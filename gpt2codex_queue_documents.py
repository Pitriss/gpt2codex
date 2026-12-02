"""Issue-scoped text documents, explicit file selection and publication outbox."""
import contextlib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import uuid

import gpt2codex_queue_patches as patches

MAX_FILE = 128 * 1024
MAX_FILES = 4
NAME = re.compile(r'[A-Za-z0-9_-][A-Za-z0-9_.-]{0,113}\.(?:md|txt|json|log)')
COMMENT = re.compile(r'g2c-document-v1 (' + NAME.pattern + r')\n([A-Za-z0-9+/]+={0,2})\n?')
DIFF = re.compile(r'(?m)^diff (?:--git|--cc|--combined|-[^\n]+)|^--- [^\n]+\n\+\+\+ |'
                  r'^\*\*\* [^\n]+\n--- |^Index: [^\n]+\n=+|^\*\*\* Begin Patch$')
PRIVATE_NAME = re.compile(
    r'(?:auth|credentials?|secrets?|tokens?|id_rsa|id_ed25519|kubeconfig|netrc)(?:[.][A-Za-z0-9_.-]+)?',
    re.IGNORECASE)
TYPES = {'.md': 'text/markdown', '.txt': 'text/plain', '.log': 'text/plain',
         '.json': 'application/json', '.patch': 'text/x-patch'}


class DocumentError(ValueError):
    pass


def parse_manifest(manifest):
    try:
        refs = patches.parse_manifest(manifest)
    except patches.PatchError:
        raise DocumentError('Invalid document manifest (one to four distinct references required)') from None
    if any(not ref['expected_sha256'] for ref in refs):
        raise DocumentError('Every document reference requires SHA256')
    return refs


def decode_text(data):
    if not 0 < len(data) <= MAX_FILE:
        raise DocumentError('Document must contain 1 to 131072 bytes')
    try:
        text = data.decode('utf-8')
    except UnicodeError:
        raise DocumentError('Document must be UTF-8 text') from None
    if any((ord(char) < 32 and char not in '\t\r\n') or 127 <= ord(char) <= 159 for char in text):
        raise DocumentError('Document contains binary or control data')
    return text


def fetch(api, cfg, item, ref):
    try:
        meta, data = patches.fetch(api, cfg, item, ref, document_format=(NAME, COMMENT, MAX_FILE))
    except patches.PatchError as exc:
        # Keep the original patch error strings on the patch entry point.
        raise DocumentError(re.sub('patch', 'document', str(exc), flags=re.IGNORECASE)) from None
    if DIFF.search(decode_text(data).lstrip('\ufeff').replace('\r\n', '\n')):
        raise DocumentError('Patch content is not a document; use the patch manifest')
    meta['size'] = len(data)
    return meta, data


def relative_document(number, name):
    return f'.tmp/issue-{number}/documents/{name}'


def open_dir(stack, path, parent=None):
    fd = os.open(path, patches.DIR_FLAGS, dir_fd=parent)
    stack.callback(os.close, fd)
    return fd


def open_absolute(stack, path):
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise DocumentError('Invalid registered storage path')
    fd = open_dir(stack, '/')
    for part in path.parts[1:]:
        fd = open_dir(stack, part, fd)
    return fd


def open_managed(stack, root_fd, kind, entry):
    target, dev, ino = entry
    if os.readlink('.' + kind, dir_fd=root_fd) != target:
        raise DocumentError('Managed document storage changed')
    directory = open_absolute(stack, target)
    st = os.fstat(directory)
    if (st.st_dev, st.st_ino) != (dev, ino):
        raise DocumentError('Managed document storage identity changed')
    return directory


@contextlib.contextmanager
def input_directory(binding, number, create=False):
    if type(number) is not int or number <= 0:
        raise DocumentError('Invalid document Issue number')
    with contextlib.ExitStack() as stack:
        root = open_absolute(stack, binding['root'])
        directory = open_managed(stack, root, 'tmp', binding['directories']['tmp'])
        for name in (f'issue-{number}', 'documents'):
            if create:
                try:
                    os.mkdir(name, mode=0o700, dir_fd=directory)
                except FileExistsError:
                    pass
            directory = open_dir(stack, name, directory)
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise DocumentError('Unsafe managed document directory')
        yield directory


def read_file(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                 dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_FILE:
            raise DocumentError('Invalid document type, link count or size')
        data = stream.read(MAX_FILE + 1)
        after = os.fstat(stream.fileno())
        if (info.st_mtime_ns, info.st_ctime_ns, info.st_size) != (
                after.st_mtime_ns, after.st_ctime_ns, after.st_size):
            raise DocumentError('Document changed while reading')
    return data


def install(binding, number, metadata, payloads):
    with input_directory(binding, number, create=True) as directory:
        for meta, data in zip(metadata, payloads, strict=True):
            name = meta['name']
            if not NAME.fullmatch(name) or hashlib.sha256(data).hexdigest() != meta['sha256']:
                raise DocumentError('Document identity changed before installation')
            staging = '.document-' + uuid.uuid4().hex
            fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.link(staging, name, src_dir_fd=directory, dst_dir_fd=directory,
                            follow_symlinks=False)
                except FileExistsError:
                    pass
            finally:
                os.unlink(staging, dir_fd=directory)
            if read_file(directory, name) != data:
                raise DocumentError('Existing document differs; preserved existing file')
        os.fsync(directory)


def verify_installed(binding, number, metadata):
    with input_directory(binding, number) as directory:
        for meta in metadata:
            name = meta['name']
            if (not NAME.fullmatch(name)
                    or hashlib.sha256(read_file(directory, name)).hexdigest() != meta['sha256']):
                raise DocumentError('Installed document identity changed; launch refused')


def file_parts(path):
    if not isinstance(path, str) or not 1 <= len(path) <= 220:
        raise DocumentError('Publication requires a bounded project-relative file path')
    parts = path.split('/')
    managed = {'.tmp', '.log', '.patches'}
    if (any(not re.fullmatch(r'[A-Za-z0-9_.-]+', part) for part in parts)
            or any(part.startswith('.') for part in (parts[1:] if parts[0] in managed else parts))
            or any(PRIVATE_NAME.fullmatch(part) for part in parts)
            or not (NAME.fullmatch(parts[-1]) or patches.NAME.fullmatch(parts[-1]))
            or len(parts) == 1 and parts[0] in managed):
        raise DocumentError('Publication path or text extension is not allowed')
    return parts


def selections(obj):
    paths = obj.get('artifacts', [])
    if not isinstance(paths, list) or len(paths) > MAX_FILES:
        raise DocumentError('Select at most four individual files')
    for path in paths:
        file_parts(path)
    if len(set(paths)) != len(paths):
        raise DocumentError('Duplicate publication path')
    return paths


def output_file(cfg, job, path):
    import gpt2codex_queue_project as project

    parts = file_parts(path)
    root = Path(cfg['project_roots'][job['project']]).resolve(strict=True)
    if job.get('artifact_root', str(root)) != str(root):
        raise DocumentError('Registered publication root changed')
    configured = [cfg.get('token_file'), cfg.get('registry_config'),
                  cfg.get('_preapproval_config_path'), str(project.registry_config(cfg))]
    candidate = root.joinpath(*parts)
    actual = candidate.resolve()
    if any(actual == Path(value).expanduser().resolve() for value in configured if value):
        raise DocumentError('Publication of private configuration is forbidden')
    if parts[0] in ('.tmp', '.log', '.patches'):
        if parts[1] == 'github-queue' or any(
                re.fullmatch(r'issue-[0-9]+', part) and part != f"issue-{job['number']}"
                for part in parts[1:-1]):
            raise DocumentError('File belongs to Queue internals or another Issue')
    deny = set()
    for profile in (job.get('preapproval', {}).get('sandbox', {}),
                    cfg.get('preapproved_projects', {}).get(job['project'], {}).get('sandbox', {})):
        deny.update(profile.get('deny_paths', []))
    if any(Path(path) in (candidate, actual, *candidate.parents, *actual.parents)
           or Path(path).resolve() in (actual, *actual.parents) for path in deny):
        raise DocumentError('File is denied by the project sandbox profile')
    cli = project.bridge_executable(cfg)
    config = project.registry_config(cfg)
    with project.registry_lease(config), contextlib.ExitStack() as stack:
        directory = open_absolute(stack, root)
        kind = parts[0][1:] if parts[0] in ('.tmp', '.log', '.patches') else None
        if kind in ('tmp', 'log'):
            binding = project.workspace_binding(cfg, job['project'], str(root))
            directory = open_managed(stack, directory, kind, binding['directories'][kind])
        elif kind == 'patches':
            binding = patches.storage_binding(cfg, job)
            target = binding['target']
            if os.readlink('.patches', dir_fd=directory) != target:
                raise DocumentError('Managed patch link changed')
            directory = open_absolute(stack, target)
        else:
            project.registered_metadata(cli, config, job['project'], root)
        for part in parts[1 if kind else 0:-1]:
            directory = open_dir(stack, part, directory)
        payload = read_file(directory, parts[-1])
    text = decode_text(payload)
    if re.search(r'-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----|'
                 r'\b(?:ghp_|github_pat_)[A-Za-z0-9_]{25,}\b|'
                 r'\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}\b', text):
        raise DocumentError('File contains credential material')
    return payload, text


def entry(cfg, job, path):
    payload, _ = output_file(cfg, job, path)
    digest = hashlib.sha256(payload).hexdigest()
    filename = PurePosixPath(path)
    identity = [cfg['repository'].casefold(), job['id'], job['number'], job['project'],
                job['digest'], job.get('handoff_nonce'), path, digest]
    key = hashlib.sha256(json.dumps(identity, separators=(',', ':')).encode()).hexdigest()
    remote_name = f'g2c-{key[:40]}-{filename.stem[:64]}{filename.suffix}'
    return {'path': path, 'name': filename.name, 'remote_name': remote_name,
            'sha256': digest, 'size': len(payload), 'type': TYPES[filename.suffix],
            'phase': 'pending', 'notice': 'pending', 'diagnostic': 'publication_pending'}


def validate_remote(api, number, row, actor, number_remote):
    data = api.document_source(number, 'artifact', number_remote)
    artifact, versions = data['artifact'], data['versions']
    body = artifact.get('body')
    if not isinstance(body, str):
        raise DocumentError('Artifact readback body invalid')
    payload = body.encode('utf-8')
    creator, editor = artifact.get('creator') or {}, artifact.get('updated_by_actor') or {}
    if (artifact.get('name') != row['remote_name'] or artifact.get('type') != 'generic'
            or type(artifact.get('number')) is not int or artifact.get('number') != number_remote
            or type(artifact.get('id')) is not int or artifact['id'] <= 0 or creator.get('id') != actor
            or editor.get('id') != actor or not artifact.get('created_at')
            or artifact['created_at'] != artifact.get('updated_at')
            or data.get('total_count') != 1 or data.get('has_next_page') is not False
            or len(versions) != 1 or type(versions[0].get('version')) is not int
            or versions[0].get('version') != 1
            or (versions[0].get('actor') or {}).get('id') != actor
            or versions[0].get('name') != row['remote_name'] or versions[0].get('body') != body
            or len(payload) != row['size'] or hashlib.sha256(payload).hexdigest() != row['sha256']):
        raise DocumentError('Artifact readback conflict')
    return number_remote
