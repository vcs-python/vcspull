(cli-status)=

# vcspull status

`vcspull status` shows which repositories are checked out, and how each checkout
differs from what {ref}`vcspull sync <cli-sync>` would check out. It never
fetches and changes nothing, so `ahead` and `behind` count from the last fetch.

```{image} ../_static/demos/asciinema/vcspull-status.gif
:alt: vcspull status reporting clean, dirty, and missing repositories
:width: 100%
:loading: lazy
```

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: status
```

## Basic usage

The outputs on this page come from this `~/.vcspull.yaml`:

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

Check every configured repository:

```vcspull-console
$ vcspull status
✓ flask: up to date
~ django: behind by 1
⚠ requests: dirty
✗ tiktoken: missing

Summary: 4 repositories, 3 exist, 1 missing
```

| Symbol | Meaning |
|--------|---------|
| `✓` | Nothing to do: `up to date`, or `ahead by 1` if you have commits to push |
| `~` | `sync` changes it: `behind by 1`, `on topic; config wants main`, or a new URL |
| `⚠` | Needs you: `dirty` (uncommitted changes), `diverged`, an unfinished merge or rebase, or a check that failed |
| `✗` | `missing`: not cloned yet |

`sync` leaves a repository with `drift: keep` or `drift: warn` where it is, so it
gets a `✓`, and the policy follows its position:
`behind by 1 (drift: keep)`. See [checkout policy](sync.md#checkout-policy).

To count from what is on the server now, ask `sync` for a plan:

```console
$ vcspull sync --dry-run --fetch --all
```

For Subversion, `status` shows the revision of the checkout and does not ask the
server: `r42; server not checked`.

## Filtering repositories

Name repositories by name, {ref}`alias <config-aliases>`, path, or URL, as in
{ref}`vcspull sync <cli-sync>`:

```vcspull-console
$ vcspull status flask '~/study/*'
✓ flask: up to date
✗ tiktoken: missing

Summary: 2 repositories, 1 exist, 1 missing
```

Give several terms to check what any of them selects:

```console
$ vcspull status django flask '~/study/*'
```

Check the members of a {ref}`repository group <config-groups>` with `--group`:

```console
$ vcspull status --group web
```

## Detailed status

Add the path, the branch, and both counts with `--detailed` or `-d`:

```vcspull-console
$ vcspull status --detailed django
~ django: behind by 1
  Path: ~/code/django
  Branch: main
  Ahead/Behind: 0/1

Summary: 1 repositories, 1 exist, 0 missing
```

## JSON output

Export status information as JSON for automation and monitoring:

```console
$ vcspull status --json flask tiktoken
```

Output format:

```json
[
  {
    "reason": "status",
    "name": "flask",
    "alias": null,
    "path": "~/code/flask",
    "workspace_root": "~/code/",
    "exists": true,
    "is_git": true,
    "vcs": "git",
    "position": {
      "revision": "3b8a1f2c9d0e4b5a6c7d8e9f0a1b2c3d4e5f6a7b",
      "ref_name": "main",
      "ref_kind": "branch",
      "follows": true,
      "mixed": false,
      "switched": false
    },
    "target_position": {
      "revision": "3b8a1f2c9d0e4b5a6c7d8e9f0a1b2c3d4e5f6a7b",
      "ref_name": "main",
      "ref_kind": "branch",
      "follows": true,
      "mixed": false,
      "switched": false
    },
    "configured_target": false,
    "policy": {
      "drift": "follow",
      "dirty": "abort"
    },
    "drifted": false,
    "remote_changes": [],
    "errors": [],
    "clean": true,
    "branch": null,
    "ahead": 0,
    "behind": 0,
    "skip_reason": null
  },
  {
    "reason": "status",
    "name": "tiktoken",
    "alias": null,
    "path": "~/study/ai/tiktoken",
    "workspace_root": "~/study/ai/",
    "exists": false,
    "is_git": false,
    "vcs": null,
    "position": null,
    "target_position": null,
    "configured_target": false,
    "policy": null,
    "drifted": null,
    "remote_changes": [],
    "errors": [],
    "clean": null,
    "branch": null,
    "ahead": null,
    "behind": null,
    "skip_reason": null
  },
  {
    "reason": "summary",
    "total": 2,
    "exists": 1,
    "missing": 1,
    "clean": 1,
    "dirty": 0,
    "skipped": 0,
    "duration_ms": 4
  }
]
```

Each status entry includes:
- `reason`: Always `"status"` for repository entries, `"summary"` for the final summary
- `name`: Repository name
- `alias`: Configured {ref}`repository alias <config-aliases>`, or `null` when
  unset
- `path`: Full filesystem path
- `workspace_root`: Configuration section this repo belongs to
- `exists`: Whether the directory exists
- `is_git`: Whether the checkout is a Git repository
- `vcs`: Detected checkout backend (`"git"`, `"hg"`, `"svn"`, or `null`)
- `position`, `target_position`: Current and resolved checkout position objects (`null` when missing or unavailable)
- `configured_target`: Whether `working_copy` is explicitly configured
- `policy`: Effective `drift` and `dirty` policy (`null` when missing)
- `drifted`: Whether `position` differs from `target_position`. It is `null` if
  either is unknown, such as a tag that has not been fetched
- `remote_changes`: The remote URLs that `sync` will change, as text
- `errors`: List of `{"step", "message"}` for each check that failed
- `clean`: Whether there are no uncommitted changes (`null` if missing or unknown)
- `branch`: Current branch (only with `--detailed`, otherwise `null`)
- `ahead`, `behind`: Commits that only the checkout has, and commits that only
  `target_position` has (`null` if missing, unknown, or not Git)
- `skip_reason`: Why a {ref}`condition <config-conditions>` keeps the entry from
  applying on this machine, or `null`. Such an entry counts as `skipped` in the
  summary, not as `missing`, and vcspull looks no further into its checkout than
  `exists`, `is_git`, and `vcs`

Filter with [jq] to find missing repositories:

```console
$ vcspull status --json \
    | jq '.[] | select(.reason == "status" and .exists == false and .skip_reason == null)'
```

Or extract just the summary:

```console
$ vcspull status --json | jq '.[] | select(.reason == "summary")'
```

## NDJSON output

For one JSON object per line, use `--ndjson`. The lines come once every check is done:

```console
$ vcspull status --ndjson flask tiktoken
```

```vcspull-output
{"reason": "status", "name": "flask", "alias": null, "path": "~/code/flask", "workspace_root": "~/code/", "exists": true, "is_git": true, "vcs": "git", "position": {"revision": "3b8a1f2c9d0e4b5a6c7d8e9f0a1b2c3d4e5f6a7b", "ref_name": "main", "ref_kind": "branch", "follows": true, "mixed": false, "switched": false}, "target_position": {"revision": "3b8a1f2c9d0e4b5a6c7d8e9f0a1b2c3d4e5f6a7b", "ref_name": "main", "ref_kind": "branch", "follows": true, "mixed": false, "switched": false}, "configured_target": false, "policy": {"drift": "follow", "dirty": "abort"}, "drifted": false, "remote_changes": [], "errors": [], "clean": true, "branch": null, "ahead": 0, "behind": 0, "skip_reason": null}
{"reason": "status", "name": "tiktoken", "alias": null, "path": "~/study/ai/tiktoken", "workspace_root": "~/study/ai/", "exists": false, "is_git": false, "vcs": null, "position": null, "target_position": null, "configured_target": false, "policy": null, "drifted": null, "remote_changes": [], "errors": [], "clean": null, "branch": null, "ahead": null, "behind": null, "skip_reason": null}
{"reason": "summary", "total": 2, "exists": 1, "missing": 1, "clean": 1, "dirty": 0, "skipped": 0, "duration_ms": 4}
```

Process line-by-line:

```console
$ vcspull status --ndjson \
    | jq -r 'select(.reason == "status" and .exists == false and .skip_reason == null) | .name'
```

## Use cases

Monitor missing repositories:

```console
$ vcspull status --json \
    | jq -r '.[] | select(.reason == "status" and .exists == false and .skip_reason == null) | .name'
```

Check which repositories need {ref}`syncing <cli-sync>`:

```console
$ vcspull sync --dry-run --fetch --all
```

Generate reports:

```console
$ vcspull status --json > workspace-status-$(date +%Y%m%d).json
```

## Concurrency

`vcspull status` inspects repositories concurrently by default (capped at twice
the CPU count, up to 32 workers), showing live progress on interactive terminals
and recording `duration_ms` in `--json` and `--ndjson` summaries. Tune the
worker ceiling with `--max-concurrent`, or run checks one repository at a time
with `--no-concurrent` (`--sequential`, which omits `duration_ms` from the
summary):

```console
$ vcspull status --max-concurrent 8
```

```console
$ vcspull status --no-concurrent
```

A check that takes longer than 60 seconds, for example on a network drive that is
gone, is reported as `no answer within 60 seconds`. Choose another limit with
`--timeout`:

```console
$ vcspull status --timeout 5
```

## Choosing configuration files

By default, `status` unions every active {ref}`configuration scope <config-scopes>`.
Specify a single configuration file with `--file` (`-f`):

```console
$ vcspull status --file ~/projects/.vcspull.yaml
```

Skip ancestor `.vcspull.*` project configs with `--no-project`
(`VCSPULL_NO_PROJECT=1`):

```console
$ vcspull status --no-project
```

## Workspace filtering

Filter repositories by workspace root with `-w/--workspace` or `--workspace-root`:

```console
$ vcspull status --workspace ~/code/
```

## Color output

Control colored output with `--color`:

- `--color auto` (default): Use colors if outputting to a terminal
- `--color always`: Always use colors
- `--color never`: Never use colors

The [`NO_COLOR`](https://no-color.org/) environment variable is also
respected.

[jq]: https://jqlang.github.io/jq/
