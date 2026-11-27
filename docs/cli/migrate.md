(cli-migrate)=

# vcspull migrate

`vcspull migrate` rewrites {ref}`configuration files <configuration>` to the
current layout: per-repository `rev` goes in the `options:` block, and
`shallow` and `depth` go in the `git_options:` block. By default it prints the
proposed changes; apply them in place with `--write`.

These keys shipped at the entry root in vcspull v1.61.0, and `shallow` and
`depth` later lived under `options:`. Both older forms are still read, but
{ref}`cli-sync` warns when it encounters them. Migrating clears the warning
and keeps configs on the supported layout.

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: migrate
```

## What gets migrated

For each repository entry, a top-level `rev` moves under `options:`, and
`shallow` or `depth`, whether at the top level or under `options:`, moves under
`git_options:`. A value already in the destination block wins, and `depth`
takes precedence over `shallow`. An `options:` block left empty is removed.
Entries already on the current layout, string shorthands, and unrelated keys
are left untouched.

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
    repo: git+https://github.com/pallets/flask.git
    options:
      rev: v3.0.0
    git_options:
      shallow: true
```

## Writing changes

Preview the rewrite first:

```console
$ vcspull migrate --file ~/.vcspull.yaml
```

Then add `--write` to persist it:

```console
$ vcspull migrate \
    --file ~/.vcspull.yaml \
    --write
```

Use `--all` to iterate over the default search locations: the current working
directory, `~/.vcspull.*`, and the
[XDG](https://standards.freedesktop.org/basedir-spec/basedir-spec-latest.html)
configuration directory.

```console
$ vcspull migrate --all --write
```

Migration is idempotent—running it again on an already-migrated file makes no
changes.

## See also

- {ref}`configuration` — the `options:` and `git_options:` blocks.
- {ref}`migration` — the deprecation notes for the older forms.
