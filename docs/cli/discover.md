(cli-discover)=

# vcspull discover

The `vcspull discover` command scans directories for existing
[Git](https://git-scm.com/) repositories and adds them to your vcspull
{ref}`configuration <configuration>`. This is ideal for importing existing
workspaces or migrating from other tools.

```{image} ../_static/demos/asciinema/vcspull-discover.gif
:alt: vcspull discover scanning a directory tree for repositories
:width: 100%
:loading: lazy
```

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: discover
```

## Basic usage

Suppose your `~/.vcspull.yaml` lists nothing in `~/code/` yet:

```yaml
~/study/python/:
  flask:
    repo: git+https://github.com/pallets/flask.git
```

Scan a directory for Git repositories:

```vcspull-console
$ vcspull discover ~/code

Found 2 new repositories to import:
  + libvcs (git+https://github.com/vcs-python/libvcs.git) → ~/code/libvcs
  + vcspull (git+https://github.com/vcs-python/vcspull.git) → ~/code/vcspull

Import these repositories? [y/N]: y
+ Importing 'libvcs' (git+https://github.com/vcs-python/libvcs.git) under '~/code/'.
+ Importing 'vcspull' (git+https://github.com/vcs-python/vcspull.git) under '~/code/'.
✓ Successfully updated ~/.vcspull.yaml.
```

`vcspull discover` lists every newly found repository and asks once (`Import
these repositories? [y/N]:`) before writing the batch. When a matching workspace
section already exists, vcspull merges the new entries into it so previously
tracked repositories stay intact. Pass `--no-merge` to leave duplicate workspace
root sections untouched and log a warning instead.

## Recursive scanning

Search nested directories with `--recursive` (`-r`):

```console
$ vcspull discover ~/code --recursive
```

This scans all subdirectories for Git repositories, such as workspaces grouped
by language (`~/code/python/`, `~/code/rust/`) or organization. Each repository
goes under the directory that holds it: `~/code/python/flask` is added as
`flask` under `~/code/python/`.

## Unattended mode

Without a terminal to ask at, as in a script or with
`yes | vcspull discover ~/code`, `vcspull discover` writes nothing and exits 1.
Skip the confirmation prompt and import every discovered repository with `--yes`
(`-y`):

```vcspull-console
$ vcspull discover ~/code --recursive --yes

Found 2 new repositories to import:
  + libvcs (git+https://github.com/vcs-python/libvcs.git) → ~/code/libvcs
  + vcspull (git+https://github.com/vcs-python/vcspull.git) → ~/code/vcspull
+ Importing 'libvcs' (git+https://github.com/vcs-python/libvcs.git) under '~/code/'.
+ Importing 'vcspull' (git+https://github.com/vcs-python/vcspull.git) under '~/code/'.
✓ Successfully updated ~/.vcspull.yaml.
```

## Dry run mode

Preview discovered entries without modifying your configuration file using
`--dry-run` (`-n`):

```console
$ vcspull discover ~/code --dry-run
```

Output shows:

```vcspull-output

Found 2 new repositories to preview:
  + libvcs (git+https://github.com/vcs-python/libvcs.git) → ~/code/libvcs
  + vcspull (git+https://github.com/vcs-python/vcspull.git) → ~/code/vcspull

→ Dry run complete. No changes made to ~/.vcspull.yaml.
```

Combine with `--recursive` to preview large scans:

```console
$ vcspull discover ~/ --recursive --dry-run
```

## Recording revisions, clone depth, and worktrees

Record a fixed branch, tag, or commit under `working_copy.rev` for every
discovered repository with `--pin`:

```console
$ vcspull discover ~/code --pin main --yes
```

Shallow clones on disk are detected per repository and recorded automatically.
Force `git.depth: 1` for every discovered repository with `--shallow`, or record
an explicit `git.depth: N` (overriding `--shallow`) with `--depth`:

```console
$ vcspull discover ~/code --shallow --yes
```

```console
$ vcspull discover ~/code --depth 50 --yes
```

Linked [Git worktrees](https://git-scm.com/docs/git-worktree) (directories whose
`.git` file points into `/worktrees/`) are skipped by default so linked
checkouts are not duplicated as standalone repositories. Include them with
`--include-worktrees`:

```console
$ vcspull discover ~/code --recursive --include-worktrees --dry-run
```

## Workspace root override

Force all discovered repositories to use a specific workspace root with
`--workspace` (`-w` / `--workspace-root`):

```console
$ vcspull discover ~/company/projects --workspace ~/work/ --yes
```

By default, the workspace root is the directory that holds each checkout.
Override it when consolidating checkouts or standardizing workspace labels:

```console
$ vcspull discover ~ --recursive --workspace ~/code/ --yes
```

## Choosing configuration files

Specify a target configuration file with `--file` (`-f`):

```console
$ vcspull discover ~/company \
    --recursive \
    --file ~/company/.vcspull.yaml
```

Without `--file`, `discover` writes to your home file, such as `~/.vcspull.yaml`. If you
have none, see {ref}`config-scopes-writing` for the file it edits or creates. Project
containment ({ref}`config-scopes`) applies to
`./.vcspull.yaml`: scanning or writing destinations outside the current
directory, or modifying an existing escaping `.vcspull.yaml`, requires `--file`
(`-f`) such as `--file ~/.vcspull.yaml`.

## Repository detection

`vcspull discover` identifies Git checkouts by looking for `.git` directories
(and `.git` worktree files when `--include-worktrees` is set). For each checkout
not already present in the target configuration:

1. The directory name becomes the repository name.
2. The `origin` remote URL is read with `git config --get remote.origin.url`.
3. Clone depth is detected from the checkout unless overridden with `--shallow`
   or `--depth`.
4. You confirm importing the batch once unless `--yes` or `--dry-run` is set.

### Repositories without remotes

Repositories without an `origin` remote are logged as a warning and skipped:

```vcspull-console
$ vcspull discover ~/code
Could not determine remote URL for git repository at ~/code/local-project. Skipping.
! No git repositories found in ~/code. Nothing to import.
```

Add local-only repositories manually with {ref}`vcspull add <cli-add>` and
`--url` when needed.

## Examples

Scan current directory:

```console
$ vcspull discover .
```

Scan recursively with confirmation:

```console
$ vcspull discover ~/code --recursive
```

Bulk import without prompts:

```console
$ vcspull discover ~/code --recursive --yes
```

Preview a large scan:

```console
$ vcspull discover ~/code --recursive --dry-run
```

Scan with custom workspace:

```console
$ vcspull discover /tmp/checkouts --workspace-root ~/code/ --yes
```

Scan to specific config:

```console
$ vcspull discover ~/company/repos \
    --recursive \
    --yes \
    --file ~/company/.vcspull.yaml
```

## After discovering repositories

After discovering repositories, consider:

1. Running {ref}`vcspull fmt <cli-fmt>` with `--write` to normalize and sort
   your configuration.
2. Running {ref}`vcspull list <cli-list>` with `--tree` to verify the workspace
   organization.
3. Running {ref}`vcspull status <cli-status>` to confirm all repositories are
   tracked.

## Handling existing entries

Repositories already present under the target workspace root are reported and
skipped automatically rather than overwritten:

```vcspull-output
! Found 1 existing repository in configuration:
  • flask (git+https://github.com/pallets/flask.git) at ~/code/flask in ~/.vcspull.yaml
✓ All found repositories already exist in the configuration. Nothing to do.
```

When more than five existing entries match, `vcspull discover` prints a single
summary count instead of listing each entry.

`vcspull discover` also skips checkouts whose destination matches an existing
repository entry under a custom key or `path:` override in any of your files, with or
without an {ref}`alias <config-aliases>`. If a stronger file has the same entry with
another URL, `vcspull discover` adds the checkout and warns that the new entry has no
effect here. If an unconfigured directory's name collides
with an `alias` in your user, system, or explicit configuration, `vcspull
discover` logs a warning and skips it rather than creating a shared handle;
when only a project `.vcspull.*` file holds that alias, it warns and adds the
repository.

## Pinned entries

Repositories pinned for the `discover` operation are silently skipped during
scanning. For example, given this configuration:

```yaml
~/code/:
  internal-fork:
    repo: "git+git@github.com:myorg/internal-fork.git"
    pin:
      discover: true
    pin_reason: "pinned to company fork — update manually"
```

When `vcspull discover` encounters `internal-fork` on disk, it groups it with
existing entries and does not prompt for it. A debug-level log message is
emitted, so pass `--log-level debug` to see which entries were skipped due to
pins:

```console
$ vcspull --log-level debug discover ~/code \
    --recursive
```

Both `pin: true` (global) and `pin.discover: true`
(per-operation) block discovery. See {ref}`config-pin` for full pin
configuration.

## Migration from `vcspull import --scan`

If you previously used {ref}`vcspull import <cli-import>` with `--scan`:

```diff
- $ vcspull import --scan ~/code --recursive -c ~/.vcspull.yaml --yes
+ $ vcspull discover ~/code --recursive --file ~/.vcspull.yaml --yes
```

Changes:
- Command: `import --scan` → `discover`
- Config flag: `-c` → `-f`
- `--scan` flag removed (discover always scans)
- Same functionality otherwise

## Use cases

**Initial workspace setup:**

Discover all repositories:

```console
$ vcspull discover ~/code --recursive --yes
```

Then format and sort the configuration:

```console
$ vcspull fmt --write
```

**Migrate from another tool:**

Preview what would be discovered:

```console
$ vcspull discover ~/projects --recursive --dry-run
```

Then apply the changes:

```console
$ vcspull discover ~/projects --recursive --yes
```

**Add company repos to separate config:**

```console
$ vcspull discover ~/company \
    --recursive \
    --file ~/company/.vcspull.yaml \
    --workspace ~/work/ \
    --yes
```

**Audit untracked repositories on disk:**

```console
$ vcspull discover ~/code --recursive --dry-run | grep '  + '
```
