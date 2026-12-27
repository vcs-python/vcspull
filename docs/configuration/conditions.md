(config-conditions)=

# Per-machine conditions

One configuration that follows you to every machine is easy to keep up to date.
The machines still differ: the workstation has room for everything, the laptop
does not, and some repositories belong only where you do that work.

A *condition* says where an entry applies. vcspull compares it with the machine
it runs on, syncs the entries that apply, and leaves the others alone. If every
machine should have every repository, you can stop reading; everything here is
optional.

Add `if:` to an entry, next to `repo:`. An entry that is only a URL has to be
written with `repo:` first. In `~/.vcspull.yaml`:

```yaml
~/code/python/:
  django:
    repo: git+https://github.com/django/django.git
    if:
      hostname: workstation-*
  flask:
    repo: git+https://github.com/pallets/flask.git
    if:
      env:
        VCSPULL_ROLE: [web, all]
  requests: git+https://github.com/psf/requests.git
```

On a machine named `laptop`, where `VCSPULL_ROLE` is not set, only `requests`
applies:

```vcspull-console
$ vcspull list
• django → ~/code/python/django (skipped here: hostname 'laptop' does not match 'workstation-*')
• flask → ~/code/python/flask (skipped here: env VCSPULL_ROLE is not set)
• requests → ~/code/python/requests
```

:::{warning}
vcspull 1.69.0 through 1.74.0 refuse to load a file that uses `if:`. Older
releases ignore the key and sync the entry everywhere. Upgrade every machine
that shares a configuration before you add it.
:::

{ref}`vcspull sync <cli-sync>` with `--all` prints the same reasons and clones
`requests`. On `workstation-2` it would clone `django` as well.

(config-conditions-keys)=

## What a condition can compare

| Key | Compared with |
| --- | --- |
| `hostname` | The name that `hostname` prints |
| `username` | Your login name, from `LOGNAME` or `USER` if either is set |
| `unix_group` | The names of the Unix groups you are in, as `id -Gn` prints them |
| `env` | Environment variables, each with the value it should have |

An entry applies when every key under `if:` matches. Each key takes one
pattern or a list, and one match in the list is enough:

```yaml
if:
  hostname: [workstation-*, desktop]
  unix_group: docker
```

This entry applies on `workstation-2` and on `desktop`, if you are in the
`docker` group there.

- A pattern is a glob, as in {ref}`vcspull list <cli-list>`, and has to match
  the whole value. Quote one that starts with `*` or `[`, which mean something
  else in YAML, and values such as `'true'` or `'1'`, which YAML does not read
  as text.
- Some machines print a full name such as `laptop.example.com` for `hostname`.
  `[laptop, laptop.*]` matches both forms.
- Hostnames ignore case. Everything else is case-sensitive.
- A variable that is not set never matches. `'*'` matches any value, so
  `env: {CI: '*'}` means that `CI` is set. On Windows, vcspull sees the names of
  all variables in upper case, so write them that way.
- Write each key under `if:` once, and list all variables under one `env:`. If
  a key is repeated, vcspull warns and uses only the last.
- There is no "not". List the machines that should have the entry, or give them
  a variable.
- A system without Unix groups, such as Windows, never matches `unix_group`.

Some things vcspull cannot see for itself, such as which of your machines is for
work. Choose a variable, export it in the shell profile of each machine, and
compare with that, as `VCSPULL_ROLE` does above. `cron` and systemd do not read
shell profiles, so set the variable for a scheduled sync too.

vcspull reads these values itself and only compares them. A condition never runs
a command or opens a connection. Where groups are kept on a directory server,
the system may ask that server for their names, as it does for `id`.

(config-conditions-errors)=

## Mistakes in a condition

A misspelled key is an error in every command that uses the entries, such as
`sync` and `list`. If it were not, the entry would silently apply nowhere. If
`invalid.yaml` contains:

```yaml
~/code/python/:
  django:
    repo: git+https://github.com/django/django.git
    if:
      host: laptop
```

the message names the file, the entry, and the keys to choose from:

```vcspull-console
$ vcspull list --file invalid.yaml
vcspull: invalid.yaml: '~/code/python/' -> 'django'.if.host: unknown condition; expected one of env, hostname, username, unix_group
```

`if:` takes these keys and never an expression, so `if: hostname == 'laptop'` is
an error too.

So are conditions written at the top of the file or directly under a workspace
root. The commands that write configuration refuse such a file too. One mistake
goes unnoticed: vcspull reads `env:` at the top of a file as a directory if one
of its variables holds a URL, such as `http://proxy:3128`.

A pattern that matches no machine you own is not a mistake vcspull can see.
{ref}`vcspull status <cli-status>` prints why each entry is skipped. For a
hostname or a username the reason includes the name it was compared with.

(config-conditions-skipped)=

## Where an entry does not apply

{ref}`vcspull sync <cli-sync>` skips the entry and says why, even when you name
it. A skipped entry is not a failure, and the exit status stays 0:

```vcspull-console
$ vcspull sync flask
- skipped ~/code/python/flask: env VCSPULL_ROLE is not set

Summary: 0 repos, 0 synced, 0 failed, 1 skipped
```

A condition on a variable can be met for one command:

```vcspull-console
$ VCSPULL_ROLE=web vcspull sync --dry-run flask
Plan: 1 to clone (+), 0 to update (~), 0 unchanged (✓), 0 blocked (⚠), 0 errors (✗)

~/code/python/
  + flask  ~/code/python/flask  missing
Tip: run without --dry-run to apply.
```

`LOGNAME` does the same for a username. A hostname or a group has no such
switch: edit the entry, or put it in another file and pass that with `--file`.

{ref}`vcspull list <cli-list>`, {ref}`vcspull search <cli-search>`, and
{ref}`vcspull status <cli-status>` still show the entry, with the reason. In
JSON it is under `skip_reason`. {ref}`vcspull worktree <cli-worktree>` leaves
out the worktrees of the entry and prints the reason, but not in JSON.

If the entry applied here before, its checkout stays where it is. vcspull no
longer updates it and never deletes it. `status` says that it is still there,
and does not look for uncommitted changes in it.
{ref}`vcspull worktree prune <cli-worktree-prune>` keeps the worktrees that a
skipped entry names.

The `path:` of an entry with `if:` can be in the home of a user who exists only
where the entry applies, such as `~deploy/app`. Do not put a workspace root
there. On a machine without a user `deploy`, commands such as `add` and `search`
stop at `~deploy/code/`, even if every entry in it has a `path:`.

The reason for an `env` condition names the variable and never prints its value,
because output ends up in logs.

(config-conditions-scopes)=

## A different definition for one machine

Conditions are checked before files are merged (see {ref}`config-scopes`). When
two files define the same entry, the stronger definition wins only where it
applies.

With this in `~/.config/vcspull/base.yaml`, which is weaker than
`~/.vcspull.yaml`:

```yaml
~/code/python/:
  flask:
    repo: git+https://github.com/pallets/flask.git
    git:
      depth: 1
```

the first sync on a machine without the variable makes a shallow clone of
`flask`, and the first on one with it makes a full clone, as `~/.vcspull.yaml`
says. {ref}`vcspull config ls <cli-config>` shows which definitions are skipped
here:

```vcspull-console
$ vcspull config ls
user  ~/.config/vcspull/base.yaml  1 repo
user  ~/.vcspull.yaml              3 repos (2 skipped here)

2 repositories in effect.

definitions skipped here (one that applies is used, if there is one):
  ~/code/python/django in ~/.vcspull.yaml: hostname 'laptop' does not match 'workstation-*'
  ~/code/python/flask in ~/.vcspull.yaml: env VCSPULL_ROLE is not set
```

`sync`, `list`, `search`, `status`, and `worktree` show only the definition in
use. They also warn that the stronger one is skipped, and why, if it has another
URL, `vcs`, branch, tag, commit, or alias. With `--json` or `--ndjson` there is
no such warning, so check with `vcspull config ls`.

Take care with a different URL, such as a fork on one machine. If a scheduled
sync forgets the variable, it uses the weaker definition: `origin` in the
checkout then points at the original, and the commits of the fork stay. Where
the fork has commits of its own and the original has moved on, `sync` fails for
that checkout because the two diverge. An alias that only the skipped definition
has selects nothing here, and neither does a
{ref}`group <config-groups-scopes>` that only it names.

Put the second definition in another file. Within one file, sections that spell
a workspace root the same way are joined, and the first definition of an entry
is kept, whether it applies or not, unless a later one is pinned. `fmt` and
`discover` also join sections that spell it differently, such as `~/code/` and
`~/code`. When a command writes the file back, the other definition is gone,
with a warning.

A stronger entry without `if:` applies everywhere. Unlike an alias, a
condition in your own files does not carry over to a project file that defines
the entry again.

(config-conditions-project)=

## Project files

A project's `.vcspull.yaml` can use every condition except `env`. Which
repositories a file syncs is visible to the servers it names, so a project you
cloned could learn the value of a variable by listing one repository per guess.
vcspull skips such a file and says so. If you trust the file, pass it with
`--file`. Until then, `worktree prune` keeps the worktrees it names. A project
can find out your hostname, username, or groups in the same way. vcspull accepts
that, because they are not meant to be secret.

Conditions are a convenience, not protection. Anyone who can edit the file or
set `LOGNAME` can change what they decide.

(config-conditions-writing)=

## Commands that write configuration

{ref}`vcspull add <cli-add>`, {ref}`vcspull discover <cli-discover>`,
{ref}`vcspull import <cli-import>`, {ref}`vcspull fmt <cli-fmt>`, and
{ref}`vcspull migrate <cli-migrate>` do not check conditions. An entry skipped
here counts as configured in the same way as one that applies, and keeps its
`if:`. That also goes for an entry in another of your files. `add`, `discover`,
and `import` do not write a second one, because it would have no `if:` and apply
on every machine. They cannot check a file with a YAML or JSON syntax error, and
warn about it, except in `import` with `--json` or `--ndjson`.

When two files define an entry, `add --alias` edits the stronger definition,
also where that one is skipped, and says so if it has an `if:`. To give the
weaker one an alias, edit its file. An alias counts as taken if an entry has it
on any of your machines.

No command writes a condition, so an entry that `add`, `discover`, or `import`
puts in applies on every machine until you edit the file. Every entry needs its
own `if:`, which adds up. A YAML anchor can state a condition once, but a
command that rewrites the file may write it out again on each entry. A server
that needs two repositories out of fifty would need a condition on the other
forty-eight. There a file of its own is shorter:

```console
$ vcspull sync --file ~/server.yaml --all
```
