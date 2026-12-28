(cli-worktree-list)=

# vcspull worktree list

Show {ref}`configured worktrees <cli-worktree>` and their planned status
without making changes.

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: worktree list
```

## Basic usage

With this `~/.vcspull.yaml`, and only the first worktree created:

```yaml
~/code/:
  flask:
    repo: git+https://github.com/pallets/flask.git
    worktrees:
      - dir: flask-1.0
        tag: v1.0
      - dir: flask-dev
        branch: develop
```

List all configured worktrees:

```vcspull-console
$ vcspull worktree list

flask (~/code/flask)
  ✓ tag:v1.0             ~/code/flask-1.0 (up to date)
  + branch:develop       ~/code/flask-dev (missing)
```

Each worktree is displayed with a status symbol:

| Symbol | Action | Meaning |
|--------|--------|---------|
| `+` | CREATE | Worktree does not exist yet and will be created |
| `~` | UPDATE | Worktree exists and differs from its configured target |
| `✓` | UNCHANGED | Worktree exists (`branch`, `tag`, `commit`, or `rev`) and already matches its target |
| `⚠` | BLOCKED | Worktree has uncommitted changes that block updating |
| `✗` | ERROR | Inspection or target resolution failed (missing local ref, etc.) |

`vcspull worktree list` resolves {ref}`configuration scopes <config-scopes>`
unless `--file` (`-f`) is given, and inspects local repository metadata without
fetching from remotes. Pass `--no-project` (`VCSPULL_NO_PROJECT=1`) on
`vcspull` or `vcspull worktree` to omit ancestor project files.

## Filtering

Filter to specific repositories:

```console
$ vcspull worktree list 'myproject'
```

Use {mod}`fnmatch`-style patterns:

```console
$ vcspull worktree list 'django*'
```

## JSON output

```console
$ vcspull worktree list --json 'myproject'
```

## NDJSON output

```console
$ vcspull worktree list --ndjson 'myproject'
```
