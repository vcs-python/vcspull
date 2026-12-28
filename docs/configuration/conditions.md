(config-conditions)=

# Per-machine conditions

Keep one configuration for all your machines, and let each machine sync only
what belongs there. A *condition* says where an entry applies: on the
workstation, on work machines, for one account. An entry without a condition
applies everywhere, so skip this page if every machine should have every
repository.

Add `if:` to an entry, next to `repo:`, or to
{ref}`a whole file <config-conditions-file>`. In `~/.vcspull.yaml`:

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
        VCSPULL_ROLE: work
  requests: git+https://github.com/psf/requests.git
```

On a personal machine named `laptop`, only `requests` applies:

```vcspull-console
$ vcspull list
• django → ~/code/python/django (skipped here: hostname 'laptop' does not match 'workstation-*')
• flask → ~/code/python/flask (skipped here: env VCSPULL_ROLE is not set)
• requests → ~/code/python/requests
```

`vcspull sync --all` clones `requests` there and leaves the other two alone.

`VCSPULL_ROLE` is a name made up for this example. vcspull cannot tell which of
your machines are for work, so you choose a variable and set it in the shell
profile of each one:

```console
$ export VCSPULL_ROLE=work
```

`cron` and systemd do not read that profile. If they run vcspull, put
`VCSPULL_ROLE=work` on a line of the crontab, or `Environment=VCSPULL_ROLE=work`
in the unit.

:::{warning}
vcspull 1.69.0 through 1.74.1 refuse to load a file with an `if:` on an entry.
Older releases ignore the key and sync the entry everywhere. Upgrade every
machine that shares the file first.
:::

(config-conditions-keys)=

## Choosing a condition

| Where the entry applies | Condition | Compared with |
| --- | --- | --- |
| Machines you know by name | `hostname: workstation-*` | What `hostname` prints, ignoring case |
| Machines you give a role | `env: {VCSPULL_ROLE: work}` | Environment variables |
| One account | `username: deploy` | `LOGNAME` or `USER`, or else your login name |
| Where you may use a service | `unix_group: docker` | The group names `id -Gn` prints |

To see these values as vcspull reads them, run
{ref}`vcspull facts <cli-facts>` on the machine that the entry is for. What it
prints can be pasted under `if:`.

Every key under `if:` has to match. A key can take a list, and then one match is
enough:

```yaml
if:
  hostname: [workstation-*, desktop]
  unix_group: docker
```

This entry applies on `workstation-2` and on `desktop`, if you are in the
`docker` group there.

- A pattern is a glob and has to match the whole value. Quote one that starts
  with `*` or `[`, and values such as `'true'` or `'1'`.
- If `hostname` prints a full name such as `laptop.example.com`, write
  `[laptop, laptop.*]`.
- A variable that is not set never matches, so `env: {CI: '*'}` means that `CI`
  is set.
- There is no "not". List the machines that should have the entry, or give them
  a variable.
- On Windows, `unix_group` never matches, and variable names have to be in upper
  case.

(config-conditions-file)=

## A condition for a whole file

If some machines have many repositories of their own, put these in a separate
file with one `if:` at the top. In `~/.config/vcspull/workstation.yaml`:

```yaml
if:
  hostname: workstation-*

~/code/gpu/:
  llama.cpp: git+https://github.com/ggml-org/llama.cpp.git
  whisper.cpp: git+https://github.com/ggml-org/whisper.cpp.git
```

Every machine can have this file, and `laptop` skips all of it:

```vcspull-console
$ vcspull sync --all --workspace ~/code/gpu/
- skipped 2 repositories in ~/.config/vcspull/workstation.yaml: hostname 'laptop' does not match 'workstation-*'

Summary: 0 repos, 0 synced, 0 failed, 2 skipped
```

The rest of this page covers the entries in such a file too, as if each had that
condition. An entry with an `if:` of its own applies where both match.

:::{warning}
Upgrade every machine that has the file to vcspull 1.76.0 first. 1.75.0 refuses
the file, and older releases can ignore the condition and sync everything in it.
:::

(config-conditions-skipped)=

## Where an entry does not apply

{ref}`vcspull sync <cli-sync>` skips the entry and says why, even when you name
it. That is not a failure, and the exit status stays 0:

```vcspull-console
$ vcspull sync flask
- skipped ~/code/python/flask: env VCSPULL_ROLE is not set

Summary: 0 repos, 0 synced, 0 failed, 1 skipped
```

To sync it anyway, set the variable for one command:

```vcspull-console
$ VCSPULL_ROLE=work vcspull sync --dry-run flask
Plan: 1 to clone (+), 0 to update (~), 0 unchanged (✓), 0 blocked (⚠), 0 errors (✗)

~/code/python/
  + flask  ~/code/python/flask  missing
Tip: run without --dry-run to apply.
```

- Nothing is deleted. A checkout from when the entry applied stays, and so do
  its {ref}`worktrees <cli-worktree-prune>`. vcspull stops updating them.
- {ref}`vcspull list <cli-list>`, {ref}`vcspull search <cli-search>`, and
  {ref}`vcspull status <cli-status>` still show the entry with the reason, which
  is `skip_reason` in JSON.
- {ref}`vcspull sync --group web <config-groups-conditions>` skips the members
  that do not apply here.
- A reason names the variable and never prints its value, because output ends up
  in logs.

(config-conditions-errors)=

## Mistakes

A misspelled key is an error in every command that uses the entries. If
`invalid.yaml` contains:

```yaml
~/code/python/:
  django:
    repo: git+https://github.com/django/django.git
    if:
      host: laptop
```

the message names the entry and the keys to choose from:

```vcspull-console
$ vcspull list --file invalid.yaml
vcspull: invalid.yaml: '~/code/python/' -> 'django'.if.host: unknown condition; expected one of env, hostname, username, unix_group
```

An expression such as `if: hostname == 'laptop'` is an error too. So is a second
`if:` at the top of a file, a condition directly under a workspace root, and one
without `if:`.

That is why no repository can be called `if`, `env`, `hostname`, `username`, or
`unix_group`. Give it another name, and a `path:` if its folder keeps this one:

```yaml
~/code/:
  env-files:
    repo: git+https://github.com/example/env.git
    path: ~/code/env
```

A workspace root cannot have these names either. Write a folder called `env` as
`./env/`.

A pattern that matches none of your machines is not an error, and neither is a
misspelled variable. {ref}`vcspull status <cli-status>` prints why each entry is
skipped.

A workspace root in another user's home, such as `~deploy/code/`, stops vcspull
on a machine without that user. Use `path: ~deploy/code/app` on the entry
instead.

(config-conditions-writing)=

## Commands that write configuration

No command writes a condition. An entry from {ref}`vcspull add <cli-add>`,
{ref}`vcspull discover <cli-discover>`, or {ref}`vcspull import <cli-import>`
applies on every machine until you give it an `if:`. In a file with a condition
of its own, it applies where the file does, and the command warns you if that is
not here. `add` refuses a repository
that has the name of a condition, and `discover` and `import` skip it and say so.
These commands do not add an entry again because it is skipped here, and
{ref}`vcspull fmt <cli-fmt>` and {ref}`vcspull migrate <cli-migrate>` keep every
`if:`.

(config-conditions-project)=

## Project files

Inside a project, vcspull also reads the `.vcspull.yaml` the project came with
(see {ref}`config-scopes`). It can use every condition except `env`: a server
sees which repositories you sync, so a file from someone else could find out the
value of a variable. Your hostname, username, and groups can be found out in the
same way, but they are not meant to be secret. vcspull skips a project file with
`env` and says so. If you trust it, pass it with `--file`.

Conditions are a convenience, not protection. Anyone who can edit the file or
set `LOGNAME` can change what they decide.

(config-conditions-scopes)=

## A different definition for one machine

If you keep one file, stop here. Conditions are checked before files are merged
(see {ref}`config-scopes`), so a stronger file can define an entry again for
some machines only.

With this in `~/.config/vcspull/base.yaml`, which is weaker than
`~/.vcspull.yaml`:

```yaml
~/code/python/:
  flask:
    repo: git+https://github.com/ana/flask.git
```

work machines sync `flask` from `pallets`, as `~/.vcspull.yaml` says, and every
other machine syncs the fork of `ana`. vcspull says so each time, because the
two have different URLs:

```vcspull-console
$ vcspull list flask
~/.vcspull.yaml does not override ~/.config/vcspull/base.yaml for '~/code/python/flask' here: env VCSPULL_ROLE is not set (url, vcs, target, or alias differs)
• flask → ~/code/python/flask
```

{ref}`vcspull config ls <cli-config>` shows every definition that is skipped
here:

```vcspull-console
$ vcspull config ls
user  ~/.config/vcspull/base.yaml         1 repo
user  ~/.config/vcspull/workstation.yaml  2 repos (skipped here: hostname 'laptop' does not match 'workstation-*')
user  ~/.vcspull.yaml                     3 repos (2 skipped here)

2 repositories in effect.

definitions skipped here (one that applies is used, if there is one):
  ~/code/python/django in ~/.vcspull.yaml: hostname 'laptop' does not match 'workstation-*'
  ~/code/python/flask in ~/.vcspull.yaml: env VCSPULL_ROLE is not set
```

- Put the second definition in another file. In the same file, vcspull keeps one
  of the two, whether it applies or not.
- A scheduled sync that forgets the variable uses the other URL, and points
  `origin` in the checkout at it. Your commits stay. With `--json` or `--ndjson`
  there is no warning.
- The alias and the {ref}`groups <config-groups-scopes>` of the skipped
  definition do not count here.
- A stronger entry without `if:` applies everywhere.

{ref}`ADR 0004 <adr-per-machine-conditions>` has every rule and the reasons.
