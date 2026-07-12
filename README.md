# $ vcspull &middot; [![Python Package](https://img.shields.io/pypi/v/vcspull.svg)](https://pypi.org/project/vcspull/) [![License](https://img.shields.io/github/license/vcs-python/vcspull.svg)](https://github.com/vcs-python/vcspull/blob/master/LICENSE) [![Code Coverage](https://codecov.io/gh/vcs-python/vcspull/branch/master/graph/badge.svg)](https://codecov.io/gh/vcs-python/vcspull)

Manage and sync multiple git, svn, and mercurial repos via JSON or YAML
file. Compare to [myrepos], [mu-repo]. Built on [libvcs].

Great if you use the same repos at the same locations across multiple
machines or want to clone / update a pattern of repos without having to
`cd` into each one.

- clone / update to the latest repos with `$ vcspull sync --all`
- use filters to specify a location, repo url or pattern in the
  manifest to clone / update
- supports svn, git, hg version control systems
- automatically checkout fresh repositories
- supports [pip](https://pip.pypa.io/)-style URL's
  ([RFC3986](https://datatracker.ietf.org/doc/html/rfc3986)-based [url
  scheme](https://pip.pypa.io/en/latest/topics/vcs-support/))

See the [documentation](https://vcspull.git-pull.com/), [configuration](https://vcspull.git-pull.com/configuration/) examples, and [config generators](https://vcspull.git-pull.com/configuration/generation.html).

[myrepos]: http://myrepos.branchable.com/
[mu-repo]: http://fabioz.github.io/mu-repo/

<img src="https://raw.githubusercontent.com/vcs-python/vcspull/master/docs/_static/demos/asciinema/vcspull-sync.gif" alt="vcspull sync cloning a workspace of repositories" width="100%" />

# How to

## Install

```console
$ pip install --user vcspull
```

Or using uv:

```console
$ uv tool install vcspull
```

For one-time use without installation:

```console
$ uvx vcspull
```

### Developmental releases

You can test the unpublished version of vcspull before it's released.

- [pip](https://pip.pypa.io/en/stable/):

  ```console
  $ pip install --user --upgrade --pre vcspull
  ```

- [pipx](https://pipx.pypa.io/stable/):

  ```console
  $ pipx install --suffix=@next 'vcspull' --pip-args '\--pre' --force
  ```

  Then use `vcspull@next sync --all`.

- [uv](https://docs.astral.sh/uv/):

  ```console
  $ uv tool install --prerelease=allow vcspull
  ```

## Configuration

Add your repos to `~/.vcspull.yaml`. You can edit the file by hand or let
`vcspull add`, `vcspull discover`, or `vcspull import` create entries for you.

```yaml
~/code/:
  flask: "git+https://github.com/mitsuhiko/flask.git"
~/study/c:
  awesome: "git+git://git.naquadah.org/awesome.git"
~/study/data-structures-algorithms/c:
  libds: "git+https://github.com/zhemao/libds.git"
  algoxy:
    repo: "git+https://github.com/liuxinyu95/AlgoXY.git"
    remotes:
      tony: "git+ssh://git@github.com/tony/AlgoXY.git"
```

(see more [configuration](https://vcspull.git-pull.com/configuration/))

`$HOME/.vcspull.yaml` and `$XDG_CONFIG_HOME/vcspull/` (`~/.config/vcspull`) can
be used as a declarative manifest to clone your repos consistently across
machines. Subsequent syncs of initialized repos will fetch the latest commits.

### Repository names, aliases, and paths

Each repository entry takes its `name` from its YAML key and checks out to
`<workspace_root>/<name>` with `~` and `$HOME` expanded. When your directory
names are distinct, you can stop here; reach for a
[repository alias](https://vcspull.git-pull.com/configuration/aliases/) when
generic directory names such as `docs` repeat across workspace roots:

```yaml
~/work/libtmux/:
  libtmux: "git+https://github.com/tmux-python/libtmux.git"
  libtmux-haskell: "git+https://github.com/tmux-python/libtmux-haskell.git"
  docs:
    repo: "git+https://github.com/tmux-python/libtmux-docs.git"
    alias: libtmux-docs
~/study/python/:
  docs: "git+https://github.com/python/cpython-docs.git"
```

Sync the `libtmux` family together (or pass `libtmux-docs` for `docs` alone):

```console
$ vcspull sync 'libtmux*'
```

- `alias:` adds a case-sensitive handle for `sync`, `list`, `status`, and
  `worktree` (plus `alias:` in `search`), leaving `~/work/libtmux/docs` on disk
  and `docs` matching both entries.
- `name:` (or renaming the YAML key) replaces `name`, moves the derived
  checkout directory to `<workspace_root>/<name>` unless `path:` is set, and
  stops `docs` from matching in `sync`, `list`, `status`, and `worktree`.
- `path:` sets the checkout directory, with a leading `~` expanded but not
  `$HOME` or other variables, so `path: ~/src/docs` works on every machine.

### Groups and per-machine entries

Name a set of repositories with `groups:`, and use `if:` to say which machines an
entry is for:

```yaml
~/code/:
  flask:
    repo: "git+https://github.com/pallets/flask.git"
    groups: [web]
  django:
    repo: "git+https://github.com/django/django.git"
    groups: [web]
    if:
      hostname: workstation-*
```

```console
$ vcspull sync --group web
```

This syncs both repositories on `workstation-2`, and only `flask` on a laptop.
An entry can be in several
[groups](https://vcspull.git-pull.com/configuration/groups/), and
[conditions](https://vcspull.git-pull.com/configuration/conditions/) also
compare environment variables, the username, and Unix groups.

`vcspull facts` prints what `if:` is compared with on this machine, ready to
paste under it:

```console
$ vcspull facts
hostname: workstation-2
username: ana
unix_group: [ana, docker]
```

### Add repositories from the CLI

Register a single repository by pointing at the checkout:

```console
$ vcspull add ~/projects/libs/my-lib --file ~/.vcspull.yaml
```

- vcspull infers the name from the directory and detects the `origin` remote.
  Pass `--url` when you need to record a different remote.
- Pass `--alias` to record an extra command-line handle while keeping the
  directory name, or to attach an alias in place to an existing repository
  entry.
- Override the workspace root with `--workspace`, or replace the repository
  entry's key with `--name` (which writes no `path:`, so `sync` targets
  `<workspace_root>/<name>`).
- `--dry-run` previews the update, while `--yes` skips the confirmation prompt.
- `--file` is needed only until `~/.vcspull.yaml` exists. Without that file, `add` edits
  or creates
  [another one](https://vcspull.git-pull.com/configuration/scopes/#config-scopes-writing).
- Append `--no-merge` if you prefer to review duplicate workspace roots
  yourself instead of having vcspull merge them automatically.
- Follow with `vcspull sync my-lib` to clone or update the working tree
  after registration.

<img src="https://raw.githubusercontent.com/vcs-python/vcspull/master/docs/_static/demos/asciinema/vcspull-add.gif" alt="vcspull add registering a repository from its checkout" width="100%" />

### Discover local checkouts and add en masse

Have a directory tree full of cloned Git repositories? Scan and append them to
your configuration:

```console
$ vcspull discover ~/code \
    --recursive \
    --file ~/.vcspull.yaml
```

The scan shows each repository before import unless you opt into `--yes`.
`--file` is needed only until `~/.vcspull.yaml` exists, as for `add`.
Each repository is added under the directory that holds it. Add
`--workspace ~/code/` to put them all under one workspace root.
Duplicate workspace roots are merged by default; include `--no-merge` to
keep them separate while you review the log.

<img src="https://raw.githubusercontent.com/vcs-python/vcspull/master/docs/_static/demos/asciinema/vcspull-discover.gif" alt="vcspull discover scanning a directory tree for repositories" width="100%" />

### Import from remote services

Pull repository lists from GitHub, GitLab, Codeberg, Gitea, Forgejo, or AWS
CodeCommit directly into your configuration:

```console
$ vcspull import github myuser \
    --workspace ~/code/ \
    --mode user
```

```console
$ vcspull import gitlab my-group \
    --workspace ~/work/ \
    --mode org
```

Use `--dry-run` to preview changes, `--https` for HTTPS clone URLs, and
`--language`/`--topics`/`--min-stars` to filter results. See the
[import documentation](https://vcspull.git-pull.com/cli/import/) for all
supported services and options.

### Inspect configured repositories

List what vcspull already knows about without mutating anything:

```console
$ vcspull list
$ vcspull list --tree
$ vcspull list --json | jq '.[].name'
```

`--json` emits a single JSON array, while `--ndjson` streams newline-delimited
objects that are easy to consume from shell pipelines.

<img src="https://raw.githubusercontent.com/vcs-python/vcspull/master/docs/_static/demos/asciinema/vcspull-list.gif" alt="vcspull list showing configured repositories" width="100%" />

Search `name`, `alias`, `path`, `url`, and `workspace` with regular expressions
(scope fields with `name:`, `alias:`, `path:`, `url:`, or `workspace:`, or
anchor exact names with `'name:^docs$'`):

```console
$ vcspull search django
$ vcspull search name:django url:github
$ vcspull search --fixed-strings 'git+https://github.com/org/repo.git'
```

<img src="https://raw.githubusercontent.com/vcs-python/vcspull/master/docs/_static/demos/asciinema/vcspull-search.gif" alt="vcspull search narrowing a set of repositories to matches" width="100%" />

### Check repository status

Get a quick health check for all configured workspaces:

```console
$ vcspull status
$ vcspull status --detailed
$ vcspull status --ndjson | jq --slurp 'map(select(.reason == "summary"))'
```

<img src="https://raw.githubusercontent.com/vcs-python/vcspull/master/docs/_static/demos/asciinema/vcspull-status.gif" alt="vcspull status reporting clean, dirty, and missing repositories" width="100%" />

The status command respects `--workspace/-w` filters and the global
`--color {auto,always,never}` flag. JSON and NDJSON output mirrors the list
command for automation workflows.

### Normalize configuration files

After importing or editing by hand, run the formatter to tidy up keys, merge
duplicate workspace sections, and keep entries sorted:

```console
$ vcspull fmt \
    --file ~/.vcspull.yaml \
    --write
```

Use `vcspull fmt --all --write` to format every YAML file that vcspull can
discover under the standard config locations. Add `--no-merge` if you only want
duplicate roots reported, not rewritten.

## Sync your repos

```console
$ vcspull sync --all
$ vcspull sync --jobs 4 --all
```

Each repository gets 10 seconds, which is enough for an update but not for the first
clone of a large one. Allow more with `--timeout`:

```console
$ vcspull sync --timeout 600 --all
```

Multiple matched repositories update concurrently by default (`--jobs` /
`VCSPULL_JOBS`, or `--jobs 1` for sequential order). Preview planned work with
Terraform-style plan output or emit structured data for CI/CD:

```console
$ vcspull sync --dry-run --all
$ vcspull sync --dry-run --all --show-unchanged
$ vcspull sync --dry-run --json --all | jq '.[] | select(.type == "summary")'
$ vcspull sync --dry-run --ndjson --all \
    | jq --slurp 'map(select(.type == "summary"))'
```

Dry runs stream a progress line when stdout is a TTY, then print a concise plan
summary (`+/~/✓/⚠/✗`) grouped by workspace. Use `--summary-only`,
`--relative-paths`, `--long`, or `-v/-vv` for alternate views, and
`--fetch`/`--offline` to control how remote metadata is refreshed.

Keep nested VCS repositories updated too — say you have a mercurial or svn
project with a git dependency:

`external_deps.yaml` in your project root (any filename will do):

```yaml
./vendor/:
  sdl2pp: "git+https://github.com/libSDL2pp/libSDL2pp.git"
```

Clone / update repos via config file. `./vendor/` starts from the directory you run
this in, so run it in your project root:

```console
$ vcspull sync --file external_deps.yaml '*'
```

See the [Quickstart](https://vcspull.git-pull.com/quickstart.html) for
more.

## Pulling specific repos

Have a lot of repos? Choose to update only select repos through
[fnmatch](http://pubs.opengroup.org/onlinepubs/009695399/functions/fnmatch.html)
patterns. Add the repos to your `~/.vcspull.{json,yaml}` first.

Patterns starting with `./`, `/`, `~`, or `$HOME` match the checkout path. All others
match the repository `name` or case-sensitive `alias`, and those starting with `git`,
`http`, `svn`, or `hg` the VCS URL too. `list`, `status`, and `worktree` take the same
patterns.

Any repo starting with "fla":

```console
$ vcspull sync "fla*"
```

Any repository entry with `django` in its `name` or `alias`:

```console
$ vcspull sync "*django*"
```

Search by vcs + url, since urls are in this format <vcs>+<protocol>://<url>:

```console
$ vcspull sync "git+*"
```

Any git repo with python in the vcs url:

```console
$ vcspull sync "git+*python*"
```

Any git repo with django in the vcs url:

```console
$ vcspull sync "git+*django*"
```

All repositories in your ~/code directory:

```console
$ vcspull sync "$HOME/code/*"
```

[libvcs]: https://github.com/vcs-python/libvcs

# Donations

Your donations fund development of new features, testing and support.
Your money will go directly to maintenance and development of the
project. If you are an individual, feel free to give whatever feels
right for the value you get out of the project.

See donation options at <https://tony.sh/support.html>.

# More information

- Python support: >= 3.11, pypy
- VCS supported: git(1), svn(1), hg(1)
- Source: <https://github.com/vcs-python/vcspull>
- Docs: <https://vcspull.git-pull.com>
- Changelog: <https://vcspull.git-pull.com/history.html>
- API: <https://vcspull.git-pull.com/api.html>
- Issues: <https://github.com/vcs-python/vcspull/issues>
- Test Coverage: <https://codecov.io/gh/vcs-python/vcspull>
- pypi: <https://pypi.python.org/pypi/vcspull>
- Open Hub: <https://www.openhub.net/p/vcspull>
- License: [MIT](https://opensource.org/licenses/MIT).

[![Docs](https://github.com/vcs-python/vcspull/workflows/docs/badge.svg)](https://vcspull.git-pull.com) [![Build Status](https://github.com/vcs-python/vcspull/workflows/tests/badge.svg)](https://github.com/vcs-python/vcspull/actions?query=workflow%3A%22tests%22)
