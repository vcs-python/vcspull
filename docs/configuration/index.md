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

You can place the file in one of three places:

1. Home: _~/.vcspull.yaml_
2. [XDG] home directory: `$XDG_CONFIG_HOME/vcspull/`

   Example: _~/.config/vcspull/myrepos.yaml_

   `XDG_CONFIG_HOME` is often _~/.config/vcspull/_, but can vary on platform, to check:

   ```console
   $ echo $XDG_CONFIG_HOME
   ```

3. Anywhere (and trigger via {ref}`vcspull sync <cli-sync>` with
   `--file ./path/to/file.yaml [repo_name]`)

[xdg]: https://standards.freedesktop.org/basedir-spec/basedir-spec-latest.html

## Schema

```{warning}

This structure is subject to break in upcoming releases.
```

```yaml
~/workdir/:
  repo_name:
    remotes:
      origin: git_repo_url
```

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

````{tab} Complex

**Christmas tree**

config showing off every current feature and inline shortcut available.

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

## Worktree configuration

Repositories can declare worktrees—additional checkouts of specific tags,
branches, or commits in separate directories. Worktrees are listed under the
`worktrees` key of a repository entry:

```{literalinclude} ../../examples/worktrees.yaml
:language: yaml
```

Each worktree entry requires:
- `dir`: Path for the worktree (relative to workspace root or absolute)
- Exactly one of `tag`, `branch`, or `commit`

Optional fields:
- `lock`: Lock the worktree to prevent accidental removal
- `lock_reason`: Reason for locking (implies `lock: true`)

See {ref}`cli-worktree` for full command documentation.

## Sync options

Per-repository sync behavior lives in two blocks alongside the `repo` URL.
`options:` holds settings for every VCS, such as the revision to check out, and
mutation policy such as `pin` (see {ref}`config-pin`). `git_options:` holds
settings only git understands: how much history and which file contents a clone
fetches.

### Revision pinning

`options.rev` pins a repository to a commit, tag, or branch, which
{ref}`cli-sync` checks out. This lets a config capture a reproducible snapshot
instead of tracking the branch tip. It is distinct from `options.pin` (see
{ref}`config-pin`), which guards the config entry from being overwritten rather
than pinning a [git](https://git-scm.com/) ref.

```yaml
~/code/:
  flask:
    repo: git+https://github.com/pallets/flask.git
    options:
      rev: v3.0.0
```

{ref}`vcspull add <cli-add>` with `<path> --pin <ref>` and
{ref}`vcspull discover <cli-discover>` with `<dir> --pin <ref>` record this
key when importing an existing checkout.

### Shallow clones

`git_options.shallow: true` makes {ref}`cli-sync` clone the repository with
`--depth 1`, trading git history for disk and time—useful for workspaces with
many repositories.

```yaml
~/code/:
  flask:
    repo: git+https://github.com/pallets/flask.git
    git_options:
      shallow: true
```

{ref}`vcspull add <cli-add>` and {ref}`vcspull discover <cli-discover>` detect
an existing depth-1 checkout automatically and record `git_options.shallow:
true`; the `--shallow` flag forces it on even for a full checkout.

### Clone depth

`git_options.depth: N` keeps a small window of history by cloning with
`--depth N`. Reach for it when `shallow: true` (depth 1) is too little—for
example, a handful of recent commits for `git log` or `git bisect`.

```yaml
~/code/:
  django:
    repo: git+https://github.com/django/django.git
    git_options:
      depth: 50
```

{ref}`vcspull add <cli-add>` with `<path> --depth N` and
{ref}`vcspull discover <cli-discover>` with `<dir> --depth N` record this key.
When importing an existing shallow checkout, both detect its depth: a depth-1
checkout records `git_options.shallow: true` and a deeper window records
`git_options.depth: N`. `depth` takes precedence over `shallow` when both are
set.

### Partial clones

`git_options.filter` clones with
[`git clone --filter`](https://git-scm.com/docs/git-clone#Documentation/git-clone.txt---filterltfilter-specgt).
`blob:none` keeps every commit but downloads file contents only for the
checkout, which cuts clone time and disk use for large repositories while
`git log` still sees full history.

```yaml
~/study/c/:
  git:
    repo: git+https://github.com/git/git.git
    git_options:
      filter: blob:none
```

Write a filter as git's spec string, as a mapping with a `kind`, or as a list
that applies every filter in it:

```yaml
~/code/:
  assets:
    repo: git+https://github.com/example/assets.git
    git_options:
      filter:
        kind: blob:limit
        size: 1m
  monorepo:
    repo: git+https://github.com/example/monorepo.git
    git_options:
      filter:
        - blob:limit=1m
        - kind: tree
          depth: 3
```

| `kind` | Fields | Spec string |
|---|---|---|
| `blob:none` | | `blob:none` |
| `blob:limit` | `size`: bytes, or with a `k`/`m`/`g` suffix | `blob:limit=1m` |
| `tree` | `depth`: 0 or more | `tree:0` |
| `object:type` | `object_type`: `tag`, `commit`, `tree`, or `blob` | `object:type=blob` |
| `sparse:oid` | `oid`: blob with a sparse-checkout spec | `sparse:oid=HEAD:.sparse` |
| `auto` | | `auto` (git 2.54 and newer) |
| `combine` | `filters`: a list of filters | `combine:blob:none+tree:3` |

A filter applies when {ref}`cli-sync` first clones the repository, and git
keeps using it for later fetches. Adding or changing a filter does not rewrite
an existing checkout. The remote must allow filtering; one that does not sends
a full clone instead. File contents left out of the clone are downloaded when a
command needs them, such as `git blame` or checking out an old revision, so
those commands need network access.

vcspull checks filters when it loads the config, and names the entry of any it
cannot parse:

```text
~/.vcspull.yaml: '~/study/c/' -> 'git' -> git_options.filter: unrecognized git filter spec: 'blob:nonee'
```

### Editor completion

vcspull publishes a JSON Schema for its configuration files. Editors backed by
[yaml-language-server](https://github.com/redhat-developer/yaml-language-server)
use it to complete keys and flag mistakes, including filter kinds and their
fields, when the file starts with:

```yaml
# yaml-language-server: $schema=https://vcspull.git-pull.com/_static/schemas/vcspull.schema.json
```

### Migrating from older forms

vcspull v1.61.0 accepted `rev:` and `shallow:` at the repository entry root,
and later releases kept `shallow` and `depth` under `options:`. Those forms
still load, but {ref}`cli-sync` warns when it reads them. `rev` belongs under
`options:` and `shallow`/`depth` under `git_options:`. Run {ref}`cli-migrate`
to rewrite existing configs in place:

```console
$ vcspull migrate --write
```

See {ref}`migration` for the deprecation notes and {ref}`cli-migrate` for the
command reference.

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
    options:
      pin: true
      pin_reason: "pinned to company fork — update manually"

  # Per-operation pin — only import and fmt are blocked
  my-framework:
    repo: "git+git@github.com:myorg/my-framework.git"
    options:
      pin:
        import: true
        fmt: true
      pin_reason: "URL managed manually; formatting intentional"

  # Shorthand — equivalent to pin: {import: true}
  stable-dep:
    repo: "git+https://github.com/upstream/stable-dep.git"
    options:
      allow_overwrite: false
```

### Pin all operations

Set `pin: true` inside `options` to block every mutation command. This is
the simplest form — no automated vcspull command can modify this entry:

```yaml
~/code/:
  internal-fork:
    repo: "git+git@github.com:myorg/internal-fork.git"
    options:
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
    options:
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
    options:
      allow_overwrite: false
```

### Pin behavior

- **Defaults** — repositories are unpinned. All operations proceed normally
  unless a pin is explicitly set.
- **Boolean pin** — `pin: true` blocks all five operations (`import`, `add`,
  `discover`, `fmt`, `merge`).
- **Per-operation pin** — only the listed keys are blocked; unlisted keys
  default to `false` (unpinned).
- **pin_reason** — an optional human-readable string shown in log output when
  an operation is skipped. It is purely informational and does not imply
  `pin: true` on its own.
- **Advisory** — pins prevent automated commands from modifying the entry.
  You can still edit the configuration file by hand at any time.

Each command handles pins differently:

| Command | Pin effect | Log level |
|---------|------------|-----------|
| {ref}`vcspull import <cli-import>` with `--sync` | Skips URL replacement | info |
| {ref}`vcspull add <cli-add>` | Skips with warning | warning |
| {ref}`vcspull discover <cli-discover>` | Silently skips | debug |
| {ref}`vcspull fmt <cli-fmt>` | Preserves entry verbatim | (silent) |
| Workspace merge | Pinned entry wins conflict | info |

```{note}
The `pin` and `pin_reason` fields described here live under `options` and
guard the *configuration entry* against mutation by vcspull commands.

This is different from the worktree-level `lock` / `lock_reason` that lives
inside individual `worktrees` entries and passes `--lock` to
`git worktree add`. See {ref}`cli-worktree` for worktree locking.
```

## Import provenance

When repositories are imported with `--sync` or `--prune`, vcspull records
which service and owner the import came from. This is stored in a
`metadata.imported_from` field:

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

For git remotes using SSH authorization such as `git+git@github.com:tony/kaptan.git` use `git+ssh`:

```text
git+ssh://git@github.com/tony/kaptan.git
```

```{toctree}
:hidden:

generation
```
