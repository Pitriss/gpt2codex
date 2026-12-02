# gpt2codex

Local Rust bridge and optional Qt6 GUI for explicitly registered projects and
persistent Codex terminals. GNU screen is the default multiplexer; tmux is an
optional per-project preference. Konsole KPart and QTermWidget are independent
terminal backends. Codex is supplied separately by the operator.

The Debian package release target is **0.1.6** (tag `v0.1.6`).
A pushed stable tag starts isolated Debian package builds and release tests.
Publication happens only after mandatory checks and the configured
GitHub environment and RELEASE_PUBLISH_ENABLED gate. Debian 13 amd64 is
release-blocking. Arm64 and armhf remain experimental. The armhf follow-up
runs all package tests under a full-system ARMv7 kernel and may supplement an
existing approved release only after its own validation. Consult the actual
release assets and CI results; preparing a version does not publish it or
establish native ARM hardware or Devuan compatibility.

## GitHub Queue in 0.1.6

- Preserve valid handoff entries when individual entries fail validation.
- Support explicit correction of previously published fallback handoffs.

## GitHub Queue in 0.1.5

- Project-screen is the default when no backend is configured. Existing
  explicit backend selections are honored. The worker keeps polling while
  jobs run and supports opt-in parallel execution across projects.
- Queue Console attaches to the verified live screen window. Text logs
  remain available after the window exits. Completed legacy jobs release
  their screen slot process. Continue a verified thread explicitly with Codex.
- The [Queue guide](gpt2codex-github-queue-README.md) covers document attachments
  in both directions and switching between installed PROD and local DEV.

## GitHub Queue in 0.1.4

- Per-project opt-in preapproval binds the request digest to the local policy.
  Invocation-local Codex profiles control network access and explicit
  read, write and deny paths. Built-in read access still applies, so the read
  directory list cannot serve as a complete allowlist.
- Separate attachment opt-in supports verified Issue comment and Artifact
  downloads into bridge-managed `.patches/`. Workspace policy V3 defines how
  managed paths are used. Queue also corrects delivery of its short handoff.
- The project permissions editor includes native command prefixes for default,
  ask and forbid. It offers no native allow bypass. **Follow log** controls
  tailing in Queue Worker.
- Queue polling defaults to 20 seconds, also its minimum. Longer explicit
  intervals remain valid. Local desktop notifications mark preapproved jobs
  when `notify-send` is available. The opt-in `project-screen` canary prepares
  a verified idle project anchor before claiming a job.

See the [Queue guide](gpt2codex-github-queue-README.md) for setup and limits.

### Final v0.1.6 release checks

Run from the checkout on the Debian build host. The screen test uses only an
owned synthetic fixture. Check that the fixture ran without skips.

```sh
G2C_QUEUE_SCREEN_FIXTURE=1 TMPDIR="$PWD/.tmp" python3 -B tests/unit/gpt2codex-queue-screen-test.py EventTests.test_real_screen_inventory_and_detach
dpkg-checkbuilddeps && G2C_MARKER_FIXTURE_BASE=/tmp python3 -B gpt2codex-alpha.py build-local
```

If only Debian's Cargo and Rust package registration is missing and a working
Rust toolchain is already installed, use the existing diagnostic build mode:

```sh
G2C_MARKER_FIXTURE_BASE=/tmp python3 -B gpt2codex-alpha.py build-local --allow-unmanaged-rust-toolchain
```

Review the staged diff and include the source files for the runtime, documents,
Qt scrollback, service example and runtime tests. After the approved commit on
`main`, the operator starts the existing tag workflow:

```sh
git tag -a v0.1.6 -m "gpt2codex v0.1.6"
git push --atomic origin main refs/tags/v0.1.6
```

The workflow publishes only with `RELEASE_PUBLISH_ENABLED=true`, approval in
`stable-release`, and the required Debian amd64 build and install receipt.
For activation and rollback see the [Queue guide](gpt2codex-github-queue-README.md#aktivace-prod-a-návrat-na-dev).

## Safety and current limits

The GUI only attaches verified existing sessions. Manual starts need explicit
local approval. Changing a project's multiplexer preference never migrates, stops,
detaches or replaces an existing session. Reconnect never restarts Codex.
Installation/removal supplies no service, autostart, session recovery or
registry/socket migration. No particular init system is required.

The original yellow artifacts in live Codex TUI remain unresolved; synthetic
render tests are not proof of their elimination. Attention Manager is not
implemented. See [GUI behavior](gui/README.md), [tmux lifecycle and archival](.ai/TMUX_LIFECYCLE.md)
and [manual TUI comparison](.ai/TMUX_COMPARISON.md).

## Build and validate

Debian 13 development packages: Rust/Cargo >= 1.85, CMake, g++, Qt6 >= 6.8,
`libqtermwidget-dev`, `libutf8proc-dev`, `libkf6parts-dev`,
`libkf6coreaddons-dev`, and `konsole-kpart` for integration tests.

```sh
cargo test --locked --offline --all-targets
cargo build --locked --offline --release
python3 ./tests/integration/gpt2codex-project-icons-test.py
```

Offline Cargo needs an already populated cache; fetch with `cargo fetch
--locked` first when network access is explicitly allowed. The GUI helper
uses the established CMake workflow and isolated configuration. No Codex or
multiplexer server is started by the icon/build tests.

Debian packaging, exact CI image/action/archive pins, dependency policy,
clean install tests and the separate release approval gate are described in
[packaging and CI](.ai/PLATFORMS_CI.md). Do not run Debian clean/build targets
in a valuable dirty checkout; stage the current files in an isolated tree.

## Configuration and operator use

See [configuration example](.ai/examples/config.toml) and
[project example](.ai/examples/projects/example.toml). Examples are templates,
not live local configuration. Projects/workspace setup is a separate explicit
local CLI operation. Start with `gpt2codex --help`; the package does not run
setup, install Codex or create projects automatically.

The GUI executable is `gpt2codex-gui`. `screen` and `git` are required by the
package; `tmux` is suggested. Konsole's runtime plugin and SVG/theme support
are recommended. Without Konsole's KPart the packaged QTermWidget backend
remains available. Read-only `--backend-probe` reports actual usability.

## Contributing

Read [AGENTS.md](AGENTS.md) and [.ai/README.md](.ai/README.md). Sources may be
untracked in the current local preparation; preserve the actual worktree.
The historic alpha candidate inventory is
[ALPHA_COMMIT_FILES.md](.ai/ALPHA_COMMIT_FILES.md). Runtime logs, local configs,
session registries, caches and the private handoff are excluded.

License: [MIT](LICENSE); packaged Rust dependency notices are installed with
the binaries. Qt/KDE/QTermWidget remain system-provided dynamic libraries.
