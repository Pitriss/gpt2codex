<!-- gpt2codex-workspace-policy-v3 -->
## Managed workspace infrastructure

This block takes precedence over earlier workspace examples and readiness
instructions. Only the bridge manages infrastructure and validates storage.
Codex uses the existing project-relative paths `.tmp/` for temporary files,
`.log/` for logs and `.patches/` only for tasks that use Issue attachments.
Use these paths directly. If a needed path is missing or unusable, or an
operation on it fails, stop the task immediately and report the specific error.
Do not inspect targets or perform additional preflight checks. Do not create,
replace, repair or redirect the infrastructure, impose a location or mode,
or request or initiate bootstrap or ensure. Work files and subdirectories may
be created inside existing infrastructure within the approved task scope.
Never automatically delete patches.

The bridge uses its configured storage base, with `/tmp` as the default
fallback. Keep credentials and durable audit records out of disposable storage.
<!-- /gpt2codex-workspace-policy-v3 -->
