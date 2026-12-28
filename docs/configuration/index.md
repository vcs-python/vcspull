(configuration)=

# Configuration

Configuration maps workspace roots to repository entries. A workspace root is
where repositories live on disk, and each entry tells vcspull which VCS URL to
clone or update when you run {ref}`vcspull sync <cli-sync>`.

Most users can start with one `~/.vcspull.yaml` file:

```yaml
~/code/:
  flask:
    repo: git+https://github.com/pallets/flask.git
```

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Configuration scopes
:link: scopes
:link-type: doc
Where vcspull looks, in what order, and how project configs stay contained.
:::

:::{grid-item-card} Repository aliases
:link: aliases
:link-type: doc
Give repeated directory names like `docs` a distinct command-line handle.
:::

:::{grid-item-card} Repository groups
:link: groups
:link-type: doc
Name a set of repositories and select it from the command line.
:::

:::{grid-item-card} Per-machine conditions
:link: conditions
:link-type: doc
Share one file and let each machine sync the repositories meant for it.
:::

:::{grid-item-card} Config Generation
:link: generation
:link-type: doc
Import repos from forges and generate config automatically.
:::

::::

## URL Format

Repo type and address is [RFC3986](https://datatracker.ietf.org/doc/html/rfc3986) style URLs.
You may recognize this from [pip](https://pip.pypa.io/en/stable/)'s
[VCS URL] format.

[vcs url]: https://pip.pypa.io/en/latest/topics/vcs-support/

## Config locations

vcspull resolves configuration from four locations across three scopes
(`system`, `user`, and `project`, weakest to strongest):

1. **System directory**: `/etc/vcspull/*.{yaml,yml,json}`
2. **User directory**: `$VCSPULL_CONFIGDIR` if set, else the [XDG] directory
   `$XDG_CONFIG_HOME/vcspull/`, else `~/.config/vcspull/`, else `~/.vcspull/` —
   the first directory that exists (`*.{yaml,yml,json}`):

   ```console
   $ echo $XDG_CONFIG_HOME
   ```

3. **Home dotfile**: one of `~/.vcspull.yaml`, `~/.vcspull.yml`, and
   `~/.vcspull.json`. More than one is an error
4. **Project files**: `.vcspull.{yaml,yml,json}` in the working directory and
   its ancestors up to `$HOME` (or `VCSPULL_CEILING_PATHS`)

Pass `--file ./path/to/file.yaml` to any CLI subcommand (such as
{ref}`vcspull sync <cli-sync>`) to replace the entire scope stack with a single
explicit file. vcspull expands a leading `~` and variables such as
`$XDG_CONFIG_HOME` in that path. See {ref}`config-scopes` for precedence rules,
how overlapping entries merge, and how project configs are confined to their own
directory.

[xdg]: https://standards.freedesktop.org/basedir-spec/basedir-spec-latest.html

## Schema

Editors can complete configuration fields and catch invalid options using
[the published JSON Schema](https://vcspull.git-pull.com/_static/schemas/vcspull.schema.json).
Add its directive at the top of your YAML file:

```yaml
# yaml-language-server: $schema=https://vcspull.git-pull.com/_static/schemas/vcspull.schema.json
~/code/:
  flask:
    repo: git+https://github.com/pallets/flask.git
    git:
      filter: blob:none
```

The loader validates settings independently before sync starts.

(config-comments)=

## Comments

Commands that save a YAML file, such as {ref}`cli-add` or `vcspull fmt --write`, keep its
comments. A comment moves with the entry or the setting that it stands above or beside:

```yaml
# yaml-language-server: $schema=https://vcspull.git-pull.com/_static/schemas/vcspull.schema.json
# These comments stay at the top, because a blank line follows them.

~/code/:
  # This one stays above flask.
  flask: git+https://github.com/pallets/flask.git  # And this one beside it.
  # click: git+https://github.com/pallets/click.git
```

An entry that you turn into a comment stays in its workspace root if you indent it like
the others. A comment on an entry that a command removes is deleted with it, and a
warning quotes it.

Write each repository name and setting once. When a file repeats a key, vcspull
uses the last value and prints a warning that names the file and the key. A
command that rewrites the file, such as {ref}`vcspull fmt <cli-fmt>` `--write`,
prints the same warning first, because saving deletes the earlier values. A
workspace root that a YAML file repeats is merged instead.

Integer configuration fields use the exact JSON integer range through
`9007199254740991`. Native Git filter strings retain the full uint64 range;
for example, `filter: "tree:18446744073709551615"`.

### Examples

````{tab} Simple

```{literalinclude} ../../examples/remotes.yaml
:language: yaml

```

To pull _kaptan_:

```console
$ vcspull sync kaptan
```

````

````{tab} Aliases

```{literalinclude} ../../examples/aliases.yaml
:language: yaml

```

Select the `libtmux` documentation entry without matching `~/study/python/docs`:

```console
$ vcspull sync libtmux-docs
```

````

````{tab} Groups

```{literalinclude} ../../examples/groups.yaml
:language: yaml

```

Sync the entries in the `web` group, from every workspace root:

```console
$ vcspull sync --group web
```

````

````{tab} Conditions

```{literalinclude} ../../examples/conditions.yaml
:language: yaml

```

`caddy` is for machines that set `VCSPULL_ROLE` to `web`. To sync it on another
one, set the variable for one run:

```console
$ VCSPULL_ROLE=web vcspull sync --all
```

````

````{tab} Complex

**Christmas tree**

Config with most repository options and inline shortcuts.

```{literalinclude} ../../examples/christmas-tree.yaml
:language: yaml

```

````

````{tab} Open Source Student

**Code scholar**

This file is used to checkout and sync multiple open source
configs.

YAML:

```{literalinclude} ../../examples/code-scholar.yaml
:language: yaml

```

````

## Repository aliases

Add {ref}`alias: <config-aliases>` to a repository entry when generic directory
names such as `docs` or `assets` repeat across workspace roots and you want a
distinct command-line handle without renaming the directory on disk:

```yaml
~/work/libtmux/:
  docs:
    repo: git+https://github.com/tmux-python/libtmux-docs.git
    alias: libtmux-docs
```

`docs` continues to match, `libtmux-docs` and `'libtmux-*'` select the entry
across {ref}`vcspull sync <cli-sync>`, {ref}`vcspull list <cli-list>`,
{ref}`vcspull status <cli-status>`, {ref}`vcspull search <cli-search>`, and
{ref}`vcspull worktree <cli-worktree>`, and {ref}`vcspull add <cli-add>`
`--alias` can attach an alias to an entry that is already configured.

## Checkout targets

Declare the main checkout's target and synchronization policy under
`working_copy`. When omitted, synchronization follows the repository's current
branch with `drift: follow` and `dirty: abort`.

```yaml
~/code/:
  flask:
    repo: git+https://github.com/pallets/flask.git
    remotes:
      upstream:
        fetch_url: git+https://github.com/pallets/flask.git
        push_url: git+ssh://git@github.com/me/flask.git
    working_copy:
      branch: main
      remote: upstream
      sync:
        drift: follow
        dirty: preserve
```

`sync` writes these URLs to the checkout. It leaves a push URL that you set there
alone unless `push_url` differs from `fetch_url`.

Each `working_copy` mapping selects **one** target (`branch`, `tag`, `commit`,
or `rev`), with optional `remote` (fetch alias, separate from push URLs) and
`sync`:

- `sync.drift`: `follow` (default), `keep`, or `warn`
- `sync.dirty`: `abort` (default), `preserve`, or `discard` (requires `--yes`
  on every CLI run)

A local branch that `sync` creates for `branch` or `rev` tracks the branch of the same
name on the remote, so `git pull` works in the checkout.

## Worktree configuration

Repositories can declare worktrees—additional checkouts of specific tags,
branches, commits, or revisions in separate directories. Worktrees are listed
under the `worktrees` key of a repository entry:

```{literalinclude} ../../examples/worktrees.yaml
:language: yaml
```

Each worktree entry requires:
- `dir`: Path for the worktree, such as `/srv/dev` or `~/dev`. A relative one is
  under the workspace root, so `myproject-dev` is beside the main clone
- Exactly one of `tag`, `branch`, `commit`, or `rev`

Optional fields:
- `remote`: Fetch remote alias for branch targets
- `detach`: Keep branch targets detached (`true` or `false`)
- `sync`: Per-worktree `drift` (`follow`, `keep`, `warn`) and `dirty`
  (`abort`, `preserve`, `discard`) policy
- `lock`: Lock the worktree to prevent accidental removal
- `lock_reason`: Reason for locking (implies `lock: true`)

See {ref}`cli-worktree` for full command documentation.

## Backend options

Repository entries use one backend block matching their URL: `git`, `hg`,
or `svn`. Unknown keys, wrong-backend blocks, and malformed values fail when
loading, with the file, workspace, repository, and field in the error.
Supplied legacy values must be valid even when a canonical field overrides
them. Numeric integer fields accept `2.0` as `2`; booleans and fractional
values fail. Metadata contains JSON-compatible values with string keys.

| Block | Options |
| --- | --- |
| `git` | `depth`, `filter`, `tls_verify` |
| `hg` | `ssh`, `remote_cmd`, `pull`, `stream`, `tls_verify` |
| `svn` | `username`, `password`, `depth`, `trust_server_cert`, `ignore_externals` |

Git `depth` is a positive history length. Subversion `depth` is one of
`empty`, `files`, `immediates`, or `infinity`. TLS verification defaults to
`true` for Git and Mercurial. Subversion uses its client's certificate checks
unless `trust_server_cert` is enabled.

### Partial clones

`git.filter: blob:none` retains commit history while leaving historical file
contents on the remote until Git needs them. Checkout downloads the contents
needed by the current working tree.

```yaml
~/code/:
  git:
    repo: git+https://github.com/git/git.git
    git:
      filter: blob:none
  monorepo:
    repo: git+https://example.com/monorepo.git
    git:
      filter:
        - blob:limit=1m
        - kind: tree
          depth: 3
```

Filters accept atomic native strings, kind-tagged mappings, or nonempty lists.
Use a mapping or nested list for a combined filter, without percent encoding:

```yaml
git:
  filter:
    kind: combine
    filters:
      - blob:none
      - tree:3
```

Native `combine:` strings are rejected in configuration; `vcspull migrate`
converts them to this structured form. Combinations may nest up to 32 levels.
`auto` requires a Git version that supports it and cannot be combined with
other filters or forwarded to submodule initialization. libvcs validates
filter syntax before running Git.

| `kind` | Fields | Spec string |
| --- | --- | --- |
| `blob:none` | | `blob:none` |
| `blob:limit` | `limit`: bytes, or with a `k`/`m`/`g` suffix | `blob:limit=1m` |
| `tree` | `depth`: `0` or more | `tree:0` |
| `object:type` | `type`: `blob`, `tree`, `commit`, or `tag` | `object:type=blob` |
| `sparse:oid` | `oid`: blob holding a sparse-checkout spec | `sparse:oid=HEAD:.sparse` |
| `auto` | | `auto` (Git 2.54+) |
| `combine` | `filters`: nonempty list of filters | _(structured form only; `vcspull migrate` rewrites `combine:...`)_ |

The remote must enable partial-clone filtering; Git may otherwise warn and
transfer all objects. Commands that read omitted historical objects, such as
`git blame` or checking out an older tag or commit, fetch those objects on
demand and require network access.

Invalid filter specs or mapping fields fail when loading the configuration and
name the file, workspace, repository, and field:

```text
~/.vcspull.yaml: '~/code/' -> 'git'.git.filter: invalid filter spec 'blob:nonee'
```

### History depth and revisions

Use `git.depth: 1` for a shallow clone, or a larger positive integer for a
history window. `working_copy.rev` takes the name of a branch or a tag, or a commit.

```yaml
~/code/:
  flask:
    repo: git+https://github.com/pallets/flask.git
    working_copy:
      rev: v3.0.0
    git:
      depth: 50
```

Depth and filter options apply to the initial clone and its submodules.
Changing either setting leaves an existing checkout's history and filter
unchanged. If a shallow clone lacks the branch, tag, or commit that you want,
`sync` fetches it to the same depth.

A branch is followed, and a tag or a commit stays where it is. That includes a tag
which the server has moved: to get the new one, run `git fetch --tags --force` in the
checkout, then sync. Revision selection is independent of the entry's mutation policy
under `pin`.

Legacy `options`, top-level `rev`/`shallow`/`depth`, and `<vcs>_options` blocks
still load with a warning. Run {ref}`cli-migrate` to rewrite them in one pass:

```console
$ vcspull migrate --write
```

See {ref}`migration` for precedence and the upgrade example.

(config-pin)=

## Repository pinning

Repositories can be **pinned** to prevent automated commands from modifying their
configuration entries. This is useful for pinned forks, company mirrors, or any
repository whose URL or config shape you manage by hand.

Here is a configuration showing all three pin forms side by side:

```yaml
~/code/:
  # Global pin — blocks ALL operations (import, add, discover, fmt, merge)
  internal-fork:
    repo: "git+git@github.com:myorg/internal-fork.git"
    pin: true
    pin_reason: "pinned to company fork — update manually"

  # Per-operation pin — only import and fmt are blocked
  my-framework:
    repo: "git+git@github.com:myorg/my-framework.git"
    pin:
      import: true
      fmt: true
    pin_reason: "URL managed manually; formatting intentional"

  # Shorthand — equivalent to pin: {import: true}
  stable-dep:
    repo: "git+https://github.com/upstream/stable-dep.git"
    allow_overwrite: false
```

### Pin all operations

Set `pin: true` at the repository entry level to block every mutation command. This is
the simplest form — no automated vcspull command can modify this entry:

```yaml
~/code/:
  internal-fork:
    repo: "git+git@github.com:myorg/internal-fork.git"
    pin: true
    pin_reason: "pinned to company fork — update manually"
```

### Pin specific operations

Pass a mapping instead of a boolean to pin only the operations you care about.
Unlisted keys default to `false` (unpinned):

```yaml
~/code/:
  my-framework:
    repo: "git+git@github.com:myorg/my-framework.git"
    pin:
      import: true
      fmt: true
    pin_reason: "URL managed manually; formatting intentional"
```

Available pin keys:

| Key        | Blocks                                                     |
|------------|-----------------------------------------------------------|
| `import`   | {ref}`vcspull import <cli-import>` with `--sync` from replacing this URL |
| `add`      | {ref}`vcspull add <cli-add>` from overwriting this entry                 |
| `discover` | {ref}`vcspull discover <cli-discover>` from overwriting this entry       |
| `fmt`      | {ref}`vcspull fmt <cli-fmt>` from normalizing this entry                 |
| `merge`    | Duplicate-workspace-root merge from displacing this entry  |

### Shorthand: allow_overwrite

`allow_overwrite: false` is a convenience shorthand equivalent to
`pin: {import: true}`. It only guards against
{ref}`vcspull import <cli-import>` with `--sync`:

```yaml
~/code/:
  stable-dep:
    repo: "git+https://github.com/upstream/stable-dep.git"
    allow_overwrite: false
```

### Pin behavior

- **Defaults** — repositories are unpinned. All operations proceed normally
  unless a pin is explicitly set.
- **Boolean pin** — `pin: true` blocks all five operations (`import`, `add`,
  `discover`, `fmt`, `merge`).
- **Per-operation pin** — only the listed keys are blocked; unlisted keys
  default to `false` (unpinned).
- **pin_reason** — an optional human-readable string shown when `import`, `add`,
  or a merge leaves the entry as it is. It is purely informational and does not imply
  `pin: true` on its own.
- **Advisory** — pins prevent automated commands from modifying the entry.
  You can still edit the configuration file by hand at any time.

Each command handles pins differently:

| Command | Pin effect | Log level |
|---------|------------|-----------|
| {ref}`vcspull import <cli-import>` with `--sync` | Skips URL replacement | info |
| {ref}`vcspull add <cli-add>` | Refuses `--alias`; never changes other fields | info |
| {ref}`vcspull discover <cli-discover>` | Silently skips | debug |
| {ref}`vcspull fmt <cli-fmt>` | Preserves entry verbatim | (silent) |
| Workspace merge | Pinned entry wins conflict | info |

```{note}
The `pin` and `pin_reason` fields live at the repository entry level and
guard the *configuration entry* against mutation by vcspull commands.

This is different from the worktree-level `lock` / `lock_reason` that lives
inside individual `worktrees` entries and passes `--lock` to
`git worktree add`. See {ref}`cli-worktree` for worktree locking.
```

## Import provenance

{ref}`vcspull import <cli-import>` records which service and owner a repository came
from. This is stored in a `metadata.imported_from` field:

```yaml
~/code/:
  my-project:
    repo: "git+git@github.com:myorg/my-project.git"
    metadata:
      imported_from: "github:myorg"
```

The `metadata` block is managed by vcspull — you generally don't need to edit
it by hand. It is used to scope pruning: when re-importing with `--sync`,
only entries tagged with the matching source are candidates for removal.

See {ref}`cli-import` for full details on `--sync` and `--prune`.

## Caveats

(git-remote-ssh-git)=

### SSH Git URLs

vcspull clones over SSH from each of these:

```text
git@github.com:tony/kaptan.git
git+git@github.com:tony/kaptan.git
git+ssh://git@github.com/tony/kaptan.git
ssh://git@github.com/tony/kaptan.git
```

An `ssh://` URL without `git+` or `hg+` needs the user `git` or `hg`, or a path that
ends in `.git`. Otherwise vcspull can't tell which of the two it is.

```{toctree}
:hidden:

scopes
aliases
groups
conditions
generation
```
