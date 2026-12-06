(cli-config)=

# vcspull config

vcspull rarely reads just one file. `vcspull config ls` answers the question
that follows from that: standing here, which files are in effect, and which
one wins? Reach for it when `vcspull sync` picks up a repository you did not
expect, or refuses one you did.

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

```vcspull-console
$ vcspull config ls
user     ~/.vcspull.yaml            2 repos (1 overridden)
project  ~/work/proj/.vcspull.yaml  1 repo

2 repositories in effect.
```

Rows run weakest to strongest, the same order
{ref}`the scopes resolve in <config-scopes>`. The count is what each file
declares; "overridden" is how many of those a nearer file replaced. The final
line is the total you will actually sync.

## Diagnosing a refusal

A project config that would check a repository out beyond its own directory
needs {ref}`trust <cli-trust>` before it loads. `config ls` shows it rather
than dropping it, and never prompts — this is the command you run *because*
something else refused:

```vcspull-output
user     ~/.vcspull.yaml                     2 repos
project  ~/work/proj/.vcspull.yaml           1 repo
project  ~/work/proj/escaping/.vcspull.yaml  1 repo (untrusted)

3 repositories in effect.
Untrusted configs are not loaded. Allow one with 'vcspull trust DIR'.
```

Pass `--trust-project` (or export `VCSPULL_YES=1`) to preview effective counts
as if untrusted project configs were authorized:

```console
$ vcspull config ls --trust-project
```

## Ignoring the project scope

```console
$ vcspull config ls --no-project
```

Both `vcspull --no-project config ls` and `vcspull config ls --no-project`
work, or export `VCSPULL_NO_PROJECT=1` to omit ancestor project configs across
your shell session.

## Auditing aliases

When any loaded {ref}`repository alias <config-aliases>` is shared across
entries, kept across a project redefinition, ignored on a project entry because
a user or system alias stays in effect, lost because a nearer file replaced the
entry without repeating `alias:`, or dropped in a duplicate workspace section,
`vcspull config ls` lists each case beneath the repository count:

```vcspull-console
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
