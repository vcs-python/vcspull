(cli-status)=

# vcspull status

The `vcspull status` command checks the health of configured repositories,
showing which repositories exist on disk, which are missing, and their native
checkout state. It compares local metadata with your
{ref}`configuration <configuration>` without fetching or changing a checkout.

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: status
```

## Basic usage

Check the status of all configured repositories:

```vcspull-console
$ vcspull status
✗ django-extensions: missing
✗ tiktoken: missing
✓ flask: up to date
✓ django: up to date

Summary: 4 repositories, 2 exist, 2 missing
```

The command shows:

- Repository name
- Whether the checkout exists on disk (`missing`)
- The native working-copy state (`up to date`, `dirty`, or unavailable)
- Whether the configured target resolves to the checked-out revision

## Configured target drift

Status uses each backend's native position and target resolution. Different
branch or tag names at the same Git object ID match. A missing local target
stays unknown; status does not fetch to resolve it. Subversion reports URL,
mixed-revision, and switched-subtree facts as well as the root revision.

JSON and NDJSON include `position`, `target_position`, `policy`, `drifted`, and
ordered inspection `errors`. `drifted` is `true`, `false`, or `null` when
available metadata cannot establish a match. A failed dirty-state inspection
also leaves `clean` as `null`. A checkout whose VCS differs from its configured
backend reports a configuration error.

`sync.drift: warn` leaves the checkout untouched; status reports its drift.
Sync previews apply the same keep/warn policy and retain the observed and
target revisions. Previewing `dirty: discard` describes the required `--yes`
authorization without discarding anything.

## Filtering repositories

Filter repositories using {mod}`fnmatch`-style patterns against repository
names and {ref}`aliases <config-aliases>` (aliased entries print `(alias
HANDLE)` after the name):

```vcspull-console
$ vcspull status 'django*'
✗ django-extensions: missing
✓ django: up to date

Summary: 2 repositories, 1 exist, 1 missing
```

Multiple patterns are supported:

```console
$ vcspull status django flask requests
```

Check the members of a {ref}`repository group <config-groups>` with `--group`:

```console
$ vcspull status --group web
```

## Detailed status

Show additional information with `--detailed` or `-d`:

```vcspull-console
$ vcspull status --detailed
✗ django-extensions: missing
  Path: ~/code/django-extensions
✗ tiktoken: missing
  Path: ~/study/ai/tiktoken
✓ django: dirty
  Path: ~/code/django
  Branch: main
  Ahead/Behind: 0/0
✓ flask: up to date
  Path: ~/code/flask
  Branch: main
  Ahead/Behind: 0/0

Summary: 4 repositories, 2 exist, 2 missing
```

This mode shows the full path, active branch, and divergence counters (`ahead`
and `behind`) relative to the tracked upstream. If the working tree has
uncommitted changes the headline reports `dirty` and the JSON payloads set
`clean` to `false`.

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
    "errors": [],
    "clean": null,
    "branch": null,
    "ahead": null,
    "behind": null,
    "skip_reason": null
  },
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
    "errors": [],
    "clean": true,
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
- `drifted`: Whether `position` differs from `target_position` (`null` when unknown)
- `errors`: List of `{"step", "message"}` status or target-resolution diagnostics
- `clean`: Working tree cleanliness (`null` if missing or unavailable)
- `branch`: Current branch (populated only with `--detailed`, otherwise `null`)
- `ahead`, `behind`: Divergence counts relative to the upstream branch
  (populated only with `--detailed`, otherwise `null`)
- `skip_reason`: Why a {ref}`condition <config-conditions>` keeps the entry from
  applying on this machine, or `null`. Such an entry counts as `skipped` in the
  summary, not as `missing`, and vcspull looks no further into its checkout than
  `exists`, `is_git`, and `vcs`

Combine `--json` with `--detailed` to fill in `branch`, `ahead`, and `behind`.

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

For streaming output, use `--ndjson`:

```console
$ vcspull status --ndjson flask tiktoken
```

```vcspull-output
{"reason": "status", "name": "tiktoken", "alias": null, "path": "~/study/ai/tiktoken", "workspace_root": "~/study/ai/", "exists": false, "is_git": false, "vcs": null, "position": null, "target_position": null, "configured_target": false, "policy": null, "drifted": null, "errors": [], "clean": null, "branch": null, "ahead": null, "behind": null, "skip_reason": null}
{"reason": "status", "name": "flask", "alias": null, "path": "~/code/flask", "workspace_root": "~/code/", "exists": true, "is_git": true, "vcs": "git", "position": {"revision": "3b8a1f2c9d0e4b5a6c7d8e9f0a1b2c3d4e5f6a7b", "ref_name": "main", "ref_kind": "branch", "follows": true, "mixed": false, "switched": false}, "target_position": {"revision": "3b8a1f2c9d0e4b5a6c7d8e9f0a1b2c3d4e5f6a7b", "ref_name": "main", "ref_kind": "branch", "follows": true, "mixed": false, "switched": false}, "configured_target": false, "policy": {"drift": "follow", "dirty": "abort"}, "drifted": false, "errors": [], "clean": true, "branch": null, "ahead": null, "behind": null, "skip_reason": null}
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
$ vcspull status --json \
    | jq -r '.[] | select(.reason == "status" and .exists == false and .skip_reason == null) | .name' \
    | xargs vcspull sync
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
