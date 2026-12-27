(adr-repository-groups)=

# ADR 0003: Repository groups

## Status

Proposed. 2026-12-25.

## Context

Workspace roots say where repositories live. The set you want to sync often
cuts across them: the projects you maintain, the ones a web stack needs. In
v1.74.0 that set has no name. You type its members on every run, or keep a
second file for `--file` that repeats each entry, or give several entries one
alias and accept a warning each time, because an alias is meant to select one
entry ({ref}`ADR 0001 <adr-repository-aliases>`).

[#626](https://github.com/vcs-python/vcspull/issues/626) asks for named sets
and leaves five questions open:

- Does membership sit on the entry, in one top-level mapping, or both?
- Is a group picked with a flag, or as a term with a prefix?
- How do several groups combine: union, intersection, exclusion?
- What happens to groups when a stronger scope replaces an entry, and can a
  project file change a group from your user file?
- What does a vcspull that predates groups do with the new key?

The first question had two close answers. Both were prototyped on v1.74.0
against the same configuration.

## Decision

An entry may carry `groups:`, a list of names. `--group NAME` selects the
entries that carry the name. With this in `~/.vcspull.yaml`:

```yaml
~/code/python/:
  django:
    repo: git+https://github.com/django/django.git
  flask:
    repo: git+https://github.com/pallets/flask.git
    groups: [maintained, web]
~/code/rust/:
  ripgrep:
    repo: git+https://github.com/BurntSushi/ripgrep.git
    groups: [maintained]
```

```vcspull-console
$ vcspull list --group maintained
• flask → ~/code/python/flask
• ripgrep → ~/code/rust/ripgrep
```

### The key

1. `groups:` is a list of strings. Each name follows the character rule for
   aliases: it starts with an ASCII letter, digit, or underscore, contains only
   ASCII letters, digits, `_`, `.`, and `-`, and is at most 255 characters. An
   empty list adds no groups, and a repeated name counts once. In
   [Ansible](https://docs.ansible.com/projects/ansible/latest/playbook_guide/playbooks_tags.html),
   `tags: web, docs` is two tags. Here, as with
   [profiles](https://docs.docker.com/compose/how-tos/profiles/) in Docker
   Compose, only a list is accepted, and nothing has to guess what a comma
   means.
2. Any other value stops the commands that select repositories.
   {ref}`add <cli-add>`, {ref}`discover <cli-discover>`,
   {ref}`import <cli-import>`, {ref}`fmt <cli-fmt>`, and
   {ref}`migrate <cli-migrate>` change a file without checking entry values, as
   they do today. The message names the file, the entry, and the fix. With a
   bare name in `invalid.yaml`:

   ```yaml
   ~/code/python/:
     flask:
       repo: git+https://github.com/pallets/flask.git
       groups: web
   ```

   ```vcspull-console
   $ vcspull list --file invalid.yaml
   vcspull: invalid.yaml: '~/code/python/' -> 'flask'.groups: expected a list of group names, for example groups: [web]
   ```

3. A group exists because an entry names it. There is nothing to declare
   first, and a workspace root has no part in it. No name is built in: Ansible
   and Google's [repo](https://gerrit.googlesource.com/git-repo/) put everything
   in a group `all`. Here a command selects
   everything when `--group` is left out, and `sync` asks for `--all` to do so.
   The cost is that a name misspelled on an entry starts a group of its own,
   without a warning. The error in rule 8 lists the names in effect, and the
   JSON output of `list` has them per entry.

### Selecting

4. `--group NAME` works in {ref}`vcspull sync <cli-sync>`,
   {ref}`vcspull list <cli-list>`, {ref}`vcspull status <cli-status>`,
   {ref}`vcspull search <cli-search>`, and every action of
   {ref}`vcspull worktree <cli-worktree>`. The name is exact and
   case-sensitive. Aliases accept globs and groups do not: with an exact name,
   a misspelling can stop the command.
5. Repeating `--group` widens the selection: an entry in any of the named
   groups is selected, once. One flag takes one name, not a comma-separated
   list.
6. Terms, `--workspace`, and `--all` select within the groups.
   `--group web flask` selects `flask` only if it is in `web`, and
   `sync --all --group web` syncs the group, not everything.
7. `--group` is a selection in its own right, so `sync --group web` needs no
   `--all`.
8. A name that no entry carries stops the command with exit status 1 before
   anything is synced, even when another `--group` on the same line matches. It
   never falls back to a wider selection. A term that matches nothing only
   prints a message, as before: it may be a glob or a URL, where no match is
   ordinary. A group name is exact, so no match is a mistake. Ansible's `--tags`
   accepts an unknown name without a word.
   [pytest](https://docs.pytest.org/en/stable/how-to/mark.html) with `-m`
   reports `0 selected` and exits with a status of its own, but it says that the
   name is unknown only if markers are strict. Here the error is the default,
   because a script that syncs nothing looks like one that had nothing to do.
   Rule 12 of {ref}`ADR 0004 <adr-per-machine-conditions>` makes an exception
   for a name that an entry carries on another machine.

9. Repository rows in the JSON output of `list` and `search` carry `groups`,
   `[]` when unset. `status`, `sync`, and `worktree` rows do not: they report a
   checkout, and unlike `name` and `alias`, a group does not identify one. For
   the same reason text output does not print an entry's groups.

### When two definitions meet

10. When two of your own files define an entry, the stronger one replaces it, as
    it does today. If the stronger entry leaves `groups:` out, it keeps the
    groups it had. If it states `groups:`, that list is the whole answer, and
    `groups: []` takes the entry out of every group. The weaker file still says
    that the entry is in a group it lost, so `--group` with that name prints one
    line that names the entry, and {ref}`vcspull config ls <cli-config>` lists
    the files. The line appears on every run, also when the change was meant,
    but not with `--json` or `--ndjson`. Neither command reports `groups: []`,
    because it cannot mean anything else.
11. A project file can add an entry to a group and never take one out, whatever
    it states. An alias in your own files is protected the same way. Between two
    project files, the inner one replaces an alias but not groups: an entry has
    one alias, so one file has to win, and it can be in the groups of both.
    `vcspull config ls` does not report that `groups: []` in a project file had
    no effect. It reports an ignored alias because a term with that name selects
    nothing, and here no name stops working.
12. When one YAML file has two sections for the same workspace root, the groups
    of an entry defined in both add up. The rest of the entry still comes from
    one of the two. Nobody chooses a winner that way, so a group is not dropped
    because of it.

### Writing

13. No command creates `groups:`. `add`, `discover`, `import`, `fmt`, and
    `migrate` keep the names an entry has, including where they merge two
    sections for the same workspace root. `fmt --style concise` keeps the
    mapping form of an entry that has groups, without a warning, as it does for
    `alias:`.

## Options considered

### `groups:` on the entry (chosen)

Membership travels with the entry. Rename `flask` to `flask-src`, or move it to
another workspace root, and it stays in its groups.

It has five costs:

- A new group means editing each member, and turning entries written as a bare
  URL into a mapping with `repo:`.
- Membership is stated name by name. A glob such as `pytest*` in a central
  mapping would also cover repositories added later.
- An entry redefined in a stronger file states either all of its groups or none.
  Adding one there means repeating the others, and rule 10 reports the ones left
  out.
- No single place in the file lists a group. `vcspull list --group NAME` does.
- The commands that write configuration needed a fix to keep a list inside an
  entry; see Consequences.

### One top-level mapping of group to members

```yaml
groups:
  maintained: [flask, ripgrep]
  web: [django, flask]
~/code/python/:
  django: git+https://github.com/django/django.git
  flask: git+https://github.com/pallets/flask.git
~/code/rust/:
  ripgrep: git+https://github.com/BurntSushi/ripgrep.git
```

This is shorter to write: one line per group, where the entry key adds a line
to every member. Rejected, because the top level of a vcspull file is already a
namespace, and its keys are workspace roots:

- `fmt --write` read `groups` as a directory, renamed it to `~/groups/`, and
  left a file that no command could load. Every command that walks workspace
  roots would need to learn the exception.
- Members repeat entry names, so renaming one entry stopped the whole file
  from loading.
- Entries under different roots can share a name. A member written as `docs`
  selected all of them, and naming one took its alias or its full path.
- If the only group is written as a string (`maintained: pytorch`), v1.74.0
  loads the file and plans to clone a repository named `maintained`.

Supporting both forms was rejected with it. A user would have to look in two
places to learn why an entry is in a group.

### Calling the key `tags`

In an Ansible inventory a group lists its hosts, and a label on a task is called
a tag, so `tags:` was the other candidate. Rejected: `tag` already means a
version control tag in an entry's `working_copy:` and `worktrees:`, and `--tag`
on `sync` would read as a revision to check out. Google's `repo` uses `groups`
on each project of its manifest. `group` is not free of other meanings either:
`vcspull import gitlab` takes `--skip-group` and `--flatten-groups`, where a
group is a GitLab namespace. Those flags belong to one importer, and none of the
commands that take `--group` has them.

### A term prefix: `@web` or `group:web`

Shorter to type, and `search` already reads `alias:docs` as a field and a
pattern. Rejected: a term is a pattern, and a pattern that matches nothing is an
ordinary empty result, so rule 8 could not hold for it. In the other commands
terms are matched against directory names, which may start with `@`. For the
same reason `search` terms do not look at group names; use `--group` with them.

### Narrowing by repetition

`vcspull search` requires every term, so `--group web --group maintained` could
mean the overlap. Rejected in favour of what Ansible `--tags` and Docker Compose
`--profile` do with a repeated flag: they widen. An overlap can be a group of
its own.

With Ansible's `--limit` and pytest's `-m` the last flag wins, which would drop
the first group without a word. Ansible also splits `--tags web,docs` at the
comma. `--group` follows Compose and takes one name, so a name in an error
message is always the text that was typed.

Otherwise Compose works differently. There, a service without a
profile is always enabled, and naming a service overrides its profile. Here,
`--group web` leaves out entries without groups, and a term narrows it, as
pytest's `-m` narrows the paths it is given.

### Replacing groups with the rest of the entry

A stronger file already replaces an entry whole, and an alias in your own files
follows that rule. Applied to groups, redefining `flask` in `~/.vcspull.yaml`
without repeating `groups:` would drop it from `sync --group web`, and nothing
would say so. A lost alias at least gets a warning, because the term that names
it matches nothing. A lost membership only makes the result shorter.

### Adding up across your own files

The opposite rule: every file adds, and none removes. The groups of an Ansible
inventory made of several files work that way, and so did a prototype. Docker
Compose [merges](https://docs.docker.com/reference/compose-file/merge/) the
`profiles` of a service like this too, but has the YAML tags `!reset` and
`!override` for a file that has to remove something, and vcspull has none.
Rejected, because `groups: [archive]` in the stronger file then left the entry
in `web`, and `groups: []` did nothing.

## Consequences

- One name selects a set that spans workspace roots and files.
- Configurations without `groups:` select what they selected before. JSON rows
  from `list` and `search` gain a field.
- vcspull 1.69.0 through 1.74.0 refuse a file that uses the key, with
  `'~/code/python/' -> 'flask'.groups: unknown key` and exit status 1. Older
  releases ignore the key. Upgrade every machine that shares a configuration
  before adding it.
- A project file can add its own entries to a group you use. They sit under
  that project ({ref}`ADR 0002 <adr-structural-project-containment>`), and they
  join only while you work inside it.
- v1.74.0 empties the lists inside an entry, such as `worktrees:`, when it
  rewrites a file that repeats a workspace root, when `migrate` rewrites a file,
  and when `add --no-merge` does. `groups:` would have been lost the same way,
  so the reader now builds those lists before copying them.
- The key is a list of strings, a type that YAML, JSON, and TOML all have, so a
  TOML configuration
  ([#464](https://github.com/vcs-python/vcspull/issues/464)) needs no second
  spelling.

## Not decided here

- **Leaving a group out**, such as a `--exclude-group` flag. It can be added
  later without changing `--group`.
- **Globs in `--group`.** Glob characters are not legal in a name, so a later
  version can give them a meaning.
- **A default for a whole file or workspace root.** Both places already mean
  something else. `groups: web` directly under `~/code/python/` is an entry
  named `groups`, in this version as in v1.74.0. A list there was already an
  error, and the message now says that groups go on each entry.
- **Writing groups from the command line**, such as `add --group`.

## References

- [#626](https://github.com/vcs-python/vcspull/issues/626): Config has no way
  to group or tag repositories
- [#592](https://github.com/vcs-python/vcspull/issues/592): roadmap, whose
  planned configuration formats shaped the choice of a plain list
- Ansible, [`lib/ansible/cli/__init__.py`](https://github.com/ansible/ansible/blob/v2.22.1/lib/ansible/cli/__init__.py):
  repeated `--tags` are additive, and each is split at commas (rule 5)
- Ansible, [`lib/ansible/inventory/manager.py`](https://github.com/ansible/ansible/blob/v2.22.1/lib/ansible/inventory/manager.py):
  one unknown name beside a known one only warns by default, the outcome rule 8
  avoids
- Ansible, [`lib/ansible/inventory/data.py`](https://github.com/ansible/ansible/blob/v2.22.1/lib/ansible/inventory/data.py):
  the built-in group `all` (rule 3)
- pytest, [`src/_pytest/mark/__init__.py`](https://github.com/pytest-dev/pytest/blob/083dabb/src/_pytest/mark/__init__.py):
  `-m` narrows the collected tests (rule 6), and strict markers reject an
  unknown name in it (rule 8)
- Docker Compose, [profiles](https://docs.docker.com/compose/how-tos/profiles/):
  the repeated flag
- Google's `repo`,
  [manifest format](https://gerrit.googlesource.com/git-repo/+/refs/tags/v2.75/docs/manifest-format.md):
  `groups` on each project
- {ref}`adr-repository-aliases`: the character rule for names, and the
  replacement rule that rules 10 to 12 depart from
- {ref}`config-scopes`: how files in different scopes merge
