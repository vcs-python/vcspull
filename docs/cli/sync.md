(cli-sync)=

(vcspull-sync)=

# vcspull sync

`vcspull sync` clones missing repositories and updates existing checkouts
defined in your vcspull {ref}`configuration <configuration>`.

```{image} ../_static/demos/asciinema/vcspull-sync.gif
:alt: vcspull sync updating three repositories at once
:width: 100%
:loading: lazy
```

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: sync
```

## Parallel synchronization

When more than one repository matches, `vcspull sync` updates them concurrently
using a bounded worker pool (`min(8, (os.cpu_count() or 4) * 2)` workers by
default). Most workspaces need no extra flags. When a single repository
matches, `vcspull sync` runs sequentially automatically.

Tune the worker count for a slow network or a rate-limited forge with `--jobs`
(`-j`) or `VCSPULL_JOBS`:

```console
$ vcspull sync --jobs 4 --all
```

Pass `--jobs 1` when you want repositories updated one at a time in
configuration order:

```console
$ vcspull sync --jobs 1 --all
```

### Live terminal output and progress panels

On an interactive terminal, parallel runs render a `[done/total] · elapsed`
header above one row per active worker, ordered by start time, while completed
results, errors, recovery hints, and worktree updates scroll above the footer.
Parallel runs emit human lines, `--json`, and `--ndjson` events in completion
order rather than configuration order.

When running sequentially (`--jobs 1` or a single matched repository), a
rolling panel above the spinner shows the last three streamed subprocess lines
and collapses when the repository finishes. Adjust the sequential panel height
with `--panel-lines` (`VCSPULL_PROGRESS_LINES`):

```console
$ vcspull sync --jobs 1 --panel-lines 5 --all
```

Pass `--panel-lines 0` (`VCSPULL_PROGRESS_LINES=0`) to stream plain lines
without a collapsible panel in sequential mode and to hide inline per-row
progress snippets in parallel mode; `-1` makes the sequential panel unbounded.

When stdout is piped or redirected (for example in CI logs), `vcspull sync`
prints whole lines and no cursor escapes: `Syncing <name>` when a repository
starts, each line of Git's progress once, as it ended up, and
`... still syncing <name>` every 30 seconds until it finishes. With `--json` or
`--ndjson`, only JSON goes to stdout, and log lines go to stderr. Warnings and
errors always go to stderr, so `vcspull sync --all > /dev/null` prints only what went
wrong.

## Timeouts, interruption, and debug logs

`--timeout` (`VCSPULL_SYNC_TIMEOUT_SECONDS`, default `10` seconds) bounds each
main checkout and each included worktree separately. In parallel runs, each
worker starts its own independent per-repository timer only when that
repository begins executing. While it clones a repository for the first time, the limit
starts again with each output, so a large repository may take longer. When a
repository exceeds the deadline, vcspull stops that worker's process group, records a
timeout, and continues with the rest of the batch; at the end of the run, vcspull prints a targeted
`vcspull sync --timeout …` rerun command for any timed-out repositories:

```console
$ vcspull sync --timeout 60 --all
```

An included worktree timeout skips the remaining worktrees for that repository.
CLI synchronization requires POSIX process groups; termination covers
descendants that remain in the owned process group (detached hook daemons and
uninterruptible kernel I/O sit outside that scope).

Pressing Ctrl-C (`SIGINT`) stops all active worker process groups, prints a partial
summary, and re-raises `SIGINT` on POSIX (`WIFSIGNALED`, exit status `130`) so shell
chains (`vcspull sync --all && next-cmd`) halt cleanly. That takes a moment, up to
five seconds if a VCS command does not react. `SIGTERM`, `SIGHUP`, and `SIGQUIT`
(Ctrl-\\) do the same, and the exit status names the signal.

A stopped update can leave partially changed files; its `update_state` remains
`unknown` unless the worker returned a complete native result. Retained
preservation material is inspected with a five-second deadline and stays
available until released through libvcs.

(cli-sync-ssh)=

### SSH keys and new servers

vcspull runs Git, Mercurial, and Subversion without your terminal, so SSH can't ask there
for a passphrase or whether to trust a server. The repository fails at once, and vcspull
says what to do. If you have set up a program such as `ssh-askpass`, SSH opens its window
instead.

If your key has a passphrase, load it into the SSH agent before you sync:

```console
$ ssh-add
```

Connect to a new server once, and compare the fingerprint that SSH shows with the one
that the server's owner publishes. SSH remembers your answer:

```console
$ git ls-remote git@github.com:pallets/flask.git HEAD
```

### Debug logs and verbosity

Every live `vcspull sync` run writes a full `DEBUG`-level trace to
`$TMPDIR/vcspull/debug-<timestamp>-<pid>.log` automatically, regardless of
terminal verbosity. On a clean run the path stays silent; when any repository
fails, times out, or is interrupted, vcspull prints `→ Full debug log: <path>`
below the summary. A run that writes nothing to the log leaves no file.

Choose an explicit path with `--log-file`, or disable file logging with
`--no-log-file`:

```console
$ vcspull sync --log-file ./sync-debug.log --all
```

```console
$ vcspull sync --no-log-file --all
```

Terminal verbosity defaults to `WARNING` on `libvcs`. Pass `-v` (`--verbose`)
to surface `libvcs` `INFO` lines (and inline `--dry-run` details), or `-vv` for
full `DEBUG` output and multi-line `--dry-run` details (`url`, `ahead/behind`,
and `error`).

## Filtering repos

Running `vcspull sync` with no patterns and without `--all` or `--group` syncs
nothing and prints the help text. Select repositories explicitly with `--all`
(`-a`), `--group`, or one or more `fnmatch(3)` patterns (`--all` cannot be
combined with positional patterns).

### Sync all repos

Synchronize every configured repository with `--all` (`-a`):

```console
$ vcspull sync --all
```

With this `~/.vcspull.yaml`, each line says what changed: `cloned`,
`up to date`, or the old and the new commit. A line prints when its repository
finishes, so yours can come in another order:

```yaml
~/code/:
  flask:
    repo: git+https://github.com/pallets/flask.git
  django:
    repo: git+https://github.com/django/django.git
  requests:
    repo: git+https://github.com/psf/requests.git
~/study/ai/:
  tiktoken:
    repo: git+https://github.com/openai/tiktoken.git
```

```vcspull-console
$ vcspull sync --all
✓ Synced flask → ~/code/flask (up to date)
✓ Synced django → ~/code/django (4750ec3b → 192ddc0f)
✓ Synced requests → ~/code/requests (up to date)
✓ Synced tiktoken → ~/study/ai/tiktoken (cloned)

Summary: 4 repos, 4 synced, 0 failed
```

A quoted `'*'` pattern matches every repository name as well, though in
`--dry-run` mode explicit patterns also display unchanged (`✓`) rows (see
[Dry run mode](#dry-run-mode)):

```console
$ vcspull sync '*'
```

### Groups

Sync every entry in a {ref}`repository group <config-groups>` with `--group`:

```console
$ vcspull sync --group web
```

Patterns select within the group:

```console
$ vcspull sync --group web 'd*'
```

A group that no entry is in stops the command with exit status 1, with or
without `--exit-on-error`. If an entry is in the group only on another machine,
because of {ref}`its conditions <config-conditions-scopes>`, the command selects
nothing here and exits with 0.

### Entries for other machines

An entry whose {ref}`condition <config-conditions>` does not match this machine
is skipped with the reason, whichever way you select it. The summary counts it.

### Name, path, and URL patterns

Patterns starting with `./`, `../`, `/`, `~`, or `$HOME` match checkout directory
paths (both parent workspace directories and full repository paths), and `.` is the
current directory. All other patterns match repository names and
{ref}`aliases <config-aliases>`, and those starting with `http`, `git`, `svn`, or `hg`
match VCS URLs too:

```console
$ vcspull sync 'django-*'
```

```console
$ vcspull sync 'django-anymail' 'django-guardian'
```

```console
$ vcspull sync '~/code/*'
```

```console
$ vcspull sync 'git+*github.com*'
```

## Configuration file selection and scopes

Without `-f`/`--file`, `vcspull sync` merges the {ref}`configuration scope
stack <config-scopes>` from weakest to strongest: system (`/etc/vcspull/`),
user config directory (`$VCSPULL_CONFIGDIR` or `$XDG_CONFIG_HOME/vcspull/`),
home dotfile (`~/.vcspull.yaml`, `.yml`, or `.json`), and ancestor project
configs (`.vcspull.{yaml,yml,json}` up to `$HOME` or `VCSPULL_CEILING_PATHS`).

Replace the entire scope stack with a single file via `-f`/`--file`:

```console
$ vcspull sync --file ~/projects/.vcspull.yaml --all
```

Ignore ancestor project configs for one run with `--no-project`
(`VCSPULL_NO_PROJECT=1`):

```console
$ vcspull sync --no-project --all
```

## Workspace filtering

Filter repositories by workspace root with `-w`, `--workspace`, or
`--workspace-root`:

```console
$ vcspull sync --workspace ~/code/ --all
```

```console
$ vcspull sync --workspace-root ~/code/ --all
```

The filter narrows a selection, so it needs `--all`, `--group`, or a pattern.
Without one of them, `sync` names what is missing and exits 2. If no workspace root
matches, `sync` lists the ones you have and exits 1.

## Including worktrees

Synchronize configured Git worktrees alongside each repository's main checkout
with `--include-worktrees` (see {ref}`cli-worktree-sync` for standalone
worktree commands):

```console
$ vcspull sync --include-worktrees --all
```

Within each repository, its main checkout updates first and its configured
worktrees run sequentially afterward while other repositories continue
updating concurrently across worker slots. Worktree counts appear in the final
summary (`worktrees: N created, M updated, K failed`).

## Error handling

### Repos not found in config

When a pattern matches no configured repository, vcspull reports an unmatched
term and still synchronizes any patterns that did match:

```vcspull-console
$ vcspull sync non_existent_repo
✗ No repo found in config(s) for "non_existent_repo"

Summary: 0 repos, 0 synced, 0 failed, 1 unmatched
```

Without `--exit-on-error`, unmatched terms leave the exit status at `0`; with
`--exit-on-error` (`-x`), any unmatched term exits with status `1` after
matched repositories finish.

### Stopping on errors (`--exit-on-error`)

By default, `vcspull sync` continues syncing remaining repositories when one
fails or times out, reporting all failures in the summary and exiting `0`.

Pass `--exit-on-error` (`-x`) to fail the run with exit status `1`:

```console
$ vcspull sync --exit-on-error grako django
```

- With `--jobs 1`, `vcspull sync` stops immediately after the failing
  repository.
- In parallel mode (`--jobs > 1`), `vcspull sync` stops dispatching queued
  repositories and skips post-failure `--include-worktrees` updates, waits for
  already in-flight workers to finish cleanly rather than interrupting healthy
  checkouts mid-write, and then exits `1`.

Inspect full failure tracebacks on the terminal with `--log-level DEBUG`:

```console
$ vcspull --log-level DEBUG sync --exit-on-error grako django
```

## Dry run mode

Preview planned clones and updates without modifying checkouts using
`--dry-run` (`-n`):

```vcspull-console
$ vcspull sync --dry-run --all
Plan: 1 to clone (+), 1 to update (~), 1 unchanged (✓), 1 blocked (⚠), 0 errors (✗)

~/code/
  ⚠ requests  ~/code/requests  working tree has local changes
  ~ django    ~/code/django  behind by 1

~/study/ai/
  + tiktoken  ~/study/ai/tiktoken  missing
Tip: run without --dry-run to apply. Use --show-unchanged to include ✓ rows.
Compared with the last fetch. Use --fetch to ask the remotes first.
```

The plan compares with the last fetch. Add `--fetch` to ask each remote first, so
that it says what `sync` will do now. For Subversion, the plan can't tell whether the
server has newer revisions.

`--timeout` counts for a dry run too, and with `--fetch` so does `--jobs`. Without
`--timeout`, reading a checkout may take 60 seconds, as in {ref}`cli-status`. A
repository that does not answer in time, or can't be read, is an error in the plan, and
the others are still planned.

`--dry-run --all` hides unchanged (`✓`) repositories so large workspaces show
only pending work. Passing explicit repository patterns (such as
`vcspull sync --dry-run 'django-*'`) includes unchanged rows automatically, and
so does `--group`, with or without `--all`. Combine `--all` with
`--show-unchanged` when you want every repository listed:

```console
$ vcspull sync --dry-run --all --show-unchanged
```

When the configured URL or `remotes:` differ from the checkout, the plan is an
update that names each remote `sync` will write:

```vcspull-console
$ vcspull sync --dry-run flask
Plan: 0 to clone (+), 1 to update (~), 0 unchanged (✓), 0 blocked (⚠), 0 errors (✗)

~/code/
  ~ flask  ~/code/flask  change origin from https://github.com/mitsuhiko/flask.git to https://github.com/pallets/flask.git
Tip: run without --dry-run to apply.
Compared with the last fetch. Use --fetch to ask the remotes first.
```

Additional `--dry-run` plan options:

- `--fetch`: fetch remote tracking refs before computing ahead/behind counts. For
  Mercurial, ask `hg incoming` and `hg outgoing`, which leaves the checkout as it is.
  A checkout whose remote URL is about to change is not fetched. SSH can't ask on
  your terminal here either ({ref}`cli-sync-ssh`).
- `--offline`: skip all network queries while planning (overrides `--fetch`).
  Only a dry run can be offline; without `--dry-run` it is an error.
- `--summary-only`: print only the `Plan:` summary line.
- `--long`: show extended `url`, `ahead/behind`, and `error` lines beneath each
  planned entry (also enabled by `-vv`).
- `--relative-paths`: render checkout paths relative to their workspace root.
- `--include-worktrees`: append planned worktree actions beneath each
  repository.

```console
$ vcspull sync --dry-run --fetch --long --relative-paths --all
```

## Checkout policy

Configure the main checkout independently of clone options:

```yaml
~/code/:
  project:
    repo: git+https://example.com/project.git
    working_copy:
      branch: main
      sync:
        drift: follow
        dirty: preserve
```

`follow` resolves the configured target; `keep` and `warn` leave an existing
checkout in place. The default dirty policy is `abort`. Git preservation
retains staged, unstaged, and untracked changes in an owned stash and restores
them after updating. Conflicts retain a recovery token instead of discarding
local state. Keep other editors and VCS writers out of the checkout during
sync.

While `sync` works, Git keeps a copy of the changes in `git stash list`, as `libvcs:` and
an ID. `sync` deletes the copy once the changes are back. If restoring them fails or
conflicts, the copy stays and `sync` prints the ID. Drop the entry with `git stash drop`
once you no longer need it.

A configured `dirty: discard` requires explicit `--yes` authorization on each
call:

```console
$ vcspull sync project --yes
```

`--yes` authorizes an existing `dirty: discard` policy; it does not enable
discard for other entries. If changes could not be restored, `sync` prints the
retained recovery location. That recovery token stays available until explicitly
released through libvcs; a failed operation never deletes it.

### Checkouts that sync leaves alone

Whatever the policy, `sync` stops at a checkout that is in the middle of a merge,
rebase, or cherry-pick, and at one with another checkout inside it. The error names
it, and `--dry-run` lists such a checkout as blocked:

```vcspull-console
$ vcspull sync --dry-run flask
Plan: 0 to clone (+), 0 to update (~), 0 unchanged (✓), 1 blocked (⚠), 0 errors (✗)

~/code/
  ⚠ flask  ~/code/flask  has another checkout inside: trees/fix-cache
Tip: run without --dry-run to apply.
Compared with the last fetch. Use --fetch to ask the remotes first.
```

Submodules are fine, and so is a checkout in a folder that Git ignores, such as a
worktree in `.claude/worktrees/` or a dependency in `build/`. To sync around the
worktree above, let Git ignore its folder:

```console
$ echo "/trees/" >> ~/code/flask/.git/info/exclude
```

`sync` still stops if the new version has a file in the place of the inner checkout,
and if `dirty: discard` would discard local changes, because Git could then delete
the ignored folder. It also stops at any checkout inside a Mercurial or Subversion one.

### Submodules

`sync` clones and updates submodules too. It leaves out one without a URL in
`.gitmodules`, and its folder stays empty.

If a submodule can't be downloaded, `sync` still updates the repository and its
other submodules. It reports the repository as failed and tries again next time.

## JSON and NDJSON output

`--json` buffers events into a single JSON array written on completion;
`--ndjson` flushes one JSON object per line as each repository finishes (and
takes precedence if both flags are passed). Parallel runs emit repository
events in completion order.

### Live sync events

```console
$ vcspull sync --json --all
```

```console
$ vcspull sync --ndjson --all
```

Live runs emit one `"reason": "sync"` object per repository (`"status"` is
`"synced"`, `"error"`, `"timed_out"`, or `"interrupted"`, accompanied by
`"name"`, `"alias"`, `"path"`, `"workspace_root"`, `"update_state"`,
`"preservation_state"`, `"recovery"`, `"conflicts"`, `"errors"`, and optional
`"retained_recoveries"`, `"duration_ms"`, or `"details"`). A synced repository also
has the `"revision"` that is now checked out and the `"previous_revision"`, which is
`null` after a clone. If the sync changed a remote URL or discarded local changes, that
is in `"changes"`. Then come optional
`"reason": "worktree"` objects (see {ref}`cli-worktree`) when `--include-worktrees` is
active, and a closing `"reason": "summary"` object (`"total"`, `"synced"`, `"previewed"`,
`"failed"`, `"timed_out"`, `"unmatched"`, `"skipped"`, plus `"interrupted"` and
`"worktree_*"` counts when non-zero; `"timed_out"` is left out when there was
nothing to sync).

When the {ref}`condition <config-conditions>` of an entry does not match, its
object has the status `"skipped"` and a `"skip_reason"`. It has `"name"`,
`"alias"`, `"path"`, and `"workspace_root"`, and none of the other fields.

A run that synced one repository prints:

```json
[
  {
    "reason": "sync",
    "name": "flask",
    "alias": null,
    "path": "~/code/flask",
    "workspace_root": "~/code/",
    "update_state": "not-started",
    "preservation_state": "not-needed",
    "recovery": null,
    "conflicts": [],
    "errors": [],
    "status": "synced",
    "previous_revision": "3b8a1f2c9d0e4b5a6c7d8e9f0a1b2c3d4e5f6a7b",
    "revision": "3b8a1f2c9d0e4b5a6c7d8e9f0a1b2c3d4e5f6a7b"
  },
  {
    "reason": "summary",
    "total": 1,
    "synced": 1,
    "previewed": 0,
    "failed": 0,
    "timed_out": 0,
    "unmatched": 0,
    "skipped": 0
  }
]
```

### Dry-run plan events

With `--dry-run`, `--json` and `--ndjson` emit `"type": "operation"` entries
followed by a `"type": "summary"` object (`--all` omits `"unchanged"` entries
unless `--show-unchanged` is passed, whereas explicit patterns and `--group`
include them). An entry for {ref}`another machine <config-conditions>` has the
action `"skipped"` and its reason in `detail`:

```console
$ vcspull sync --dry-run --json --all
```

```json
[
  {
    "format_version": "1",
    "type": "operation",
    "name": "tiktoken",
    "alias": null,
    "path": "~/study/ai/tiktoken",
    "workspace_root": "~/study/ai/",
    "action": "clone",
    "detail": "missing",
    "url": "git+https://github.com/openai/tiktoken.git"
  },
  {
    "format_version": "1",
    "type": "summary",
    "clone": 1,
    "update": 0,
    "unchanged": 1,
    "blocked": 0,
    "errors": 0,
    "skipped": 0,
    "unmatched": 0,
    "total": 2,
    "duration_ms": 8
  }
]
```

```console
$ vcspull sync --dry-run --ndjson --all
```

```vcspull-output
{"format_version": "1", "type": "operation", "name": "tiktoken", "alias": null, "path": "~/study/ai/tiktoken", "workspace_root": "~/study/ai/", "action": "clone", "detail": "missing", "url": "git+https://github.com/openai/tiktoken.git"}
{"format_version": "1", "type": "summary", "clone": 1, "update": 0, "unchanged": 1, "blocked": 0, "errors": 0, "skipped": 0, "unmatched": 0, "total": 2, "duration_ms": 7}
```

## Color output

Control colored output with `--color`:

- `--color auto` (default): use colors when outputting to a terminal.
- `--color always`: keep ANSI colors even when piped.
- `--color never`: disable ANSI colors and disable the live status indicator
  (suppressing TTY spinners and non-TTY `Syncing` / heartbeat lines).

Setting [`NO_COLOR`](https://no-color.org/) strips ANSI colors under
`--color auto` while keeping the interactive terminal progress indicator active.
