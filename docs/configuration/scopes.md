(config-scopes)=

# Configuration scopes

vcspull reads more than one configuration file. Where each file sits decides
how much it can say: a file in `/etc` speaks for the machine, a file in your
home directory speaks for you, and a `.vcspull.yaml` inside a project speaks
for that project. vcspull calls these *scopes*, resolves them in a fixed
order, and unions them into one set of repositories.

If you keep a single `~/.vcspull.yaml`, that is the whole story and you can
stop reading. Nothing below changes what one file does.

## The search order

Weakest to strongest. Every scope that exists contributes, and a repository
named by more than one scope comes from the strongest.

| Scope | Where | Containment |
| --- | --- | --- |
| system | `/etc/vcspull/*.{yaml,yml,json}` | unrestricted |
| user directory | `$VCSPULL_CONFIGDIR`, else `$XDG_CONFIG_HOME/vcspull/`, else `~/.config/vcspull/`, else `~/.vcspull/` — the first that exists | unrestricted |
| user dotfile | `~/.vcspull.yaml`, `~/.vcspull.yml`, or `~/.vcspull.json`: only one of them | unrestricted |
| project | `.vcspull.{yaml,yml,json}` in each ancestor of your working directory, outermost first | inside project directory |

The files of a system or user directory are read in the order of their names, so
`work.yaml` is stronger than `personal.yaml` beside it. The files of one project
are read in the order `.yaml`, `.yml`, `.json`.

Passing `-f/--file` replaces that entire stack with the one file you name, so
existing scripts and CI jobs behave exactly as they always have. Symlinked user
configurations — such as `~/.vcspull.yaml` or `~/.config/vcspull/` pointing into
a dotfiles checkout — keep their `user` scope and are not loaded a second time
as `project` configurations when you work inside that dotfiles directory. When
write commands classify a target path, files under `/etc/vcspull` or
`$XDG_CONFIG_DIRS/vcspull` (`/etc/xdg/vcspull` when `XDG_CONFIG_DIRS` is unset)
are also treated as `system` scope.

To see what applies where you are standing, here in a project whose file lists
one of your two repositories again:

```vcspull-console
$ cd ~/work/proj
$ vcspull config ls
user     ~/.vcspull.yaml            2 repos (1 overridden)
project  ~/work/proj/.vcspull.yaml  1 repo

2 repositories in effect.
```

Each row is a file in the stack, weakest first, with the count it declares.
"overridden" is how many of those a nearer file replaced, so the last line is
what you will actually sync.

## The upward walk

The project scope walks up from your working directory, so
`~/work/.vcspull.yaml` covers everything under `~/work` — this is what makes
a workspace-of-workspaces manifest usable, and why `vcspull sync` no longer
does nothing from a subdirectory.

The walk stops at `$HOME` or the filesystem root, whichever comes first. A
`.vcspull.yaml` sitting in `/home` or `/` is far likelier to be an accident
than an intent, and the system scope already covers the machine-wide case.
Override the stop set with `VCSPULL_CEILING_PATHS`, a `:`-separated list of
directories.

A relative workspace root, such as `./vendor/`, or `path:` starts from the directory
you run vcspull in, not from the file that names it. Run commands in the directory of that
file, or write the root in full. vcspull warns if the two directories differ
([#562](https://github.com/vcs-python/vcspull/issues/562)).

To ignore the project scope entirely for one command:

```console
$ vcspull --no-project sync --all
```

Export `VCSPULL_NO_PROJECT=1` to make that the default for a shell.

## How the scopes merge

The identity of a repository is its destination on disk — the workspace root
plus the repository name. Two files that name different destinations union;
a project config adds repositories to your user set.

When two files name the same destination, the stronger scope replaces the
entry *whole*. The URL, the VCS, and everything under `working_copy:` or a
backend block come from the winner. That is deliberate rather than convenient:
a project config that repoints `flask` at a fork must not silently inherit the
`working_copy` target from your user config and check out a revision that does
not exist in the fork.

vcspull reports the override only when the two entries actually disagree on
URL or VCS:

```vcspull-output
~/work/proj/.vcspull.yaml overrides ~/.vcspull.yaml for '~/work/proj/vendor/flask' (url or vcs differs)
```

{ref}`cli-add`, {ref}`cli-discover`, and {ref}`cli-import` warn before they write an
entry that such a file overrides.

Identical entries across a user and a project file are the common, harmless
case, and stay silent. If every sync warned about them, you would learn to
ignore the channel.

Replacing the whole entry costs you granularity: a project file cannot tweak
one field of an inherited entry. To change anything about a repository your
user config already names, the project file restates that entry in full.

{ref}`Repository aliases <config-aliases-scopes>` follow the same replacement
rule across your own files — redefining an entry in `~/.vcspull.yaml` without
`alias:` drops an alias declared in a weaker user or system file — with one
guard for the project tier: a project `.vcspull.*` file never removes or
replaces an alias declared in a user or system file, so your personal handle
keeps working inside a project that redefines the entry.

{ref}`Repository groups <config-groups-scopes>` are the exception to whole-entry
replacement: an entry that leaves `groups:` out keeps the groups a weaker file
gave it, and a project file only adds groups.

{ref}`Conditions <config-conditions-scopes>` are checked before entries are
replaced, so a stronger entry that does not apply on this machine leaves the
weaker one in effect, with the alias of the weaker one.

## Project containment

A configuration is a set of destination paths, so an unchecked `.vcspull.yaml`
inside a repository you just cloned could name `~/.ssh/` as a workspace root and
have `vcspull sync` clone into it. The project scope is the only scope that can
arrive inside an untrusted checkout, so vcspull confines it structurally to its
own directory ({ref}`ADR 0002 <adr-structural-project-containment>`).

A project config is *contained* when the file is not a symlink outside its
directory, sets no Mercurial command options (`hg.ssh`, `hg.remote_cmd`), uses
no {ref}`condition on a variable <config-conditions-project>` (`if.env`), and
every repository checkout, merge identity, and linked worktree it declares
resolves at or beneath the directory holding that config. The check runs over
destinations, not over the workspace roots you wrote — a repository entry can
override its destination with `path:` and never consult its workspace root at
all — and it checks literal paths as well as expanding `~`, environment
variables, and symlinks on both sides. A config targeting `./vendor/` or a
subdirectory is contained, and loads automatically with no prompt and no state
file.

A discovered project config whose destinations resolve outside its directory is
skipped with a one-line warning, while your `system`, `user`, and contained
`project` configs still load:

```vcspull-output
skipping ~/work/proj/escaping/.vcspull.yaml: project configs cannot target paths outside ~/work/proj/escaping (pass -f ~/work/proj/escaping/.vcspull.yaml or link it in user config)
```

Commands running with `--json` or `--ndjson` skip escaping project configs
silently so `stdout` stays valid JSON. {ref}`vcspull config ls <cli-config>`
shows skipped project files in place as `(outside directory, skipped)` so you
can see why an entry did not join the stack.

When a manifest intentionally manages repositories across unrelated directories
on disk, either pass it explicitly with `-f` / `--file`:

```console
$ vcspull sync --file ~/work/meta/.vcspull.yaml --all
```

or place (or symlink) it in `~/.vcspull.yaml` or `~/.config/vcspull/`, where
user-scoped configurations may target any path on disk.

The same containment boundary protects the commands that write:
{ref}`add <cli-add>`, {ref}`discover <cli-discover>`, {ref}`fmt <cli-fmt>`, and
{ref}`migrate <cli-migrate>`. An existing escaping project file is skipped by
`fmt --all` and `migrate --all` and refused as a default write target unless you
name it explicitly with `-f/--file`.

(config-scopes-writing)=

## The file that commands edit

{ref}`add <cli-add>`, {ref}`discover <cli-discover>`, {ref}`fmt <cli-fmt>`, and
{ref}`migrate <cli-migrate>` edit one file. Without `--file` it is the first of these
that exists:

1. your home file: `~/.vcspull.yaml`, `~/.vcspull.yml`, or `~/.vcspull.json`
2. the project file in the current directory, such as `./.vcspull.yaml`
3. the only file in your user directory, such as `~/.config/vcspull/work.yaml`

If your user directory holds several files, the command names them and stops, because it
can't tell which one you mean:

```vcspull-console
$ vcspull add https://github.com/pallets/flask.git --workspace ~/code/
vcspull: found several config files; pass one with --file: ~/.config/vcspull/personal.yaml, ~/.config/vcspull/work.yaml
```

Without any of these files, `add` and `discover` create `./.vcspull.yaml`.

{ref}`import <cli-import>` edits a project file only if you name it with `--file`. It uses
your home file, else the only file in your user directory. Without either, it creates
`~/.vcspull.yaml`.

`vcspull add <path> --alias <name>` edits the file that already lists the checkout.

## For the Python reader

Everything above is one function. {func}`vcspull.config.load_scoped_configs`
resolves the stack, enforces project containment, and merges the active scopes,
returning the same list of entries the CLI works on. One with a `skip_reason`
{ref}`does not apply on this machine <config-conditions>`, and the CLI does not
sync it:

```python
from vcspull.config import load_scoped_configs

repos = [repo for repo in load_scoped_configs() if "skip_reason" not in repo]
```

Pass `config_path` to replace the stack the way `--file` does,
`include_project=False` for `--no-project`, `report=False` to suppress skip
warnings on machine-readable streams, or `cwd` to resolve as if you were
standing somewhere else.

Two lower-level pieces are worth knowing if you are building on this.
{func}`vcspull.config.repo_destinations` answers "where would this check
out?" for a list of entries, honouring `path:` overrides — it is what the
containment check reads. {func}`vcspull.config.project_config_contained` checks
whether a write command may modify a target file without `--file`.
