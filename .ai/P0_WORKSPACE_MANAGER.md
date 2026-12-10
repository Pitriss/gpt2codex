# P0-E: Managed Workspace bootstrap (local CLI only)

## Shared policy synchronization

Codex reads the versioned rules before each new or resumed managed task.
A newly bootstrapped workspace receives V1, V2 and V3 from the template.
V3 supersedes earlier workspace examples. For an existing installation,
run the following explicitly from the repository root with the updated CLI.

```sh
./target/release/gpt2codex workspace sync-policy --id gpt2codex
```

The command validates the existing managed blocks, appends missing versions
and preserves user text. Unexpected edits inside a managed block stop the
sync. Repeating the command with all versions installed makes no changes.


## Accepted behavior

The bridge owns managed-project bootstrap and persistent project configuration.
Codex uses existing project-relative `.tmp/`, `.log/` and `.patches/` when
needed by the task. A missing or unusable path or failed operation ends the
task immediately with the specific error. Codex uses paths directly, without
target discovery, additional preflight, repair, redirection or requests for
bootstrap. Normal work files and subdirectories are permitted within approved
scope. Patches are never automatically deleted.

The first managed project is this repository:

- `project_id = gpt2codex`
- Current local directory: `gpt2codex`, located directly under `project_dir` (GitHub naming is independent of the local checkout).
- GitHub target: `Pitriss/gpt2codex` (rename authorized; verify the result before treating the target as current).
- Private work areas: `.tmp/`, `.log/` and `.patches/` backed by the configured storage base
- Shared rules: `<project_dir>/.ai/`
- Persistent global configuration: `$XDG_CONFIG_HOME/chatgpt2codex/config.toml` (with fallback to `~/.config`)
- Per-project configuration: `.../chatgpt2codex/projects/gpt2codex.toml`
- Git author: only local `pitriss <5106460+Pitriss@users.noreply.github.com>`

The P0-E helper discovers the directory name from the real Git checkout root
instead of assuming it matches the GitHub repository name.

Bootstrap is a **local, explicit write operation**, not exposed to ChatGPT
through MCP in P0-E. `workspace bootstrap` registers an existing normal Git
checkout. It does not clone a repo or contact GitHub.

## Rust CLI

```
gpt2codex workspace bootstrap --project-dir /home/peva/TEMP/mycode --id gpt2codex --directory gpt2codex --git-name pitriss --git-email 5106460+Pitriss@users.noreply.github.com --codex-name Kóďa
gpt2codex workspace health --id gpt2codex
gpt2codex workspace ensure --id gpt2codex
gpt2codex project info --id gpt2codex
gpt2codex project sessions --id gpt2codex
```

`workspace bootstrap` and `workspace ensure` are idempotent, additive-only
operations. They install the versioned defaults packaged into the Rust binary
only where a file is missing. Existing AGENTS.md, project context, overrides
and shared rules are not overwritten. The bootstrap creates the global TOML
if missing and registers only the expressly requested project; it does **not**
automatically enroll neighboring repositories.

The bridge validates the configured `workspace.temp_base` (`/tmp` by
default), private per-project directories and exact authorized destinations
for managed links. Conflicts abort the operation. After volatile storage loss,
an operator can run `workspace ensure` to recreate missing infrastructure.

The bridge also appends `/.tmp`, `/.log`, `/.patches` and `/.ai/.project_codex.md` to the
**local** `.git/info/exclude`, preserving existing content. No `.gitignore`
change is required. Existing Git identity values are retained if correct;
conflicting values cause a hard error rather than silent replacement.

## Constraints and incomplete work

- Main Rust daemon, MCP gateway, persistent task state and approval agent are **not** part of P0-E.
- No arbitrary remote filesystem or command tool is introduced.
- P0-E supports ordinary `.git/` checkouts for write bootstrap, not linked worktrees.
- First-time initialization is additive; it is not a transactional filesystem rollback.
- OS path checks are suitable for a local operator-triggered bootstrap, not yet a
  security boundary against a concurrent, malicious process running as the same user.
  Before enabling remote write operations, use descriptor-relative/openat2 checks,
  strict sandboxing and recorded local approvals.
- Runtime `/tmp` directories and contents are volatile. Permanent audit / approvals
  will live elsewhere; never place secrets in generated logs.
- Shared templates installed into `<project_dir>/.ai` are user-editable and preserved
  by re-runs. Changes to template versions do not auto-overwrite local modifications.

## P0-E validation criteria

1. Unit tests for creation, rerun, recovery from cleaned `/tmp`, and denial of
   conflicting symlinks, insecure temp directories, unapproved Git identity
   replacement and invalid IDs.
2. Real host: run `workspace bootstrap` for `gpt2codex`, followed by `health`.
3. Confirm only `gpt2codex` was persistently registered and no other project changed.
4. Inspect workspace symlinks and Git exclusion, and confirm existing AI context
   documents remain untouched.
5. No commit, push, package installation, branch switch or service creation.

## P0-F extension

The `workspace adopt` operation integrates existing checkouts, preserving
existing `AGENTS.md`, project context and local Git identity. See
`P0_EXISTING_PROJECTS.md` for safe dry-run, conflict handling and per-project
configuration. The original P0-E `bootstrap` behavior for `gpt2codex` is
unchanged.

## Optional Queue documentation

Local `workspace bootstrap` and `workspace adopt` add a managed Queue
discovery block to `AGENTS.md`. This is a narrow addition to the documented
P0-E/P0-F behavior. Existing user text is preserved, and adoption dry runs
validate the documents and markers without writing them. The discovery block
records the registered ID and directs Codex to read the installed project-local
copies of the [Queue guide](QUEUE_GUIDE.md) and [Issue syntax](QUEUE_ISSUE_FORMAT.md)
when explicitly asked to use Queue. This works through the existing root
`AGENTS.md` entry point, including when a project has a custom context list.
The files are ordinary Markdown readable inside the project. The registry
context allowlist continues to govern `project read` and MCP context reads.

To install the same documentation for an already registered project, run:

```sh
gpt2codex workspace sync-queue --id PROJECT_ID
```

Use the local registry ID. The command accepts the usual optional `--config`
and reports `updated` or `unchanged`. It validates the selected registration
and changes only the discovery block and missing Queue documents in that
checkout. `workspace ensure` and `workspace sync-policy` follow their usual
paths. Neither reads nor writes Queue configuration through this feature.

Bootstrap, adopt and sync preserve a valid managed block and byte-identical
documents. They refuse a modified, duplicate, incomplete or foreign-ID block
or a conflicting document and identify the affected file for manual review.
If a later build ships different document bytes, review and reconcile existing
copies before rerunning sync. An I/O error stops the operation and may leave an
incomplete addition requiring local review.

Workspace registration and this documentation do not enroll a project in
Queue. Availability depends on the existing local Queue project, author,
approval and backend configuration. These commands do not change that policy
or dispatch an Issue. CLI, GUI/Console and session work remain available
independently of Queue.
