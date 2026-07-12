(cli-migrate)=

# vcspull migrate

`vcspull migrate` rewrites {ref}`configuration files <configuration>` into
checkout targets, backend options, and entry policy. It previews changes by
default; `--write` saves them.

```{image} ../_static/demos/asciinema/vcspull-migrate.gif
:alt: vcspull migrate previewing configuration schema changes
:width: 100%
:loading: lazy
```

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: migrate
```

## What gets migrated

| Legacy setting | Destination |
| --- | --- |
| `rev` or `options.rev` | `working_copy.rev` |
| `depth` or `options.depth` | `git.depth` |
| `shallow: true` or `options.shallow: true` | `git.depth: 1` |
| `git_options`, `hg_options`, `svn_options` | `git`, `hg`, `svn` |
| `options.pin`, `options.pin_reason`, `options.allow_overwrite` | Entry level |

Canonical values win over legacy values. Within legacy settings, backend
blocks win over `options`, which wins over top-level tuning. An explicit
depth wins over shallow cloning. A canonical target replaces the legacy
target as a whole, so migration cannot add a second ref selector.

Unknown `options` keys stop migration and name the configuration file,
workspace root, repository entry, and key. The file remains unchanged. Legacy
`shallow: true` settings on Mercurial (`hg`) and Subversion (`svn`) entries
(which earlier releases accepted as no-ops) are stripped with a warning so
large manifests migrate in one pass.

Given:

```yaml
~/code/:
  flask:
    repo: git+https://github.com/pallets/flask.git
    rev: v3.0.0
    shallow: true
```

`vcspull migrate --write` produces:

```yaml
~/code/:
  flask:
    git:
      depth: 1
    repo: git+https://github.com/pallets/flask.git
    working_copy:
      rev: v3.0.0
```

## Writing changes

Preview the rewrite first. Without `--file`, it reads
{ref}`the file that commands edit <config-scopes-writing>`:

```console
$ vcspull migrate --file ~/.vcspull.yaml
```

Then add `--write` (`-w`) to persist it:

```console
$ vcspull migrate \
    --file ~/.vcspull.yaml \
    --write
```

Use `--all` to migrate every configuration file across the active
{ref}`configuration scopes <config-scopes>`, weakest to strongest:
`/etc/vcspull/*.{yaml,yml,json}`, your user configuration directory,
`~/.vcspull.{yaml,yml,json}`, and ancestor `.vcspull.{yaml,yml,json}` project
files:

```console
$ vcspull migrate --all --write
```

Pass `--no-project` (`VCSPULL_NO_PROJECT=1`) to skip ancestor project files
(project files targeting paths outside their directory are skipped automatically
unless named with `--file`):

```console
$ vcspull migrate --all --no-project --write
```

One pass rewrites every legacy location, including entries pinned against `fmt`
or `import`. Repeating migration makes no changes.

## See also

- {ref}`configuration` — checkout targets and backend options.
- {ref}`migration` — upgrade examples.
