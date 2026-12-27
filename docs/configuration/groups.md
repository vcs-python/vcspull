(config-groups)=

# Repository groups

A *group* is a name you put on repository entries, so that one command selects
all of them, wherever they are checked out: the projects you maintain, or the
ones a web stack needs. Skip this page if you always sync everything, or if a
pattern such as `'django*'` already picks the right entries.

Add `groups:` to an entry, next to `repo:`. In `~/.vcspull.yaml`:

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

There is nothing to declare first, and an entry can be in any number of groups.
An entry written as a bare URL, such as `requests`, needs the `repo:` form
before it can be in one.

:::{warning}
vcspull 1.69.0 through 1.74.1 refuse to load a file that uses `groups:`, and
older releases ignore the key. Upgrade every machine that shares the file first.
:::

(config-groups-selecting)=

## Everyday commands

| To | Run |
| --- | --- |
| Sync a group | `vcspull sync --group web` |
| Sync two groups | `vcspull sync --group web --group maintained` |
| Sync part of a group | `vcspull sync --group web 'd*'` |
| See what is in a group | `vcspull list --group web` |
| Check its checkouts | `vcspull status --group web` |
| Search inside it | `vcspull search --group web url:github` |
| Sync its worktrees | `vcspull worktree sync --group web` |

Groups add up. An entry in several of them is selected once:

```vcspull-console
$ vcspull list --group maintained --group web
• django → ~/code/python/django
• flask → ~/code/python/flask
• ripgrep → ~/code/rust/ripgrep
```

Terms and `--workspace` narrow the selection. Here `'r*'` leaves out `requests`,
which is not in the group:

```vcspull-console
$ vcspull list --group maintained 'r*'
• ripgrep → ~/code/rust/ripgrep
```

To select only what two groups share, give those entries a group of their own.

(config-groups-output)=

Text output does not print groups. With `--json` or `--ndjson`, each row of
`list` and `search` has a `groups` list, which is empty if the entry has none.

No command creates a group. {ref}`vcspull add <cli-add>`,
{ref}`vcspull discover <cli-discover>`, {ref}`vcspull import <cli-import>`,
{ref}`vcspull fmt <cli-fmt>`, and {ref}`vcspull migrate <cli-migrate>` keep the
ones you wrote.

(config-groups-conditions)=

## A group with members for some machines

An entry can have both `groups:` and {ref}`if: <config-conditions>`. If
`both.yaml` contains:

```yaml
~/code/python/:
  django:
    repo: git+https://github.com/django/django.git
    groups: [web]
    if:
      hostname: workstation-*
  flask:
    repo: git+https://github.com/pallets/flask.git
    groups: [web]
```

then on a machine named `laptop`, `django` is in the group and is skipped:

```vcspull-console
$ vcspull list --file both.yaml --group web
• django → ~/code/python/django (skipped here: hostname 'laptop' does not match 'workstation-*')
• flask → ~/code/python/flask
```

`vcspull sync --group web` skips it in the same way. A skipped member is not a
failure, so the same command works on every machine.

(config-groups-names)=

## Names and mistakes

A name has ASCII letters, digits, `_`, `.`, and `-`, and starts with a letter,
digit, or underscore. Names are case-sensitive. Quote one that YAML reads as
something else, such as `'2026'` or `'on'`.

`--group` with a name that no entry has is an error, and nothing is synced:

```vcspull-console
$ vcspull sync --group wbe
vcspull: no repository is in the group 'wbe'; groups in effect: maintained, web
```

A typo in the file is not an error, because any name starts a group. To find
one, list the names in use with [jq](https://jqlang.org/):

```console
$ vcspull list --json | jq -r '.[].groups[]' | sort -u
```

The value is always a list. If `invalid.yaml` contains:

```yaml
~/code/python/:
  flask:
    repo: git+https://github.com/pallets/flask.git
    groups: web
```

the message names the entry and the fix:

```vcspull-console
$ vcspull list --file invalid.yaml
vcspull: invalid.yaml: '~/code/python/' -> 'flask'.groups: expected a list of group names, for example groups: [web]
```

(config-groups-scopes)=

## Groups in more than one file

If you keep one file, stop here. When two files define the same entry, the
stronger one replaces it whole (see {ref}`config-scopes`), except for its
groups:

- Without `groups:`, the stronger entry keeps the groups of the weaker one.
- With `groups:`, its list is the one that counts. `groups: []` takes the entry
  out of every group.
- A project's `.vcspull.yaml` can add groups and never takes any away.
  `--no-project` ignores the file.
- A definition that is skipped on this machine does not count.

With this in `~/.config/vcspull/work.yaml`, which is weaker than
`~/.vcspull.yaml`:

```yaml
~/code/python/:
  flask:
    repo: git+https://github.com/pallets/flask.git
    groups: [docs]
  requests:
    repo: git+https://github.com/psf/requests.git
    groups: [docs]
```

`requests` joins `docs`. `flask` does not, because `~/.vcspull.yaml` lists other
groups for it:

```vcspull-console
$ vcspull list --group docs
~/code/python/flask: left out of the group 'docs', because another file states other groups for it (see 'vcspull config ls')
• requests → ~/code/python/requests
```

To end the message, make the two lists agree. {ref}`vcspull config ls
<cli-config>` names the files of every entry that lost a group this way.

{ref}`ADR 0003 <adr-repository-groups>` has every rule and the reasons.
