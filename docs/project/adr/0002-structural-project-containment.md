(adr-structural-project-containment)=

# ADR 0002: Structural project containment

## Status

Accepted. 2026-12-06.

## Context

{ref}`Configuration scopes <config-scopes>` resolve configuration files from
`system`, `user`, and upward-walked `project` directories (`#564`). Unlike
`/etc/vcspull/` or `~/.vcspull.yaml`, a `.vcspull.yaml` in the `project` scope
can arrive inside a repository you just cloned. Because a vcspull entry chooses
its checkout path on disk — either through its workspace-root section or an
entry-level `path:` override — an unchecked `.vcspull.yaml` inside a cloned
checkout could direct `vcspull sync` to clone into `~/.ssh/` or replace an entry
outside that checkout through nearest-wins precedence.

v1.70.0 guarded against that by gating out-of-directory project files behind an
interactive `[y/N/always]` prompt, persisting approved project directories in
`$XDG_STATE_HOME/vcspull/trusted`, and shipping `vcspull trust`,
`--trust-project`, and `VCSPULL_YES=1`. When standard input was not a terminal,
loading an untrusted escaping project file raised
{exc}`~vcspull.exc.VCSPullError` and exited `1`.

Using that mechanism across real workspaces exposed three structural mismatches
(`#600`, `#619`):

- **Threat model mismatch.** Tools such as `mise` require explicit directory
  trust because `mise activate` hooks into shell directory changes (`cd`) and
  evaluates templates, environment variables, and task scripts automatically.
  Declarative tools such as `uv`, by contrast, validate project files by schema
  and confine project configuration to the project workspace without a `trust`
  subcommand, interactive prompt, or external state file. `vcspull` has no shell
  hook and executes no templates or scripts from YAML or JSON; apart from
  Mercurial transport command options (`hg.ssh`, `hg.remote_cmd`), its
  upward-walk hazard is a project file targeting paths or merge identities
  outside its own directory.
- **Unbounded prompts and non-TTY failures.** Listing every escaping destination
  before prompting flooded terminals on large multi-workspace manifests (`#600`),
  and aborting non-interactive runs with exit `1` broke cron jobs, scripts, and
  CI pipelines whenever a working directory happened to sit beneath an escaping
  `.vcspull.yaml`.
- **Hidden mutable state.** Recording trust in `$XDG_STATE_HOME/vcspull/trusted`
  made command behaviour depend on machine-local state outside the configuration
  files themselves, and granting directory trust gave future commits in that
  project standing permission to target arbitrary paths on disk.

## Decision

Upward-walked `project` configurations are governed by structural path
containment rather than interactive or stateful trust.

### Scope boundaries

1. `system` (`/etc/vcspull/*.{yaml,yml,json}`), `user` (the active user
   configuration directory and `~/.vcspull.{yaml,json}`, including symlinked
   dotfiles), and explicit `-f` / `--file` manifests may target any destination
   path on disk.
2. A discovered `project` `.vcspull.{yaml,yml,json}` file is *contained* when
   the file itself is not a symlink escaping its directory, no entry sets
   `hg.ssh` or `hg.remote_cmd`, and every repository checkout, merge identity,
   and worktree destination resolves at or beneath the directory holding that
   file. Destination checks inspect all raw workspace sections, entry-level
   `path:` overrides (both literal and with `~` and environment variables
   expanded), linked `worktrees` `dir` paths, and symlink targets on both sides.
3. Contained `project` files join the scope stack automatically with no prompt
   and no state file.

### Out-of-directory project files

4. A discovered `project` `.vcspull.*` file with one or more destinations
   outside its directory is skipped when resolving the scope stack across
   {ref}`vcspull sync <cli-sync>`, {ref}`vcspull list <cli-list>`,
   {ref}`vcspull status <cli-status>`, {ref}`vcspull search <cli-search>`,
   {ref}`vcspull worktree <cli-worktree>`, `vcspull fmt --all`,
   `vcspull migrate --all`, and writer handle checks. Remaining `system`,
   `user`, and contained `project` files still load, and the command does not
   prompt or fail.
5. In human-readable output, skipping an escaping project file logs one warning
   line naming the skipped file, the directory boundary, `-f FILE`, and user
   configuration (or notes that handles in the skipped file were not checked
   during writer collision checks):

   ```vcspull-output
   skipping ~/work/proj/.vcspull.yaml: project configs cannot target paths outside ~/work/proj (pass -f ~/work/proj/.vcspull.yaml or link it in user config)
   ```

6. Commands emitting `--json` or `--ndjson` on `stdout` suppress configuration
   warnings so machine-readable streams stay valid JSON.
7. Single-file commands ({ref}`vcspull add <cli-add>`,
   {ref}`vcspull discover <cli-discover>`, {ref}`vcspull fmt <cli-fmt>`,
   {ref}`vcspull migrate <cli-migrate>`) refuse to process or modify an existing
   escaping project file (or write out-of-directory entries into an existing
   project file) unless `-f FILE` names it explicitly.

### Diagnostics and overrides

8. {ref}`vcspull config ls <cli-config>` keeps skipped project files visible in
   place as `(outside directory, skipped)` with a one-line explanation at the
   bottom of the report.
9. `--no-project` and `VCSPULL_NO_PROJECT=1` remain available to skip upward
   project discovery altogether.
10. Multi-directory workspace manifests that intentionally sync checkouts across
    unrelated paths belong in `~/.vcspull.yaml`, `~/.config/vcspull/*.yaml`
    (including symlinks to a versioned manifest), or an explicit
    `vcspull sync --file path/to/repos.yaml` invocation.

### Removed surfaces

11. `vcspull trust`, `--trust-project`, `VCSPULL_YES`,
    `$XDG_STATE_HOME/vcspull/trusted`, and
    `vcspull.config.ensure_config_trusted` are removed.
    {func}`vcspull.config.project_config_contained` replaces
    `ensure_config_trusted` as the containment check for configuration writers.

## Options considered

### Structural project containment (chosen)

Project files manage checkouts inside their own directory tree without ceremony,
and personal or machine-wide manifests manage checkouts anywhere on disk from
`user`, `system`, or `-f` scope. Nothing prompts, nothing blocks non-TTY
callers, and behaviour is a pure function of the files on disk and command-line
flags.

The trade-off is that an upward-walked `.vcspull.yaml` inside `~/work/meta`
cannot sync `~/other/repo` unless invoked with `--file ~/work/meta/.vcspull.yaml`
or linked into `~/.config/vcspull/`: cross-directory workspace manifests
describe user layout rather than a single self-contained project checkout.

### Interactive trust prompt and state file with bounded previews

Keeping `vcspull trust` and `$XDG_STATE_HOME/vcspull/trusted` while truncating
the destination list in the prompt was prototyped for `#600`. Rejected:

- Truncating the prompt hides most of the destinations the user is being asked
  to authorize while preserving the stateful prompt machinery.
- Non-TTY runs inside a directory with an untrusted project file still fail with
  exit `1`, breaking automation even when the user only wanted their
  `~/.vcspull.yaml` entries.
- Approving a directory grants standing permission to future edits of
  `.vcspull.yaml` in that directory.

### Unconditional loading of all project files

Loading every ancestor `.vcspull.*` file regardless of destination paths.
Rejected:

- A `.vcspull.yaml` inside an untrusted checkout could write into `~/.ssh/` or
  repoint a user checkout outside the project directory on the next
  `vcspull sync`.

## Consequences

- Contained project `.vcspull.*` files work identically to v1.70.0–v1.73.0:
  zero prompts, zero flags, and automatic upward discovery.
- Escaping project `.vcspull.*` files no longer prompt or abort non-TTY runs;
  they are skipped with a one-line warning (or shown as skipped in
  `vcspull config ls`) unless passed via `-f`.
- Existing scripts passing `vcspull trust`, `--trust-project`, or `VCSPULL_YES`
  must switch to `--file FILE` or link the manifest under `~/.config/vcspull/`;
  `vcspull trust` and `--trust-project` now exit `2` as unrecognized arguments,
  and `$XDG_STATE_HOME/vcspull/trusted` is no longer read or written.

## References

- [#619](https://github.com/vcs-python/vcspull/issues/619): Replace
  `vcspull trust` with structural project containment
- [#600](https://github.com/vcs-python/vcspull/issues/600): Symlinked
  `~/.vcspull.yaml` triggers unbounded project trust prompt
- [#564](https://github.com/vcs-python/vcspull/issues/564): Configuration
  scopes (`system`, `user`, `project`)
- [#592](https://github.com/vcs-python/vcspull/issues/592): Configuration and
  CLI roadmap
- {ref}`config-scopes`: scope precedence, merging, and containment
- {ref}`cli-config`: `vcspull config ls` diagnostics
