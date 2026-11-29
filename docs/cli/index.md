(cli)=

(commands)=

# CLI Reference

::::{grid} 1 2 3 3
:gutter: 2 2 3 3

:::{grid-item-card} Sync
:link: sync
:link-type: doc
{ref}`vcspull sync <cli-sync>` pulls and clones repositories from config.
:::

:::{grid-item-card} Add
:link: add
:link-type: doc
{ref}`vcspull add <cli-add>` records one repository in your config file.
:::

:::{grid-item-card} List
:link: list
:link-type: doc
{ref}`vcspull list <cli-list>` shows configured repositories.
:::

:::{grid-item-card} Search
:link: search
:link-type: doc
{ref}`vcspull search <cli-search>` searches repos by name, path, or URL.
:::

:::{grid-item-card} Status
:link: status
:link-type: doc
{ref}`vcspull status <cli-status>` checks working-tree status.
:::

:::{grid-item-card} Discover
:link: discover
:link-type: doc
{ref}`vcspull discover <cli-discover>` scans directories for existing repos.
:::

:::{grid-item-card} Format
:link: fmt
:link-type: doc
{ref}`vcspull fmt <cli-fmt>` normalizes config files.
:::

:::{grid-item-card} Migrate
:link: migrate
:link-type: doc
{ref}`vcspull migrate <cli-migrate>` rewrites legacy options into canonical blocks.
:::

:::{grid-item-card} Import
:link: import/index
:link-type: doc
{ref}`vcspull import <cli-import>` imports repos from GitHub, GitLab, and more.
:::

:::{grid-item-card} Worktrees
:link: worktree/index
:link-type: doc
{ref}`vcspull worktree <cli-worktree>` manages git worktrees declaratively.
:::

:::{grid-item-card} Config
:link: config
:link-type: doc
{ref}`vcspull config <cli-config>` shows which config files are in effect.
:::

:::{grid-item-card} Trust
:link: trust
:link-type: doc
{ref}`vcspull trust <cli-trust>` allows a project config to act outside its directory.
:::

:::{grid-item-card} Completion
:link: completion
:link-type: doc
Shell completions for bash, zsh, and tcsh.
:::

::::

```{toctree}
:caption: General commands
:maxdepth: 1

sync
add
import/index
discover
list
search
status
worktree/index
fmt
migrate
config
trust
```

```{toctree}
:caption: Completion
:maxdepth: 1

completion
```

## Global options

Top-level options apply across subcommands:

- `--version` / `-V` prints the `vcspull` and `libvcs` versions and exits.
- `--log-level LEVEL` sets CLI logging verbosity (`debug`, `info`, `warning`,
  `error`, or `critical`; default `info`). Actionable
  {exc}`~vcspull.exc.VCSPullError` failures print a single `vcspull: <message>`
  line on stderr unless `--log-level debug` is set.
- `--no-project` (or `VCSPULL_NO_PROJECT=1`) skips ancestor `.vcspull.*` files
  during {ref}`scope resolution <config-scopes>`. Accepted before or after any
  subcommand that resolves configuration scopes.
- `--trust-project` (or `VCSPULL_YES=1`) authorizes project configurations whose
  checkout destinations resolve outside their own directory without prompting;
  see {ref}`cli-trust`. Accepted before or after any subcommand that acts on
  project configurations.

(cli-main)=

(vcspull-main)=

## Command: `vcspull`

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :nosubcommands:
    :no-description:

    subparser_name : @replace
        See :ref:`cli-sync`, :ref:`cli-add`, :ref:`cli-import`, :ref:`cli-discover`, :ref:`cli-list`, :ref:`cli-search`, :ref:`cli-status`, :ref:`cli-worktree`, :ref:`cli-fmt`, :ref:`cli-migrate`, :ref:`cli-config`, :ref:`cli-trust`
```
