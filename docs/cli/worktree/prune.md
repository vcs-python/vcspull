(cli-worktree-prune)=

# vcspull worktree prune

Remove {ref}`worktrees <cli-worktree>` that are no longer in your
configuration.

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: worktree prune
```

## Basic usage

Suppose this `~/.vcspull.yaml` used to put the `develop` worktree in
`~/flask-dev`, and that folder is still there:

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

See what would be removed:

```vcspull-console
$ vcspull worktree prune --dry-run '*'

flask (~/code/flask)
  - Would prune: ~/flask-dev

Summary: Would prune 1 worktree
Tip: run without --dry-run to apply changes.
```

Without `--dry-run`, it lists the same worktrees and asks before it removes them:

```console
$ vcspull worktree prune '*'
```

It looks at every [git worktree](https://git-scm.com/docs/git-worktree) of each
repository, also one that you made yourself with `git worktree add`. Any that no
`worktrees:` entry names is removed.

## What it keeps

Some worktrees stay, with the reason, and the command exits 1:

- one with uncommitted changes
- one that is locked
- one with commits that no branch or tag holds

The branch of a removed worktree stays, so its commits do too.

## In scripts

Without a terminal, or with `--json` or `--ndjson`, `prune` cannot ask. Pass
`--yes`, or it removes nothing and exits 1:

```console
$ vcspull worktree prune --yes '*'
```

## Filtering

Prune worktrees for specific repositories:

```console
$ vcspull worktree prune 'myproject'
```

If an entry does not apply on this machine, prune keeps the worktrees it names,
and all others of that repository unless another definition is in use. It also
keeps those that a project file names if the file is skipped for an `env`
condition. See {ref}`config-conditions-skipped`.

## JSON output

```console
$ vcspull worktree prune --json --dry-run '*'
```

## NDJSON output

```console
$ vcspull worktree prune --ndjson --yes '*'
```
