#!/usr/bin/env python3
"""Preclaim preparation of Rust-managed project-screen anchors.

Only the existing Rust screen lifecycle may archive/start GNU screen. This code
never starts Codex, adopts a screen by name, repeats a claim, or clears an
unresolved Queue job. The existing per-project Queue execution lock is held by
its caller for the entire preclaim and recovery sequence.
"""
import re
import signal
import subprocess
import time
import uuid
from pathlib import Path

import gpt2codex_queue_project as project_backend
import gpt2codex_queue_screen as slots


class RecoveryRefused(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise RecoveryRefused(message)


def _cli(proof, project, verb, *extra):
    """Invoke only the preclaim-pinned, local Rust CLI screen subcommands."""
    require(verb in ('status', 'recover', 'start'), 'Unrecognized screen recovery operation')
    require(re.fullmatch(r'[a-z0-9_-]{1,64}', project) is not None,
            'Unverified recovery project')
    arguments = [proof['cli'], 'screen', verb, '--config', proof['config'], '--id', project, *extra]
    with project_backend.pinned_executable(proof['cli'], proof['cli_stamp']) as pinned:
        result = subprocess.run(arguments, env=slots.clean_env(), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=15, check=False, **pinned)
    require(len(result.stdout) <= 4096 and len(result.stderr) <= 4096,
            'Oversized Rust screen response')
    if verb == 'start' and result.returncode != 0:
        if result.stderr.strip() == b'ERROR: an existing GNU screen session uses the reserved name':
            raise project_backend.ProjectBusy('project_busy: unverified screen uses the reserved name')
        if result.stderr.strip() == b'ERROR: project workspace is not ready':
            raise RecoveryRefused('Project workspace is not ready; see workspace health')
    require(result.returncode == 0,
            'Rust screen ' + verb + ' refused; manual review required')
    try:
        return result.stdout.decode('utf-8', 'strict').strip()
    except UnicodeError:
        raise RecoveryRefused('Invalid Rust screen output') from None


def _status(proof, project):
    output = _cli(proof, project, 'status')
    before, separator, task = output.partition(' task=')
    require(bool(separator) and len(task) <= 96, 'Malformed Rust screen status')
    try:
        fields = dict(field.split('=', 1) for field in before.split(' '))
    except ValueError:
        raise RecoveryRefused('Malformed Rust screen status fields') from None
    require(set(fields) == {'project_id', 'screen_name', 'state', 'session_id'}
            and fields['project_id'] == project
            and fields['screen_name'] == 'g2c-' + project
            and fields['state'] in ('attached', 'detached', 'interrupted',
                                    'unconfirmed', 'not_registered'),
            'Rust screen status identity invalid')
    if fields['state'] in ('attached', 'detached', 'interrupted'):
        require(re.fullmatch(r'[1-9][0-9]*\.' + re.escape(fields['screen_name']),
                             fields['session_id']) is not None,
                'Rust screen session ID invalid')
    else:
        require(fields['session_id'] == '-', 'Unexpected Rust screen session ID')
    return fields


def _check_approval(store, item):
    """Recheck at recovery time, while the caller holds its Queue execution lock."""
    number = item['number']
    with store.lock():
        state = store.load()
        job = state['jobs'].get(str(number))
        require(job is not None and job.get('status') in ('approved-project-screen', 'preapproved')
                and job.get('id') == item['id'] and job.get('digest') == item['digest']
                and job.get('project') == item['project']
                and job.get('backend', 'project-screen') == 'project-screen'
                and (job.get('status') != 'preapproved' or job.get('backend') == 'project-screen'),
                'Queue approval changed; no screen recovery')
        approval = job.get('preapproval', job)
        require(approval.get('workspace_binding') == item.get('_workspace_binding'),
                'Managed Queue storage approval changed; no screen recovery')
        for other in state['jobs'].values():
            if other is job:
                continue
            if other.get('project') == item['project'] and other.get('status') in ('running', 'unknown'):
                raise RecoveryRefused('project_busy: Unresolved project claim; manual review required')
            if (other.get('project') == item['project']
                    and other.get('status') in ('approved', 'approved-screen', 'approved-project-screen', 'preapproved')
                    and type(other.get('number')) is int and other['number'] < number):
                raise RecoveryRefused('Earlier approved project task must run first (FIFO)')


def _check_dead_anchor(store, project, root, status):
    """Require a verified, historically prepared anchor, never an arbitrary slot."""
    require(status['state'] == 'interrupted',
            'Screen is not provably interrupted; automatic recovery refused')
    expected_root = str(Path(root).resolve(strict=True))
    old = slots.read(project_backend._anchor_file(store, project))
    require(isinstance(old, dict) and old.get('number') == 0,
            'No proven previous Queue anchor; manual preparation required')
    view = old.get('view')
    require(isinstance(view, dict) and view.get('project') == project
            and view.get('root') == expected_root
            and view.get('full_id') == status['session_id']
            and type(view.get('pid')) is int and view['pid'] > 0
            and view['full_id'] == f"{view['pid']}.g2c-{project}"
            and isinstance(view.get('generation'), dict)
            and type(old.get('pid')) is int and old['pid'] > 0
            and isinstance(old.get('generation'), dict),
            'Old Queue anchor and Rust session identity differ')
    require(project_backend._old_process_gone(view['pid'], view['generation'])
            and project_backend._old_process_gone(old['pid'], old['generation']),
            'Old Queue anchor process may still be active')
    return view['full_id'], view['generation']['ticks']


def ensure_anchor(store, cfg, item, root, proof, *, recheck=None):
    """Return an idle anchor and the preparation event, if any, before claim."""
    project = item['project']
    try:
        return (*project_backend.anchor_ready(store, project, root), None)
    except project_backend.ProjectBusy:
        raise
    except (OSError, RuntimeError, ValueError):
        pass

    def check_preparation():
        if recheck is not None:
            refreshed = recheck()
            require(refreshed['digest'] == item['digest'], 'Queue approval changed before screen preparation')
        _check_approval(store, item)
        project_backend.validate_start(proof, project, root, cfg['codex_bin'])
        if item.get('_workspace_binding') is None:
            # Read-only approvals still require managed tmp/log to prepare.
            project_backend.workspace_binding(
                {'bridge_cli': proof['cli'], 'registry_config': proof['config']},
                project, root, cli_stamp=proof['cli_stamp'])
        project_backend._no_external_codex(root)

    status = _status(proof, project)
    state = status['state']
    live_states = ('attached', 'detached')
    require(state in (*live_states, 'not_registered', 'interrupted'),
            'Project screen identity unconfirmed; manual review required')
    check_preparation()
    require(_status(proof, project) == status, 'Project screen state changed')
    event = 'anchor_prepared'
    if state == 'interrupted':
        original_session, ticks = _check_dead_anchor(store, project, root, status)
        _cli(proof, project, 'recover', '--approve-recover',
             '--expect-session-id', original_session, '--expect-process-start-ticks', str(ticks))
        require(_status(proof, project)['state'] == 'not_registered',
                'Rust recovery did not release registered slot')
        check_preparation()
        event = 'anchor_recovered'
    elif state == 'not_registered':
        # A Queue record without a Rust slot can be evidence of a partial
        # recovery. Preserve it for reconciliation and do not start again.
        try:
            project_backend._anchor_file(store, project).lstat()
        except FileNotFoundError:
            pass
        else:
            raise RecoveryRefused('Queue anchor exists without a Rust slot; recovery review required')

    if state not in live_states:
        _cli(proof, project, 'start', '--anchor-only', '--approve-start',
             '--expect-root', root, '--task', 'Queue anchor')
        status = _status(proof, project)
        require(status['state'] in live_states
                and (state != 'interrupted' or status['session_id'] != original_session),
                'New project screen identity unverified')
        check_preparation()
    project_backend.prepare_anchor(store, project, root, expected_session=status['session_id'])
    view, anchor = project_backend.anchor_ready(store, project, root)
    require(view['full_id'] == status['session_id'],
            'Prepared Queue anchor has wrong Rust screen identity')
    return view, anchor, event


def late_project_result(store, job, slot, spec):
    """Prove a terminal result from the specific project runner, without repair."""
    require(all(spec.get(key) == job.get(claim) and spec.get(key) is not None
                for key, claim in (('issue_id', 'id'), ('worker_host', 'worker_host'),
                                   ('mode', 'mode'), ('number', 'number'),
                                   ('project', 'project'), ('digest', 'digest'),
                                   ('backend', 'backend')))
            and spec.get('backend') == 'project-screen'
            and spec.get('project_window_title') == slot.name,
            'Slot lacks the exact Issue, digest, host or window binding')
    result = slots.read(slot / 'result.json')
    phase = slots.read(slot / 'phase.json')
    require(isinstance(result, dict) and result == phase and result.get('phase') == 'turn_finished',
            'Phase and terminal result differ')
    code, finished, thread = (result.get(key) for key in ('exit_code', 'finished_at', 'thread_id'))
    started, completed = result.get('turns_started'), result.get('turns_completed')
    require(type(code) is int and -signal.NSIG < code <= 255
            and type(started) is int and type(completed) is int
            and 0 <= completed <= started <= 1
            and (code != 0 or started == completed == 1 and thread is not None)
            and thread == job.get('thread_id')
            and (thread is not None or started == 0),
            'Terminal result lacks the claim thread or has invalid turn counts')
    if thread is not None:
        require(isinstance(thread, str) and str(uuid.UUID(thread)) == thread,
                'Invalid terminal thread UUID')
    claimed, unknown = job.get('started_at'), job.get('finished_at')
    now = int(time.time())
    require(type(claimed) is type(unknown) is type(finished) is int
            and 0 < claimed <= min(unknown, finished) <= max(unknown, finished) <= now,
            'Result is stale or outside the claim timeline')
    for filename in ('spec.json', 'window.json', 'runner.claim', 'phase.json', 'result.json'):
        evidence = slots.private(slot / filename).stat()
        earliest, latest = (finished, now) if filename in ('phase.json', 'result.json') else (claimed, finished)
        require(evidence.st_nlink == 1 and earliest <= int(evidence.st_mtime) <= latest
                and (filename != 'runner.claim' or evidence.st_size == 0),
                'Stale or mismatched slot evidence: ' + filename)
    window = slots.read(slot / 'window.json')
    anchor = spec.get('project_anchor')
    require(isinstance(anchor, dict) and type(anchor.get('number')) is int and anchor['number'] == 0
            and isinstance(window, dict) and type(window.get('number')) is int
            and window['number'] > 0, 'Missing project anchor or runner window binding')
    view, runner = anchor.get('view'), window.get('runner')
    require(isinstance(view, dict) and view.get('project') == job['project']
            and view.get('root') == spec['cwd'] and type(view.get('pid')) is int
            and view.get('full_id') == spec.get('project_session')
            and view['full_id'] == f"{view['pid']}.g2c-{job['project']}"
            and isinstance(runner, dict), 'Missing exact project screen generation')
    server, anchor_process = view.get('generation'), anchor.get('generation')
    socket_identity = view.get('socket')
    require(isinstance(server, dict) and isinstance(anchor_process, dict)
            and isinstance(socket_identity, list) and len(socket_identity) == 2
            and all(type(value) is int and value >= 0 for value in socket_identity)
            and isinstance(server.get('boot'), str)
            and server.get('boot') == anchor_process.get('boot') == runner.get('boot')
            and all(type(gen.get('ticks')) is int for gen in (server, anchor_process, runner))
            and 0 < server['ticks'] <= anchor_process['ticks'] <= runner['ticks']
            and len({view['pid'], anchor.get('pid'), runner.get('pid')}) == 3,
            'Runner, screen and anchor generations disagree')
    require(project_backend._old_process_gone(runner.get('pid'), runner),
            'Recorded project runner is still alive')
    if project_backend._old_process_gone(view['pid'], server):
        require(project_backend._old_process_gone(anchor.get('pid'), anchor_process),
                'Recorded project anchor is still alive')
        directory = Path(view['directory'])
        require(directory == project_backend._socket_directory(),
                'Recorded screen socket directory differs')
        try:
            (directory / view['full_id']).lstat()
        except FileNotFoundError:
            return result
        raise RecoveryRefused('Recorded screen socket still exists')
    require(project_backend.anchor_ready(store, job['project'], spec['cwd']) == (view, anchor),
            'Current screen or idle anchor differs from the claim')
    return result
