"""Bounded, issue-scoped patch transport and managed storage."""
import base64
import binascii
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import uuid


MAX_PATCHES = 4
MAX_PATCH = 40 * 1024  # fits in GitHub's base64 comment body limit
MAX_SOURCE_RESPONSE = 512 * 1024
REFERENCE = re.compile(r'(artifact|comment):([1-9][0-9]{0,17})(?: ([a-f0-9]{64}))?')
NAME = re.compile(r'[A-Za-z0-9_-][A-Za-z0-9_.-]{0,113}\.patch')
COMMENT = re.compile(r'g2c-patch-v1 (' + NAME.pattern + r')\n([A-Za-z0-9+/]+={0,2})\n?')
TIMESTAMP = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z')
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class PatchError(RuntimeError):
    pass


def parse_manifest(manifest):
    refs = []
    for line in manifest.splitlines():
        match = REFERENCE.fullmatch(line)
        if not match or len(refs) == MAX_PATCHES:
            raise PatchError('Invalid patch references (maximum four)')
        kind, number, digest = match.groups()
        reference = f'{kind}:{number}'
        if any(ref['reference'] == reference for ref in refs):
            raise PatchError('Duplicate patch reference')
        refs.append({'reference': reference, 'expected_sha256': digest})
    if not refs:
        raise PatchError('Empty patch manifest')
    return refs


def _actor(actor, authors):
    if (not isinstance(actor, dict) or not isinstance(actor.get('login'), str)
            or actor['login'].casefold() not in authors
            or type(actor.get('id')) is not int or actor['id'] <= 0):
        raise PatchError('Patch author or editor outside allowlist')
    return {'login': actor['login'], 'id': actor['id']}


def fetch(api, cfg, item, ref, *, document_format=None):
    reference = ref['reference']
    kind, number = reference.split(':')
    name_pattern, comment_pattern, limit = document_format or (NAME, COMMENT, MAX_PATCH)
    source = api.document_source if document_format else api.patch_source
    value = source(item['number'], kind, int(number))
    authors = {name.casefold() for name in cfg['allowed_authors']}
    if not isinstance(value, dict):
        raise PatchError('Invalid patch source response')
    if kind == 'artifact':
        artifact = value.get('artifact')
        versions = value.get('versions')
        if (not isinstance(artifact, dict) or artifact.get('number') != int(number)
                or artifact.get('type') != 'generic' or not isinstance(versions, list)
                or not versions or not isinstance(versions[0], dict)):
            raise PatchError('Invalid GitHub Issue artifact')
        latest = versions[0]
        name, body = artifact.get('name'), artifact.get('body')
        version = latest.get('version')
        if (type(version) is not int or version <= 0 or latest.get('name') != name
                or latest.get('body') != body or not isinstance(body, str)):
            raise PatchError('Artifact current version mismatch')
        try:
            data = body.encode('utf-8')
        except UnicodeError:
            raise PatchError('Artifact body must be UTF-8') from None
        actor = _actor(artifact.get('creator'), authors)
        editor = _actor(artifact.get('updated_by_actor'), authors)
        if _actor(latest.get('actor'), authors) != editor:
            raise PatchError('Artifact editor mismatch')
        source_id, updated = artifact.get('id'), artifact.get('updated_at')
        if document_format and (type(artifact.get('number')) is not int
                or version != 1 or actor != editor
                or updated != artifact.get('created_at') or value.get('total_count') != 1
                or value.get('has_next_page') is not False):
            raise PatchError('Document artifact must have one immutable version')
    else:
        if (value.get('id') != int(number)
                or not isinstance(value.get('issue_url'), str)
                or value['issue_url'].casefold() !=
                f"https://api.github.com/repos/{cfg['repository']}/issues/{item['number']}".casefold()):
            raise PatchError('Patch comment belongs to a different repository or Issue')
        actor = editor = _actor(value.get('user'), authors)
        source_id, updated = value['id'], value.get('updated_at')
        # REST supplies the comment author, but not the editor. Refuse edits.
        if not updated or updated != value.get('created_at'):
            raise PatchError('Edited patch comments are unsupported; use a new comment')
        body = value.get('body')
        match = comment_pattern.fullmatch(body) if isinstance(body, str) else None
        if not match:
            raise PatchError('Invalid patch comment format')
        name, encoded = match.groups()
        try:
            data = base64.b64decode(encoded, validate=True)
        except binascii.Error:
            raise PatchError('Invalid base64 patch bytes') from None
        if base64.b64encode(data).decode('ascii') != encoded:
            raise PatchError('Noncanonical base64 patch bytes')
        version = None
    if (not isinstance(name, str) or not name_pattern.fullmatch(name)
            or not isinstance(updated, str) or not TIMESTAMP.fullmatch(updated)
            or type(source_id) is not int or source_id <= 0
            or not 0 < len(data) <= limit or b'\0' in data):
        raise PatchError('Invalid patch filename, metadata or size')
    digest = hashlib.sha256(data).hexdigest()
    if ref['expected_sha256'] and ref['expected_sha256'] != digest:
        raise PatchError('Patch SHA256 does not match manifest')
    metadata = {**ref, 'name': name, 'sha256': digest, 'author': actor,
                'editor': editor, 'id': source_id, 'version': version, 'updated_at': updated}
    return metadata, data


def storage_binding(cfg, item):
    # Reuse the trusted bridge executable and registry configuration used for
    # project-screen admission. The remote payload supplies only the project ID.
    import gpt2codex_queue_project as bridge
    import gpt2codex_queue_screen as slots

    cli = (cfg.get('_runtime') or {}).get('bridge_cli') or cfg.get('bridge_cli') or shutil.which('gpt2codex')
    if not cli:
        raise PatchError('Rust bridge CLI unavailable')
    config = bridge.registry_config(cfg)
    with bridge.pinned_executable(cli) as pinned:
        result = subprocess.run(
            [cli, 'workspace', 'patch-storage', '--config', str(config), '--id', item['project']],
            env=slots.clean_env(), stdin=subprocess.DEVNULL,
            capture_output=True, timeout=10, **pinned)
    if result.returncode or len(result.stdout) > 16384:
        raise PatchError('Managed .patches unavailable or conflicting; check workspace health and run workspace ensure')
    try:
        value = json.loads(result.stdout)
        root, target = value['root'], Path(value['target'])
        expected = Path(cfg['project_roots'][item['project']]).resolve(strict=True)
        if (value['id'] != item['project'] or root != str(expected)
                or not target.is_absolute() or '..' in target.parts
                or target.resolve(strict=True) != target
                or target.parent.name != item['project'] or target.name != 'patches'):
            raise ValueError()
    except (KeyError, TypeError, ValueError, OSError, RuntimeError):
        raise PatchError('Patch storage does not match the registered project') from None
    return {'root': root, 'target': str(target)}


@contextlib.contextmanager
def _issue_directory(binding, number, create):
    # Open every directory component without following symlinks. The checkout
    # symlink is checked against the independently obtained bridge target.
    with contextlib.ExitStack() as stack:
        def opened(path, parent=None):
            fd = os.open(path, DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        target = Path(binding['target'])
        project = opened(binding['root'])
        if os.readlink('.patches', dir_fd=project) != str(target):
            raise PatchError('Managed .patches link changed; check workspace ensure')
        parent = opened('/')
        for part in target.parts[1:]:
            parent = opened(part, parent)
        name = f'issue-{number}'
        if create:
            try:
                os.mkdir(name, mode=0o700, dir_fd=parent)
            except FileExistsError:
                pass
        yield opened(name, parent)


def _read(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                 dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_PATCH:
            raise PatchError('Existing patch has an invalid type or size')
        return stream.read(MAX_PATCH + 1)


def install(binding, number, metadata, payloads):
    with _issue_directory(binding, number, True) as directory:
        for patch, data in zip(metadata, payloads, strict=True):
            name = patch['name']
            try:
                existing = _read(directory, name)
            except FileNotFoundError:
                existing = None
            if existing is not None:
                if existing != data:
                    raise PatchError('Existing patch differs; preserve it and use a new filename')
                continue
            staging = '.stage-' + uuid.uuid4().hex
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
                    if _read(directory, name) != data:
                        raise PatchError('Concurrent conflicting patch; preserved existing file') from None
            finally:
                os.unlink(staging, dir_fd=directory)
        os.fsync(directory)


def verify_installed(binding, number, metadata):
    with _issue_directory(binding, number, False) as directory:
        for patch in metadata:
            name = patch['name']
            if not NAME.fullmatch(name) or hashlib.sha256(_read(directory, name)).hexdigest() != patch['sha256']:
                raise PatchError('Installed patch identity changed; launch refused')
