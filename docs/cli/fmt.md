(cli-fmt)=

# vcspull fmt

`vcspull fmt` normalizes {ref}`configuration files <configuration>` so
directory keys and repository entries stay consistent. By default the formatter prints the proposed changes to
stdout. Apply the updates in place with `--write`.

When duplicate workspace roots are encountered, the formatter merges them into a
single section so repositories are never dropped. Prefer to review duplicates
without rewriting them? Pass `--no-merge` to leave the original sections in
place while still showing a warning.

```{image} ../_static/demos/asciinema/vcspull-fmt.gif
:alt: vcspull fmt previewing a normalized configuration
:width: 100%
:loading: lazy
```

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: fmt
```

## What gets formatted

The formatter normalizes unpinned entries:

- Expands string-only entries into verbose dictionaries using the `repo` key.
- Converts legacy `url` keys to `repo` for consistency with the rest of the
  tooling.
- Removes redundant self-aliases where `alias` equals the entry's own `name`
  (see {ref}`config-aliases-value`).
- Migrates legacy `options`, `<vcs>_options`, and top-level `rev` / `shallow` /
  `depth` settings into `working_copy`, `git` / `hg` / `svn` backend blocks, and
  entry-level `pin` fields (matching {ref}`vcspull migrate <cli-migrate>`).
- Sorts directory keys and repository names alphabetically to minimize diffs.
- Consolidates duplicate workspace roots into a single merged section while
  logging any conflicts.

```{warning}
Rewriting a YAML file writes `{a: b}` over several lines and removes blank lines.
{ref}`Comments <config-comments>` stay with their entries.
```

When a formatted file contains shared {ref}`repository aliases <config-aliases>`
or pinned entries with redundant self-aliases, `vcspull fmt` prints a `Notes`
section naming each entry without altering non-redundant aliases.

### Pinned entries

Repositories pinned for the `fmt` operation keep their form: no normalization and
no string-to-dict expansion. Their keys are still sorted. For example,
given this configuration:

```yaml
~/code/:
  pinned-dep:
    url: git+https://corp.example.com/team/pinned-dep.git
    pin:
      fmt: true
  libvcs: git+https://github.com/vcspull/libvcs.git
```

After `vcspull fmt --write`, only `libvcs` is normalized. The `pinned-dep` entry
keeps its original `url` key:

```yaml
~/code/:
  libvcs:
    repo: git+https://github.com/vcspull/libvcs.git
  pinned-dep:
    pin:
      fmt: true
    url: git+https://corp.example.com/team/pinned-dep.git
```

See {ref}`config-pin` for full pin configuration.

### Output styles

Without `--style`, `vcspull fmt` normalizes entries to `{repo: ...}` mappings.
Reach for `--style` when you want to convert repository entries between
{class}`~vcspull.types.ConfigStyle` forms (`concise`, `standard`, and
`verbose`). Pinned entries stay untouched in every style.

```{image} ../_static/demos/asciinema/vcspull-fmt-style.gif
:alt: vcspull fmt collapsing plain entries with --style concise
:width: 100%
:loading: lazy
```

Collapse plain entries to bare URL strings:

```console
$ vcspull fmt \
    --file ~/.vcspull.yaml \
    --style concise \
    --write
```

Entries carrying `alias`, {ref}`groups <config-groups>`, or
{ref}`if <config-conditions>` keep the mapping form without a warning,
because a bare URL string cannot hold any of them. Entries carrying other
configuration
(`working_copy`, `git`/`hg`/`svn` blocks, `shell_command_after`, custom remotes,
or a `vcs` declaration on an unprefixed URL) emit a warning and stay in mapping
form so fields are never discarded.

Expand entries with `vcs` and `remotes` (reading local Git remotes when the
checkout exists on disk, and omitting `remotes` on Subversion entries):

```console
$ vcspull fmt \
    --file ~/.vcspull.yaml \
    --style verbose \
    --write
```

Convert verbose or concise entries back to `{repo: ...}` while stripping
redundant `vcs` and matching single-`origin` `remotes` boilerplate and
preserving custom blocks or additional remotes:

```console
$ vcspull fmt \
    --file ~/.vcspull.yaml \
    --style standard \
    --write
```

For example:

```yaml
~/code/:
  libvcs: git+https://github.com/vcspull/libvcs.git
  vcspull:
    url: git+https://github.com/vcspull/vcspull.git
```

becomes:

```yaml
~/code/:
  libvcs:
    repo: git+https://github.com/vcspull/libvcs.git
  vcspull:
    repo: git+https://github.com/vcspull/vcspull.git
```

## Writing changes

Run the formatter in preview mode first to inspect the adjustments. Without `--file`,
it reads {ref}`the file that commands edit <config-scopes-writing>`:

```console
$ vcspull fmt --file ~/.vcspull.yaml
```

Then add `--write` (`-w`) to persist them back to disk:

```console
$ vcspull fmt \
    --file ~/.vcspull.yaml \
    --write
```

Use `--all` to format every configuration file across the active
{ref}`configuration scopes <config-scopes>`, weakest to strongest:
`/etc/vcspull/*.{yaml,yml,json}`, your user configuration directory,
`~/.vcspull.{yaml,yml,json}`, and ancestor `.vcspull.{yaml,yml,json}` project
files. Each formatted file is reported individually:

```console
$ vcspull fmt --all --write
```

Pass `--no-project` (`VCSPULL_NO_PROJECT=1`) to skip ancestor project files
(project files targeting paths outside their directory are skipped automatically
unless named with `--file`):

```console
$ vcspull fmt --all --no-project --write
```

Pair the formatter with {ref}`vcspull discover <cli-discover>` after scanning
the file system to keep newly added repositories ordered and normalized. Use
{ref}`vcspull migrate <cli-migrate>` with `--write` when entries pinned for
`fmt` also need legacy `options` migration.
