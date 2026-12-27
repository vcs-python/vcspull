(config-groups)=

# Repository groups

Workspace roots say where repositories live. The set you want to work on often
cuts across them: the projects you maintain, or the ones a web stack needs.

A *group* is a name you put on repository entries so that one command can select
all of them, wherever they are checked out. If you always sync everything, or a
pattern such as `'django*'` already picks the right entries, you can stop
reading; everything here is optional.

Add `groups:` to an entry, with a list of names. In `~/.vcspull.yaml`:

```yaml
~/code/python/:
  django:
    repo: git+https://github.com/django/django.git
    groups: [web]
  flask:
    repo: git+https://github.com/pallets/flask.git
    groups: [maintained, web]
  requests: git+https://github.com/psf/requests.git
~/code/rust/:
  ripgrep:
    repo: git+https://github.com/BurntSushi/ripgrep.git
    groups: [maintained]
```

Then name the group:

```vcspull-console
$ vcspull sync --dry-run --group maintained
Plan: 2 to clone (+), 0 to update (~), 0 unchanged (✓), 0 blocked (⚠), 0 errors (✗)

~/code/python/
  + flask  ~/code/python/flask  missing

~/code/rust/
  + ripgrep  ~/code/rust/ripgrep  missing
Tip: run without --dry-run to apply.
```

There is nothing to declare first. A group exists because an entry names it, and
an entry can be in any number of them. An entry written as a bare URL, such as
`requests` here, needs the `repo:` form before it can hold a group.
{ref}`vcspull fmt --write <cli-fmt>` converts the entries of a file. It also
sorts them and removes the comments.

`groups:` belongs to an entry. Directly under a workspace root it would be a
repository named `groups`: a list of names there stops the file from loading,
and a bare word is read as the address of that repository.

:::{warning}
vcspull 1.69.0 through 1.74.0 refuse to load a file that uses `groups:`, and
older releases ignore the key. Upgrade every machine that shares a configuration
before you add it.
:::

(config-groups-selecting)=

## Selecting by group

{ref}`vcspull sync <cli-sync>`, {ref}`vcspull list <cli-list>`,
{ref}`vcspull status <cli-status>`, {ref}`vcspull search <cli-search>`, and
{ref}`vcspull worktree <cli-worktree>` accept `--group`.

Repeat the flag to include more groups. An entry in several of them is selected
once:

```vcspull-console
$ vcspull list --group maintained --group web
• django → ~/code/python/django
• flask → ~/code/python/flask
• ripgrep → ~/code/rust/ripgrep
```

Terms narrow the groups further. Here `'r*'` would also match `requests`, which
is in no group:

```vcspull-console
$ vcspull list --group maintained 'r*'
• ripgrep → ~/code/rust/ripgrep
```

`--workspace` narrows in the same way, and so does the term that `search`
requires. With `sync`, `--group` is enough by itself.

Repeated groups cannot be narrowed to the entries they share. Give the overlap
a group of its own.

(config-groups-names)=

## Group names

A name follows the {ref}`rule for aliases <config-aliases-value>`: ASCII
letters, digits, `_`, `.`, and `-`, starting with a letter, digit, or
underscore. Names are case-sensitive, and patterns such as `'web*'` are not
expanded.

A value that is not a list of names stops the commands that select repositories.
If `invalid.yaml` contains:

```yaml
~/code/python/:
  flask:
    repo: git+https://github.com/pallets/flask.git
    groups: web
```

the message names the file, the entry, and the fix:

```vcspull-console
$ vcspull list --file invalid.yaml
vcspull: invalid.yaml: '~/code/python/' -> 'flask'.groups: expected a list of group names, for example groups: [web]
```

YAML reads some bare words as numbers or booleans. Put a name such as `2026` or
`on` in quotes.

A group that no entry is in on any machine stops the command with exit status 1.
It never falls back to a wider selection:

```vcspull-console
$ vcspull sync --group wbe
vcspull: no repository is in the group 'wbe'; groups in effect: maintained, web
```

A name misspelled in the configuration cannot be caught that way, because any
name starts a group. If an entry is missing from a group, look for a stray name
in that message, or at `groups` in the [JSON output](#config-groups-output) of
`vcspull list`.

(config-groups-scopes)=

## Groups across configuration files

A group spans files as well as workspace roots. When two of your own files
define the same entry, the stronger file replaces it whole (see
{ref}`config-scopes`), and groups are the exception:

- If the stronger entry leaves `groups:` out, it keeps the groups it had.
- If it states `groups:`, that list replaces the weaker one. `groups: []` takes
  the entry out of every group.

An entry that is only there to change the groups still replaces the weaker one.
It needs its own `repo:`, and has to repeat `git:`, `worktrees:`, and any other
key you want to keep.

With this in `~/.config/vcspull/work.yaml`, which is weaker than
`~/.vcspull.yaml` (files inside that directory go by name, the last one
strongest):

```yaml
~/code/python/:
  flask:
    repo: git+https://github.com/pallets/flask.git
    groups: [docs]
  requests:
    repo: git+https://github.com/psf/requests.git
    groups: [docs]
```

`requests` joins `docs`, because `~/.vcspull.yaml` says nothing about its
groups. `flask` does not, because its groups are stated there, and a selection
by a group that an entry lost this way says so:

```vcspull-console
$ vcspull list --group docs
~/code/python/flask: left out of the group 'docs', because another file states other groups for it (see 'vcspull config ls')
• requests → ~/code/python/requests
```

To keep `flask` in `docs`, add the name to the list in `~/.vcspull.yaml`. If you
took it out on purpose, remove the name from the weaker file, because the line
is printed on every run until the two agree. `--json` and `--ndjson` output
leaves it out. {ref}`vcspull config ls <cli-config>` lists every entry that lost
a group this way, with the files involved. Neither reports an entry with
`groups: []`, which is out of every group on purpose.

A definition that is {ref}`skipped on this machine <config-conditions-scopes>`
does not change the groups of one that applies. If the entry is in a group only
on another machine, `--group` selects nothing here, says why, and does not stop,
so one command works on every machine.

A project's `.vcspull.yaml` can only add. While you work inside that project, it
can put entries checked out under the project's directory into your groups, also
one that `groups: []` in your own file keeps out, and it cannot take any out. To
sync a group without the project's additions, pass `--no-project`.

When one YAML file has two sections for the same workspace root, such as
`~/code/` and `$HOME/code/`, the groups of an entry defined in both add up. Its
URL and alias still come from one of the two sections. A path that contains `..`
or goes through a symlink counts as a different workspace root.

(config-groups-writing)=

## Commands that write configuration

No command creates groups; edit the file to change them.
{ref}`vcspull add <cli-add>`, {ref}`vcspull discover <cli-discover>`,
{ref}`vcspull import <cli-import>`, {ref}`vcspull fmt <cli-fmt>`, and
{ref}`vcspull migrate <cli-migrate>` keep the ones an entry has.

(config-groups-output)=

## JSON output

Text output does not print an entry's groups. With `--json` or `--ndjson`, each
repository in `list` and `search` output carries `groups`, an empty list when
it has none:

```vcspull-console
$ vcspull list --json ripgrep
[
  {
    "name": "ripgrep",
    "alias": null,
    "url": "git+https://github.com/BurntSushi/ripgrep.git",
    "path": "~/code/rust/ripgrep",
    "workspace_root": "~/code/rust/",
    "groups": [
      "maintained"
    ],
    "skip_reason": null
  }
]
```
