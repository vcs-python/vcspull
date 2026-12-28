(cli-config)=

# vcspull config

vcspull rarely reads just one file. `vcspull config ls` answers the question
that follows from that: standing here, which files are in effect, and which
one wins? Reach for it when `vcspull sync` picks up a repository you did not
expect, or skips a project file you did.

```{image} ../_static/demos/asciinema/vcspull-config.gif
:alt: vcspull config ls showing user and project configuration scopes
:width: 100%
:loading: lazy
```

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: config
```

## Reading the report

Suppose your `~/.vcspull.yaml` lists two repositories:

```yaml
~/code/:
  click:
    repo: git+https://github.com/pallets/click.git
~/work/proj/vendor/:
  flask:
    repo: git+https://github.com/pallets/flask.git
```

The project's `~/work/proj/.vcspull.yaml` lists one of them again:

```yaml
./vendor/:
  flask:
    repo: git+https://github.com/pallets/flask.git
```

In the project, `config ls` shows both files:

```vcspull-console
$ cd ~/work/proj
$ vcspull config ls
user     ~/.vcspull.yaml            2 repos (1 overridden)
project  ~/work/proj/.vcspull.yaml  1 repo

2 repositories in effect.
```

Rows run weakest to strongest, the same order
{ref}`the scopes resolve in <config-scopes>`. The count is what each file
declares; "overridden" is how many of those a nearer file replaced. The final
line is the total you will actually sync.

## Diagnosing a skipped project file

A discovered project config whose destinations resolve outside its own directory
is skipped during {ref}`scope resolution <config-scopes>`. `config ls` keeps it
visible in place rather than omitting it, so you can see why its entries are not
in effect:

```vcspull-output
user     ~/.vcspull.yaml                     2 repos
project  ~/work/proj/.vcspull.yaml           1 repo
project  ~/work/proj/escaping/.vcspull.yaml  1 repo (outside directory, skipped)

3 repositories in effect.
Skipped project configs target paths outside their directory; pass '-f FILE' or link them in user config.
```

## Ignoring the project scope

```console
$ vcspull config ls --no-project
```

Both `vcspull --no-project config ls` and `vcspull config ls --no-project`
work, or export `VCSPULL_NO_PROJECT=1` to omit ancestor project configs across
your shell session.

## Entries for other machines

When an entry has a {ref}`condition <config-conditions>` that does not match
this machine, its file's row counts it as `skipped here`, and a list below the
rows gives the reason. If the whole file has a condition that does not match, its
row gives the reason. {ref}`config-conditions-scopes` has an example of both.

## Auditing aliases

When any loaded {ref}`repository alias <config-aliases>` is shared across
entries, kept across a project redefinition, ignored on a project entry because
a user or system alias stays in effect, lost because a nearer file replaced the
entry without repeating `alias:`, or dropped in a duplicate workspace section,
`vcspull config ls` lists each case beneath the repository count. Here three
other files list the repositories in `~/work/libtmux/`:

```vcspull-console
$ cd ~/work/libtmux
$ vcspull config ls
user     ~/.config/vcspull/base.yaml   2 repos (2 overridden)
user     ~/.vcspull.yaml               3 repos
project  ~/work/libtmux/.vcspull.yaml  1 repo

4 repositories in effect.

shared handles (a term selects every entry listed):
  handle 'shared-lt'
    '~/study/tmux/manual' (alias, ~/.vcspull.yaml (user scope))
    '~/work/libtmux/libtmux-haskell' (alias, ~/.vcspull.yaml (user scope))

project aliases ignored because the entry keeps another alias:
  alias 'project-docs' ignored, alias 'libtmux-docs' kept
    '~/work/libtmux/docs' (alias, entry 'docs' under './', ~/work/libtmux/.vcspull.yaml (project scope))
    '~/work/libtmux/docs' (alias, entry 'docs' under '~/work/libtmux/', ~/.config/vcspull/base.yaml (user scope))

aliases lost because a nearer file replaced the entry:
  alias 'old-assets' lost
    '~/work/libtmux/assets' (alias, entry 'assets' under '~/work/libtmux/', ~/.config/vcspull/base.yaml (user scope))
    '~/work/libtmux/assets' (name, entry 'assets' under '~/work/libtmux/', ~/.vcspull.yaml (user scope))
```

An entry that lost a {ref}`group <config-groups-scopes>`, because a nearer file
states other groups for it, is listed in the same way.
