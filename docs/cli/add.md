(cli-add)=

# vcspull add

The `vcspull add` command registers a single repository in your
{ref}`configuration <configuration>`. Point it at a checkout on disk and it
reads the details out of the directory; give it a repository URL and it records
the entry without cloning anything, leaving the working tree to
{ref}`vcspull sync <cli-sync>`. Either way it merges duplicate workspace roots
by default and prompts before writing unless you pass `--yes`.

```{note}
This command replaces the old `vcspull import <name> <url>` of v1.36 to v1.39.
For bulk scanning of local repositories, see {ref}`cli-discover`.
For bulk import from remote services ([GitHub](https://github.com),
[GitLab](https://gitlab.com), etc.), see {ref}`cli-import`.
```

```{image} ../_static/demos/asciinema/vcspull-add.gif
:alt: vcspull add registering a repository from its checkout
:width: 100%
:loading: lazy
```

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: add
```

## Basic usage

The examples on this page start from this `~/.vcspull.yaml`:

```yaml
~/code/:
  django:
    repo: git+https://github.com/django/django.git
~/work/libtmux/:
  assets:
    repo: git+https://github.com/tmux-python/libtmux-assets.git
```

Point to an existing checkout to add it under its parent workspace:

```vcspull-console
$ vcspull add ~/study/python/pytest-docker
Found new repository to import:
  + pytest-docker (https://github.com/avast/pytest-docker)
  • workspace: ~/study/python/
  ↳ path: ~/study/python/pytest-docker
? Import this repository? [y/N]: y
✓ Successfully added 'pytest-docker' (git+https://github.com/avast/pytest-docker) to ~/.vcspull.yaml under '~/study/python/'.
```

The parent directory (`~/study/python/` in this example) becomes the workspace
root. vcspull shortens paths under `$HOME` to `~/...` in its log output so the
preview stays readable.

## Declaring a repository you have not cloned

Pass a repository URL instead of a path when you want the entry in your
configuration but do not have the code yet:

```vcspull-console
$ vcspull add https://github.com/pallets/flask.git
Found new repository to import:
  + flask (https://github.com/pallets/flask.git)
  • workspace roots in ~/.vcspull.yaml:
      1) ~/code/ (default)
      2) ~/work/libtmux/
? Import this repository? [y/N/1-2]: y
  • workspace: ~/code/
  ↳ path: ~/code/flask
✓ Successfully added 'flask' (git+https://github.com/pallets/flask.git) to ~/.vcspull.yaml under '~/code/'.
```

The repository name comes from the URL — `flask` here — unless you pass
`--name`. A URL with no path to name, such as `https://host/.git`, stops with an
error asking for `--name`. Nothing is fetched: the entry lands in your
configuration and {ref}`vcspull sync <cli-sync>` clones it the next time you run
it.

A Mercurial or Subversion URL needs its prefix, `hg+` or `svn+`:

```console
$ vcspull add svn+https://svn.example.org/flask/trunk
```

Because there is no parent directory to infer a workspace from, vcspull offers
the workspace roots your configuration already declares. Answering `y` accepts
the default, answering with a number picks a different root, and `--workspace`
names one outright and skips the list. When the configuration declares no roots
yet, the current directory becomes the workspace. The workspace and path are
reported once your answer settles them, so what you see named is the section the
entry is written under.

### Pinning a revision from the URL

A [pip-style][pip vcs url] revision on a `git+` URL is recorded as
`working_copy.rev` rather than kept in the URL:

```console
$ vcspull add git+https://github.com/pallets/flask.git@v1.0
```

That stores `flask` with `rev: v1.0`. Because `--pin` records the same field,
passing both is an error. Only `git+` URLs carry a revision this way — on a
plain `https://` or scp-style URL the revision cannot be told apart from the
path, so vcspull asks you to pass `--pin` instead of recording a URL that will
not clone.

A directory on disk always wins. If the argument names something that exists,
vcspull treats it as a path even when the same text would also parse as a URL.

## Aliases and attaching to configured entries

Pass `--alias HANDLE` to record an extra command-line handle alongside the
repository's `name` without changing its checkout directory (see
{ref}`config-aliases` for allowed characters and matching rules):

```vcspull-console
$ vcspull add ~/study/python/docs --alias python-docs --yes
Found new repository to import:
  + docs (https://github.com/python/cpython-docs.git)
  • workspace: ~/study/python/
  ↳ path: ~/study/python/docs
? Import this repository with alias 'python-docs'? [y/N]: y (auto-confirm)
✓ Successfully added 'docs' (git+https://github.com/python/cpython-docs.git) to ~/.vcspull.yaml under '~/study/python/' with alias 'python-docs'.
```

When the path you pass already resolves to a configured destination,
`vcspull add PATH --alias HANDLE` attaches `alias: HANDLE` to the strongest
definition of it in place, keeping key order and every other setting untouched:

```vcspull-console
$ vcspull add ~/work/libtmux/assets --alias libtmux-assets --yes
Found configured repository to alias:
  + assets (git+https://github.com/tmux-python/libtmux-assets.git)
  • workspace: ~/work/libtmux/
  ↳ path: ~/work/libtmux/assets
  • file: ~/.vcspull.yaml
? Attach alias 'libtmux-assets' to this repository? [y/N]: y (auto-confirm)
✓ Attached alias 'libtmux-assets' to 'assets' in ~/.vcspull.yaml under '~/work/libtmux/'.
```

Before prompting, an attach checks that one unambiguous user (or `--file`)
definition owns the directory, that the entry is unpinned and does not already
have an alias, that you do not combine the attach with entry-modifying flags
(`--pin`, `--depth`, `--shallow`, `--name`, `--workspace`, or a different
`--url`), and that rendering and reloading the file changes only that entry's
`alias`. See {ref}`config-aliases-writing` for the full refusal table.

## Overriding detected information

### Choose a different name

Override the derived repository name with `--name` when the directory name
isn't the label you want stored in the configuration:

```console
$ vcspull add ~/study/python/pytest-docker --name docker-pytest
```

`sync` then clones to `~/study/python/docker-pytest` and leaves the checkout you named
alone. `add` says so when the two paths differ, also with `--workspace`. Move the
checkout there to keep using it.

`--name` is required, rather than optional, when a URL carries no path segment
to name — vcspull stops instead of writing an entry you could not address:

```console
$ vcspull add https://git.example.com/.git --name internal-tools
```

### Override the remote URL

vcspull reads the [Git](https://git-scm.com/) `origin` remote automatically. Supply `--url` when you
need to register a different remote or when the checkout does not have one yet:

```console
$ vcspull add ~/study/python/example --url https://github.com/org/example
```

`--url` accompanies a path. When the argument is already a URL, pass it once and
leave `--url` off — supplying both is ambiguous, so vcspull stops rather than
guessing which one you meant.

URLs follow [pip's VCS format][pip vcs url]; vcspull inserts the `git+` prefix
for HTTPS URLs so the resulting configuration matches
{ref}`vcspull fmt <cli-fmt>` output.

### Select a workspace explicitly

The workspace defaults to the checkout's parent directory, or — when you add by
URL — to the first workspace root your configuration declares. Pass
`--workspace`/`--workspace-root` to store the repository under a different
section:

```console
$ vcspull add ~/scratch/tmp-project --workspace ~/projects/python/
```

Naming a workspace also skips the list of declared roots you would otherwise be
offered when adding by URL:

```console
$ vcspull add https://github.com/pallets/flask.git --workspace ~/code/
```

### Record a revision or clone depth

By default an entry tracks its remote's default branch and clones with full
history. Three flags change that, and each one costs you something in exchange.

Pin the entry to a fixed commit, tag, or branch with `--pin`, which records
{ref}`working_copy.rev <config-pin>`. The repository stops following its branch until
you change the pin:

```console
$ vcspull add ~/study/python/flask --pin v3.0.0
```

`--shallow` records `git.depth: 1`, so {ref}`vcspull sync <cli-sync>`
clones with `--depth 1`. That trades git history for disk and time — useful
across many repositories, awkward if you later need `git log` or `git bisect`.
An already-shallow checkout is detected without the flag; this forces it on:

```console
$ vcspull add ~/study/python/django --shallow
```

When depth 1 is too little, `--depth N` keeps a window of history instead.
It overrides `--shallow` when both are given:

```console
$ vcspull add ~/study/python/django --depth 50
```

## Confirmation and dry runs

`vcspull add` asks for confirmation before writing. Use `--yes` to skip the
prompt in automation, or `--dry-run`/`-n` to preview the changes without
modifying any files:

```console
$ vcspull add ~/study/python/pytest-docker --dry-run
```

Dry runs still show duplicate merge diagnostics so you can see what would
change.

`--yes` answers both prompts for you — the confirmation and, when adding by URL,
the workspace-root list — which is what you want from a script:

```console
$ vcspull add https://github.com/pallets/flask.git \
    --workspace ~/code/ \
    --yes
```

Without `--yes`, `vcspull add` asks only at a terminal. In a script, a pipe such
as `yes | vcspull add`, or a CI job, it writes nothing, says so on standard
error, and exits 1. It leaves standard input unread, so a shell loop keeps its
list.

## Choosing configuration files

vcspull resolves configuration from several scopes at once — system, user,
and the `.vcspull.*` files above your working directory. See
{ref}`config-scopes` for the full order.

`add` writes to your home file, such as `~/.vcspull.yaml`. If you have none, see
{ref}`config-scopes-writing` for the file it edits or creates. Project containment applies
to
`./.vcspull.yaml`: writing an entry outside the current directory or modifying
an existing escaping `./.vcspull.yaml` requires `-f` / `--file` (such as
`--file ~/.vcspull.yaml`). Pass `--no-project` to ignore ancestor project files
when checking handle collisions.

Specify a file explicitly with `-f/--file`:

```console
$ vcspull add ~/study/python/pytest-docker \
    --file ~/configs/python.yaml
```

## Repositories that are already listed

If the file already has an entry for that checkout, `add` says where it is and
leaves the file alone:

```vcspull-console
$ vcspull add ~/code/django
'django' is already in ~/.vcspull.yaml, under '~/code/', with the URL git+https://github.com/django/django.git. Nothing to add.
```

An entry with another name can have the checkout too, if its `path:` points there. It
counts in each of your files, and `add` names it:

```vcspull-output
~/code/django is already in ~/.vcspull.yaml as 'web', under '~/code/', with the URL git+https://github.com/django/django.git. Nothing to add.
```

If you asked to record something that the entry does not have, such as another
`--url`, `--pin`, or `--depth`, `add` names it, changes nothing, and exits 1. Edit
the entry by hand.

`add` never replaces an entry with a {ref}`pin <config-pin>` on it.

A {ref}`stronger file <config-scopes>`, such as the one of the project you are in, can
have the same entry with another URL. The new entry then applies only outside of that
project, and `add` says so before it asks:

```vcspull-output
! 'flask' has no effect here: ~/work/.vcspull.yaml overrides it, with the URL git+https://github.com/pallets/flask.git
```

If a workspace root is written twice in the file, `add` merges the two and says so.
Pass `--no-merge` to keep both; each is then reported as a warning:

```console
$ vcspull add ~/study/python/pytest-docker --no-merge
```

## After adding repositories

1. Run {ref}`vcspull fmt <cli-fmt>` with `--write` to normalize your
   configuration.
2. Run {ref}`vcspull list <cli-list>` to verify the new entry.
3. Run {ref}`vcspull sync <cli-sync>` to clone or update the working tree.

## Migration from the old vcspull import

The `vcspull import <name> <url>` command from v1.36 to v1.39 has been replaced
by `vcspull add`:

```diff
- $ vcspull import flask https://github.com/pallets/flask.git -c ~/.vcspull.yaml
+ $ vcspull add https://github.com/pallets/flask.git --file ~/.vcspull.yaml
```

Key differences:

- `vcspull add` derives the name from the URL, or from the directory when you
  add a checkout, unless you pass `--name`.
- The workspace comes from the checkout's parent directory, or from the
  workspace roots your configuration declares when you add by URL; use
  `--workspace` to override either.
- Use `--url` to record a remote when a checkout does not have one.

If you tried this migration between v1.43.0 and v1.65.0, it did not work: `add`
required the repository to be checked out already, so a URL — or a path you had
not cloned — stopped with `Repository path ... does not exist`. Passing the URL
straight to `add`, as above, now does what the old command did.

```{note}
Starting with v1.55, `vcspull import` is a *different* command that bulk-imports
repositories from remote services (GitHub, GitLab, etc.). See {ref}`cli-import`
for details.
```

[pip vcs url]: https://pip.pypa.io/en/stable/topics/vcs-support/
