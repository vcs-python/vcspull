(cli-search)=

# vcspull search

The `vcspull search` command looks up repositories across your vcspull
{ref}`configuration <configuration>` with an
[rg](https://github.com/BurntSushi/ripgrep)-like query syntax. Queries are regex by default, can
scope to specific fields, and can emit structured JSON for automation.

```{image} ../_static/demos/asciinema/vcspull-search.gif
:alt: vcspull search narrowing a set of repositories to matches
:width: 100%
:loading: lazy
```

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: search
```

## Basic usage

The outputs on this page come from this `~/.vcspull.yaml`:

```yaml
~/code/:
  django:
    repo: git+https://github.com/django/django.git
    groups: [web]
~/work/libtmux/:
  docs:
    repo: git+https://github.com/tmux-python/libtmux-docs.git
    alias: libtmux-docs
  assets:
    repo: git+https://github.com/tmux-python/libtmux-assets.git
    alias: libtmux-assets
```

Search all fields (name, {ref}`alias <config-aliases>`, path, url, workspace)
with regex:

```vcspull-console
$ vcspull search django
• django → ~/code/django
  url: git+https://github.com/django/django.git
```

## Field-scoped queries

Target specific fields with prefixes:

```vcspull-console
$ vcspull search name:django url:github
• django → ~/code/django
  url: git+https://github.com/django/django.git
```

Available field prefixes:
- `name:`
- `alias:`
- `path:`
- `url:`
- `workspace:` (alias: `root:` or `ws:`)

```vcspull-console
$ vcspull search alias:libtmux
• docs (alias libtmux-docs) → ~/work/libtmux/docs
• assets (alias libtmux-assets) → ~/work/libtmux/assets
```

Terms do not match {ref}`repository groups <config-groups>`. To search inside a
group, add `--group`:

```console
$ vcspull search --group web url:github
```

The group needs a query. To see everything in it, use
{ref}`vcspull list --group <cli-list>`.

Limit unscoped query terms to specific fields with `--field` (repeatable or
comma-separated):

```console
$ vcspull search --field name,url django
```

```console
$ vcspull search --field name --field workspace ai
```

## Literal and whole-word matches

A query that is not a valid regular expression is an error, and `search` exits 1.
Use `--fixed-strings` (`-F`) to match the text as it is:

```console
$ vcspull search --fixed-strings 'git+https://github.com/org/repo.git'
```

Use `--word-regexp` to require whole-word boundaries (`\b...\b`) around each
pattern:

```console
$ vcspull search --word-regexp git
```

## Case handling

`-i/--ignore-case` forces case-insensitive matching. `-S/--smart-case` matches
case-insensitively unless your query includes uppercase characters.

```console
$ vcspull search --smart-case Django
```

## Boolean matching

By default all terms must match. Use `--any` to match if *any* term matches:

```console
$ vcspull search --any django flask
```

Invert matches with `-v/--invert-match`:

```console
$ vcspull search --invert-match --fixed-strings github
```

## JSON output

Emit matches as JSON for automation:

```console
$ vcspull search --json django
```

Output format:

```json
[
  {
    "name": "django",
    "alias": null,
    "url": "git+https://github.com/django/django.git",
    "path": "~/code/django",
    "workspace_root": "~/code/",
    "groups": [
      "web"
    ],
    "skip_reason": null,
    "matched_fields": [
      "name",
      "path",
      "url"
    ]
  }
]
```

Use NDJSON for streaming:

```console
$ vcspull search --ndjson django
```

## Choosing configuration files and workspace filtering

By default, `search` unions every active {ref}`configuration scope <config-scopes>`.
Replace the stack with a single file via `--file` (`-f`), or skip ancestor
project configs with `--no-project` (`VCSPULL_NO_PROJECT=1`):

```console
$ vcspull search --file ~/projects/.vcspull.yaml django
```

```console
$ vcspull search --no-project django
```

Restrict candidate repositories to a workspace root before matching queries with
`--workspace` (`-w` / `--workspace-root`), including glob patterns:

```console
$ vcspull search --workspace '~/study/*' tiktoken
```

The filter needs a query. Without one, `search` says so and exits 2.

## Color output

Matched substrings are highlighted when color is enabled. Control color mode
with `--color`:

- `--color auto` (default): Use colors when writing to a terminal
- `--color always`: Always emit ANSI color escapes
- `--color never`: Disable color escapes

The [`NO_COLOR`](https://no-color.org/) environment variable is also respected.
