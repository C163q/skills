---
name: antigravity-environment
description: Use in Antigravity when sandboxed shell commands report missing files, broken symlinks, or missing CLI commands for paths outside the workspace.
---

# Antigravity Environment

## Sandbox visibility gaps

In `run_command`'s default sandbox, paths outside the workspace and non-whitelisted `$PATH` directories are hidden rather than rejected with `EACCES`/`EPERM`, and tool output may omit any sandbox warning.

- **Reading files outside the workspace**: use `read_file` directly for known external paths instead of reading them through a sandboxed shell command (which fails with `ENOENT`).
- **Symlinks to external targets**: a symlink pointing outside the workspace appears broken inside the sandbox (`lexists` is true, target lookup returns `ENOENT`). Verify with `read_file` or rerun the check with `BypassSandbox: true` before concluding the link is broken or a drive is unmounted.
- **`command not found` (exit 127) for user-installed CLIs**: system binaries (e.g. `/usr/bin/ls`) and some whitelisted user directories (e.g. `~/.cargo/bin`, `~/.local/bin`) are visible, while other `$PATH` directories (such as homebrew, `~/bin`, language version managers, or package-manager shims) can appear missing or empty. Before assuming a CLI is not installed, rerun the lookup or command with `BypassSandbox: true`.
