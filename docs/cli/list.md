(cli-list)=

# vcspull list

The `vcspull list` command displays configured repositories from your vcspull
{ref}`configuration files <configuration>`. Use this introspection command to
verify your configuration,
filter repositories by patterns, and export structured data for automation.

```{image} ../_static/demos/asciinema/vcspull-list.gif
:alt: vcspull list showing configured repositories
:width: 100%
:loading: lazy
```

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: list
```

## Basic usage

The outputs on this page come from this `~/.vcspull.yaml`:

```yaml
~/study/ai/:
  tiktoken:
    repo: git+https://github.com/openai/tiktoken.git
    worktrees:
      - dir: tiktoken-0.7.0
        tag: 0.7.0
~/code/:
  flask:
    repo: git+https://github.com/pallets/flask.git
    groups: [web]
  flask-sqlalchemy:
    repo: git+https://github.com/pallets-eco/flask-sqlalchemy.git
```

List all configured repositories:

```vcspull-console
$ vcspull list
• tiktoken → ~/study/ai/tiktoken
• flask → ~/code/flask
• flask-sqlalchemy → ~/code/flask-sqlalchemy
```

## Filtering repositories

Name repositories by name, {ref}`alias <config-aliases>`, path, or URL, with
{mod}`fnmatch` patterns if you like. An aliased entry prints `(alias HANDLE)` after
its name:

```vcspull-console
$ vcspull list 'flask*'
• flask → ~/code/flask
• flask-sqlalchemy → ~/code/flask-sqlalchemy
```

Give several terms to list what any of them selects:

```console
$ vcspull list django '~/study/*' 'git+https://github.com/pallets/*'
```

A term that selects nothing is named on standard error. {ref}`cli-sync`,
{ref}`cli-status`, and {ref}`cli-worktree` take the same terms.

List the members of a {ref}`repository group <config-groups>` with `--group`:

```console
$ vcspull list --group web
```

## Tree view

Group repositories by workspace root with `--tree`:

```vcspull-console
$ vcspull list --tree

~/code/
  • flask → ~/code/flask
  • flask-sqlalchemy → ~/code/flask-sqlalchemy

~/study/ai/
  • tiktoken → ~/study/ai/tiktoken
```

```{image} ../_static/demos/asciinema/vcspull-list-tree.gif
:alt: vcspull list grouping repositories by workspace
:width: 100%
:loading: lazy
```

## Including worktrees

Include configured {ref}`Git worktrees <cli-worktree>` beneath their parent
repository with `--include-worktrees`:

```vcspull-console
$ vcspull list --include-worktrees
• tiktoken → ~/study/ai/tiktoken
    └─ tag:0.7.0 → tiktoken-0.7.0
• flask → ~/code/flask
• flask-sqlalchemy → ~/code/flask-sqlalchemy
```

Combine with `--tree` to nest worktrees under each workspace root:

```vcspull-console
$ vcspull list --tree --include-worktrees

~/code/
  • flask → ~/code/flask
  • flask-sqlalchemy → ~/code/flask-sqlalchemy

~/study/ai/
  • tiktoken → ~/study/ai/tiktoken
      └─ tag:0.7.0 → tiktoken-0.7.0
```

With `--json` or `--ndjson`, each configured worktree emits a structured object
immediately after its parent repository:

```json
{
  "type": "worktree",
  "parent_repo": "tiktoken",
  "dir": "tiktoken-0.7.0",
  "ref_type": "tag",
  "ref_value": "0.7.0"
}
```

## JSON output

Export repository information as JSON for automation and tooling:

```console
$ vcspull list --json
```

Output format:

```json
[
  {
    "name": "tiktoken",
    "alias": null,
    "url": "git+https://github.com/openai/tiktoken.git",
    "path": "~/study/ai/tiktoken",
    "workspace_root": "~/study/ai/",
    "groups": [],
    "skip_reason": null
  },
  {
    "name": "flask",
    "alias": null,
    "url": "git+https://github.com/pallets/flask.git",
    "path": "~/code/flask",
    "workspace_root": "~/code/",
    "groups": [
      "web"
    ],
    "skip_reason": null
  },
  {
    "name": "flask-sqlalchemy",
    "alias": null,
    "url": "git+https://github.com/pallets-eco/flask-sqlalchemy.git",
    "path": "~/code/flask-sqlalchemy",
    "workspace_root": "~/code/",
    "groups": [],
    "skip_reason": null
  }
]
```

The `workspace_root` field shows which configuration section the repository
belongs to, matching the keys in your `.vcspull.yaml` file. `skip_reason` says
why a {ref}`condition <config-conditions>` keeps the entry from applying on this
machine, and is `null` when it applies.

Filter JSON output with tools like [jq]:

```console
$ vcspull list --json | jq '.[] | select(.workspace_root | contains("study"))'
```

## NDJSON output

For streaming and line-oriented processing, use `--ndjson`:

```console
$ vcspull list --ndjson
```

```vcspull-output
{"name": "tiktoken", "alias": null, "url": "git+https://github.com/openai/tiktoken.git", "path": "~/study/ai/tiktoken", "workspace_root": "~/study/ai/", "groups": [], "skip_reason": null}
{"name": "flask", "alias": null, "url": "git+https://github.com/pallets/flask.git", "path": "~/code/flask", "workspace_root": "~/code/", "groups": ["web"], "skip_reason": null}
{"name": "flask-sqlalchemy", "alias": null, "url": "git+https://github.com/pallets-eco/flask-sqlalchemy.git", "path": "~/code/flask-sqlalchemy", "workspace_root": "~/code/", "groups": [], "skip_reason": null}
```

Each line is a complete JSON object, making it ideal for:
- Processing large configurations line-by-line
- Streaming data to other tools
- Parsing with simple line-based tools

```console
$ vcspull list --ndjson | grep 'study' | jq -r '.name'
```

## Choosing configuration files

By default, `list` unions every configuration scope in effect: system, your
[XDG](https://standards.freedesktop.org/basedir-spec/basedir-spec-latest.html)
config directory, `~/.vcspull.yaml`, and any `.vcspull.*` file above your
working directory. See {ref}`config-scopes` for the resolution order, or run
{ref}`vcspull config ls <cli-config>` to see what applies where you are
standing.

Specify a custom config file with `--file` (`-f`):

```console
$ vcspull list --file ~/projects/.vcspull.yaml
```

Skip ancestor `.vcspull.*` project configs with `--no-project` (or export
`VCSPULL_NO_PROJECT=1`):

```console
$ vcspull list --no-project
```

## Workspace filtering

Filter repositories by workspace root with `-w/--workspace/--workspace-root`:

```vcspull-console
$ vcspull list --workspace ~/code/
• flask → ~/code/flask
• flask-sqlalchemy → ~/code/flask-sqlalchemy
```

Globbing is supported, so you can target multiple related workspaces:

```console
$ vcspull list --workspace '*/work/*'
```

The workspace filter combines with pattern filters and structured output flags,
allowing you to export subsets of your configuration quickly.

## Color output

Control colored output with `--color`:

- `--color auto` (default): Use colors if outputting to a terminal
- `--color always`: Always use colors
- `--color never`: Never use colors

The [`NO_COLOR`](https://no-color.org/) environment variable is also
respected.

[jq]: https://jqlang.github.io/jq/
