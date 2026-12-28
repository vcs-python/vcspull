(cli-worktree-sync)=

# vcspull worktree sync

Create or update {ref}`worktrees <cli-worktree>` to match configuration.

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: worktree sync
```

## Basic usage

With this `~/.vcspull.yaml`, and the second worktree already created:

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

Sync all configured worktrees:

```vcspull-console
$ vcspull worktree sync '*'

flask (~/code/flask)
  + tag:v1.0             ~/code/flask-1.0 (created)
  ✓ branch:develop       ~/code/flask-dev (up to date)

Summary: Synced worktrees: +1 created, ~0 updated, ✓1 unchanged, ⚠0 blocked, ✗0 errors
```

The repository itself has to be cloned first, with {ref}`vcspull sync flask <cli-sync>`.
To do both at once, run `vcspull sync --include-worktrees flask`.

Missing worktrees fetch configured remotes and establish their initial target
with Git's linked-worktree operation. Creation holds the repository's ownership
lock through fetch, target selection, worktree creation, and lock setup. Existing
worktrees follow their configured `branch`, `tag`, `commit`, or native `rev`;
changing a tag or commit target moves the checkout to that resolved commit.
Branch updates are fast-forward only. A matching commit is not drift, even
when its branch or tag name differs. `detach: true` keeps a branch target
detached, and `remote` chooses the branch's fetch source.

If you delete the folder of a worktree, the next sync creates it again. Commits that
only the deleted worktree had are named, with the command that keeps them. A worktree
that you locked with `git worktree lock` is an error instead.

Each worktree accepts the same `sync` policies as {ref}`cli-sync`:
`drift: keep` leaves an existing checkout untouched; `drift: warn` also logs
when its resolved target differs. The default `dirty: abort` blocks updates
with local changes. `dirty: preserve` retains native recovery material and
restores changes, including the Git index. Conflicts retain their recovery
token and make the operation fail.

`dirty: discard` requires explicit invocation consent, including clean or
missing checkouts:

```console
$ vcspull worktree sync --yes '*'
```

For {ref}`cli-sync` with `--include-worktrees`, the same `--yes` authorizes
configured discard. Worktree consent is checked before the main checkout
changes. Within each repository, its main and linked checkouts are synchronized
serially.

Live `vcspull worktree sync` exits with status `1` when any worktree is blocked
(`⚠`) or encounters an error (`✗`), while `--dry-run` previews exit `0`.
`vcspull worktree sync` resolves {ref}`configuration scopes <config-scopes>`
unless `--file` (`-f`) is passed; use `--no-project` (`VCSPULL_NO_PROJECT=1`)
on `vcspull` or `vcspull worktree` to omit ancestor project files.

Both commands delete the copy of preserved changes once they are restored, and
print its recovery identity if that fails.
JSON and NDJSON include update/preservation states, ordered errors,
conflicts, and the exact token location required by libvcs recovery. Such tokens
remain retained until explicitly released through libvcs; synchronization
does not automatically restore interrupted operations into their source.

## Timeouts and interruption

A requested worktree lock that fails reports an error even when the checkout
was created. Inspect `update_state` before retrying; failed creation can leave
refs or a partial checkout.

Each worktree has its own deadline, including native creation and update.
Set it with `--timeout` or `VCSPULL_SYNC_TIMEOUT_SECONDS`; the default is
10 seconds:

```console
$ vcspull worktree sync --timeout 60 '*'
```

Timeout or Ctrl-C stops the owned worker and its native process group before
the command continues or exits. A timeout skips the remaining worktrees for
that repository. Ctrl-C reports completed entries and retained recovery
material before terminating with POSIX `SIGINT` signal status (`130`). An
interrupted worker that did not report metadata leaves `exists` and `is_dirty`
unknown (`null` in JSON), not clean or missing. See {ref}`cli-sync` for
recovery inspection and process-group limits.

## Dry run

Preview local target metadata without fetching or changing checkouts. An
unavailable target produces an error plan; execution may resolve it after
fetching:

```console
$ vcspull worktree sync --dry-run '*'
```

## Filtering

Sync worktrees for specific repositories:

```console
$ vcspull worktree sync 'myproject'
```

Use {mod}`fnmatch`-style patterns:

```console
$ vcspull worktree sync 'django*'
```

## JSON output

```console
$ vcspull worktree sync --json '*'
```

Each synchronized entry includes native position, update/preservation state,
recovery metadata, and ordered errors:

```json
[
  {
    "reason": "worktree",
    "name": "myproject",
    "alias": null,
    "path": "~/code/myproject",
    "workspace_root": "~/code/",
    "worktree_path": "~/code/myproject-dev",
    "ref_type": "branch",
    "ref_value": "develop",
    "action": "update",
    "exists": true,
    "is_dirty": false,
    "detail": "worktree updated",
    "error": null,
    "position": {
      "revision": "1111111111111111111111111111111111111111",
      "ref_name": "develop",
      "ref_kind": "branch",
      "follows": true,
      "mixed": false,
      "switched": false
    },
    "target_position": {
      "revision": "2222222222222222222222222222222222222222",
      "ref_name": "develop",
      "ref_kind": "branch",
      "follows": true,
      "mixed": false,
      "switched": false
    },
    "drifted": true,
    "update_state": "completed",
    "preservation_state": "not-needed",
    "recovery": null,
    "conflicts": [],
    "errors": []
  }
]
```

## NDJSON output

Stream one JSON object per line as each worktree completes:

```console
$ vcspull worktree sync --ndjson '*'
```
