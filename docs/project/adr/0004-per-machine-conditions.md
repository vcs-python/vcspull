(adr-per-machine-conditions)=

# ADR 0004: Per-machine conditions

## Status

Proposed. 2026-12-25.

## Context

A configuration kept in a dotfiles repository is linked on every machine, and
{ref}`vcspull sync --all <cli-sync>` clones the full set on each of them. In
v1.74.0 nothing in a file can say that an entry belongs on the workstation and
not on the laptop. What varies by machine is which files load, and a script
outside vcspull has to arrange that.

[#627](https://github.com/vcs-python/vcspull/issues/627) asks for conditions in
the configuration, checked against environment variables, hostname, username,
and Unix group membership. It leaves five questions open:

- Does a condition attach to an entry, a workspace root, a whole file, or a
  named group?
- Do several conditions combine as all or any, and do they accept globs and
  negation?
- How do `list` and `status` show an entry that does not apply here, and does
  naming it on the command line override the condition?
- How do the commands that write configuration treat such an entry?
- Windows has no Unix groups. Is such a condition false there, or an error?

It also sets one limit. A project file inside a fresh clone loads without a
prompt, so a condition may compare values and must never run a command.

## Decision

An entry may carry `if:`, a mapping of conditions, and so may the top of a file,
for all its entries. An entry applies on a machine that meets all of them.
Anywhere else vcspull reports it as skipped,
says why, and leaves the checkout alone. {ref}`config-conditions` is the guide
for users. With this in `~/.vcspull.yaml`:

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

On a machine named `laptop`, without `VCSPULL_ROLE`:

```vcspull-console
$ vcspull list
• django → ~/code/python/django (skipped here: hostname 'laptop' does not match 'workstation-*')
• flask → ~/code/python/flask (skipped here: env VCSPULL_ROLE is not set)
• requests → ~/code/python/requests
```

### The key

1. `if:` holds one or more of `env`, `hostname`, `username`, and
   `unix_group`. All of them must match.
2. Each takes one pattern or a list of patterns, and any pattern in the list
   may match. `env` maps variable names to patterns, and every variable named
   must match. The value is a mapping and not an expression, because a condition
   compares values and evaluates nothing. "Any" is the only useful reading of a
   list of hostnames, and lists read the same under every key. An entry that
   needs two Unix groups at once cannot say so.
3. A pattern is a glob, as in `vcspull list 'django*'`, and covers the whole
   value. `'[!w]*'` is the one form of negation a glob has. git also accepts `^`
   there, classes such as `[[:digit:]]`, and a backslash before a special
   character. Here all of these are ordinary characters, as in the patterns of
   `list`, `status`, and `sync`. Hostnames ignore case, because DNS does; git's
   [includeIf](https://git-scm.com/docs/git-config#_conditional_includes) with
   `hostname:` does not. Everything else is case-sensitive. That includes the
   names of variables, also on Windows, where Python
   [turns them into upper case](https://docs.python.org/3/library/os.html#os.environ):
   `env: {ProgramFiles: '*'}` never matches there, and `PROGRAMFILES` does.
   Ignoring case on Windows alone would make one file mean two things. A pattern
   that starts with `*` or `[` needs quotes, because YAML gives both a meaning
   of its own. Some machines print a full name such as `laptop.example.com` for
   `hostname`, and `[laptop, laptop.*]` matches both forms. Ansible's fact of
   that name is always the short one.
4. Any other shape fails when the file loads. An unknown key is an error and
   never a condition that is quietly false. With this in `invalid.yaml`:

   ```yaml
   ~/code/python/:
     django:
       repo: git+https://github.com/django/django.git
       if:
         host: laptop
   ```

   ```vcspull-console
   $ vcspull list --file invalid.yaml
   vcspull: invalid.yaml: '~/code/python/' -> 'django'.if.host: unknown condition; expected one of env, hostname, username, unix_group
   ```

   An expression, such as `if: hostname == 'laptop'`, is an error that shows a
   mapping to write instead. YAML has errors of its own here, such as a pattern
   `*` without quotes. The message for those names the file and the line too.

   Conditions under a workspace root are an error, and so are conditions
   without `if:`. v1.74.0 reads a top-level `hostname: laptop` as a workspace
   root, and syncs every entry in the file. The commands that write
   configuration, {ref}`add <cli-add>`, {ref}`discover <cli-discover>`,
   {ref}`import <cli-import>`, {ref}`fmt <cli-fmt>`, and
   {ref}`migrate <cli-migrate>`, refuse such a file and exit with 1. Otherwise
   `add`, which writes under the first root if none is given, could put a
   repository inside an `env:`, and the mistake would look like a directory from
   then on.

   `if` and the names of the conditions are reserved: no repository and no
   workspace root can have one of them, whatever its value. The value cannot
   tell the two apart, because a variable can hold an address, as in
   `env: {HTTP_PROXY: 'http://proxy:3128'}`. A repository called `env` gets
   another name, and `path:` keeps its checkout. A folder called `env` is written
   as `./env/`. `add` refuses a reserved name, and `discover` and `import` skip
   the repository and say so. The JSON Schema has the same rule.

### What is compared

5. The facts are the environment, the name `hostname` prints, the login name,
   and the names of the Unix groups the process is in. The login name is the
   first of `LOGNAME`, `USER`, `LNAME`, and `USERNAME` that is not empty, or
   else the one in the password database. Facts are read once per load, and
   only if an entry has `if:`. Checking a condition runs no command. The code
   that compares gets the facts as a plain value, so a test passes in the
   machine it needs and patches nothing.
6. An environment variable that is not set never matches. `'*'` matches any
   value, so it means "is set".
7. On a system without Unix groups, such as Windows, `unix_group` never
   matches, and the reason says so.
8. A reason names the variable, and the pattern if the variable is set, but
   never its value. `status` output ends up in logs, and a variable may hold a
   secret.

### Where an entry does not apply

9. `sync` skips it and prints the reason, with `--all` and when a term names it.
   Naming an entry does not override its condition. The line shows the path,
   because two entries can share a name. Skipping is not a failure, and the exit
   status stays 0. The summary counts what was skipped, also with
   `--summary-only`:

   ```vcspull-console
   $ vcspull sync flask
   - skipped ~/code/python/flask: env VCSPULL_ROLE is not set

   Summary: 0 repos, 0 synced, 0 failed, 1 skipped
   ```

10. {ref}`status <cli-status>`, {ref}`list <cli-list>`, and {ref}`search
    <cli-search>` show it with the reason. In JSON their rows carry
    `skip_reason`, `null` where the entry applies. `sync` emits a row with
    `"status": "skipped"`, and with `--dry-run` one with `"action": "skipped"`.
    `status` counts it as skipped, not as missing, and says if a checkout is
    still there. It does not look inside that checkout, so uncommitted work in
    it goes unreported. `worktree` prints the reason in text; its JSON has a row
    per worktree and none for a skipped entry.
11. No command deletes a checkout or a worktree because its entry does not
    apply. {ref}`vcspull worktree prune <cli-worktree-prune>` keeps every
    worktree that a skipped definition names, also one that reaches the checkout
    under another name. A variable that is not set in one shell must not cost a
    worktree. A definition that is replaced, not skipped,
    gets no such protection, as in v1.74.0.

### Scopes

12. Conditions are checked before files merge. When several files define the
    same entry, the strongest definition that applies here wins. A stronger file
    can replace `flask` with a fork on one machine, and every other machine
    keeps the original. If no definition applies, the strongest one is reported
    as skipped. Seven things follow:

    - A definition that is skipped hands over to a weaker one. If a job forgets
      to set the variable, `sync` points `origin` at the original in place of
      the fork, and the commits of the fork stay in the checkout. If the two
      have diverged, `sync` reports a failure. So `sync`, `list`, `search`,
      `status`, and `worktree` warn when the two differ in URL, backend, target,
      or alias, because each of these changes what is checked out or how to
      select it. A stronger definition that wins gets the same warning today if
      its URL differs. They say nothing when only other keys differ, such as
      `git.depth`. By rule 6 of {ref}`ADR 0002
      <adr-structural-project-containment>` JSON output has no warnings.
      {ref}`vcspull config ls <cli-config>` names each skipped definition with
      its reason.
    - A skipped definition that hands over takes its alias with it. `vcspull
      sync fork-flask` then finds nothing, after the warning above. Rule 11 of
      {ref}`ADR 0001 <adr-repository-aliases>` gives an alias that a stronger
      file takes away a warning of its own, with both definitions listed. There
      the alias is gone; here it is in use on another machine.
    - A definition that is skipped neither gives groups to one that applies nor
      takes any away. Rule 8 of {ref}`ADR 0003 <adr-repository-groups>` stops
      `--group` with an error if no entry carries the name. A name that an entry
      carries on another machine is no such error, because one script has to
      work on every machine. That covers a name that a skipped definition would
      add, and one that a definition with `if:` takes away here. It selects
      nothing here, and a line gives the entry, the file, and the reason.
    - A stronger entry without `if:` applies everywhere. A project file can
      lift a condition this way. An alias is protected from that, and a
      condition is not: it says where one definition applies, not what the
      repository is called, and a project file reaches only its own directory.
    - A project entry gets the alias of the definition it replaces. Without a
      weaker definition that is the skipped one, so the alias stays protected.
      Otherwise it is the weaker one, whose alias is in use everywhere here.
    - Put the second definition in another file. Two sections of one file that
      spell a workspace root the same way are joined first. The first definition
      is kept whether it applies or not, unless a later one is pinned.
      `discover` and `fmt` join other spellings too, as in v1.74.0. When a
      command writes the joined sections back, the definition left out is gone
      from the file. The warning they print says to use two files if either
      definition has `if:`. git reads every `includeIf` section of a file.
      Here joining comes first, because it decides what the file defines, and
      that is the same on every machine.
    - For the commands that read, an alias counts as shared only between entries
      that apply here, because a term never syncs two entries when one of them
      is skipped. `add --alias` and `fmt` count every entry, as rule 14 says.
13. A project file cannot use `env`, for the reason given under
    [Letting project files use `env`](#letting-project-files-use-env). This
    extends {ref}`ADR 0002 <adr-structural-project-containment>`: vcspull skips
    the file with a warning that names the entry, and `add`, `discover`, `fmt`,
    and `migrate` leave the file as it is, as they do for `hg.ssh`. `worktree
    prune` keeps the worktrees it names, as rule 11 says for an entry. `--file`
    still loads it.
14. The commands that write configuration do not check conditions. `add`,
    `discover`, `import`, `fmt`, and `migrate` see the same entries on every
    machine, so an entry skipped here is still configured, and an entry that
    stays keeps its conditions. `add`, `discover`, and `import` also leave out a
    repository whose entry in another file has `if:`. Theirs would have none,
    and the repository would apply on every machine. A mistake elsewhere in that
    file hides no condition: v1.74.0 adds next to a file that does not load, so
    they read what they can of it, and warn if it cannot be parsed, except in
    `import` with JSON output. Without `if:` a second definition selects what
    the first did, and `add` still writes it, as in v1.74.0. The cost shows in
    aliases. By rules 13 to 15 of {ref}`ADR 0001 <adr-repository-aliases>`,
    `add --alias` edits the definition in use and loads the file again to check.
    Here it edits the strongest definition and checks without conditions, so it
    does the same on every machine. Where that definition is skipped, the alias
    selects nothing, so the preview says when an entry has an `if:`.
    `add --alias` also refuses an alias that an entry has only on another
    machine, or only where a stronger definition is skipped. The `path:` of an
    entry with `if:` may name a home that this machine lacks. `add`, `discover`,
    and `import` write no condition.

### A whole file

15. `if:` at the top of a file holds the same mapping as on an entry, and counts
    for every entry in the file as if each had it. An entry with an `if:` of its
    own needs both to match. So rules 5 to 14 hold unchanged: a file that does
    not apply hands each entry over to a weaker file, `worktree prune` keeps
    what it names, and a project file cannot use `env` there either.
16. If the file does not apply, that is the reason for each of its entries,
    whatever their own conditions say. `sync` prints one line for the file in
    place of one per entry, and so does `config ls`. JSON has a row per entry.
17. The file is read and checked on every machine. A mistake in it is an error
    everywhere, as rule 4 says for an entry. A second `if:` at the top is an
    error, because joining the two, as sections of a workspace root are joined,
    would leave open which one counts.
18. The commands that write configuration keep the condition, as the first key of
    the file. `add`, `discover`, and `import` warn if the file they write to does
    not apply here, because the next `sync` would skip what they added.

## Options considered

### The name `if` (chosen)

Dotfiles already say `if` next to this file. git's
[includeIf](https://git-scm.com/docs/git-config#_conditional_includes) has
`hostname:` with a pattern, and
[GitHub Actions](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idif)
and [GitLab](https://docs.gitlab.com/ci/yaml/#rulesif) call a condition `if`. In
both of these it holds an expression, so people may write one here. That is why
rule 4 answers an expression with the mapping to write.

`when` is the other common name, and the closest alternative. In
[Ansible](https://docs.ansible.com/projects/ansible/latest/playbook_guide/playbooks_conditionals.html)
it holds an expression, as `if` does elsewhere. It also means a time: GitLab has
[`when: delayed`](https://docs.gitlab.com/ci/yaml/#when) next to `if`.

`match` was rejected because it reads as which repositories to select. `match:
{hostname: github.com}` looks right and would skip the entry on every machine
without an error.

`if` is a keyword in Python, so a class body cannot declare it. `RepoEntryDict`
takes the key from a `TypedDict` written as a call.

### `if:` on the entry (chosen)

The condition sits where the reader looks to learn why a repository is or is not
here. The commands that write configuration carry an entry's keys through.
v1.74.0 could write a list inside an entry back as `[]`, which
[#643](https://github.com/vcs-python/vcspull/pull/643) fixed.

The cost is repetition: twenty entries for one machine need `if:` twenty
times. A YAML anchor on the `if:` of the first entry states a condition once,
but a command that rewrites the file may write it out again on every entry. A
file with a condition of its own is the shorter answer for a large set.

### `if:` at the top of a file (chosen)

One `if:` at the top of `workstation.yaml` covers every entry in it. That is the
shortest form for a machine with many repositories of its own, and every machine
can link the same files
([#641](https://github.com/vcs-python/vcspull/issues/641)). It came after `if:`
on an entry, because a top-level key was always a workspace root. The reader now
takes it out before any command walks the roots, and saving puts it back.

`$if` was considered, to set the key apart from workspace roots. Since rule 4
reserves `if`, no root can have that name, and one word for both places is
easier to remember.

The cost falls on older releases. v1.75.0 refuses the file. v1.74.1 refuses some
of these conditions and reads others, such as `if: {hostname: laptop}`, as a
workspace root holding a repository called `hostname`. It then syncs every entry
in the file. No name for the key would avoid that.

### `if:` on a workspace root or a group

One `if:` under `~/code/rust/` would cover every entry in that root. The change
is smaller than for a whole file: `add`, `migrate`, and plain `fmt` in v1.74.0
already carry an unknown key under a root through unchanged. The loader,
`discover`, and `fmt --style` would have to learn that this key is not a
repository. Deferred to
[#642](https://github.com/vcs-python/vcspull/issues/642), because it raises
questions that this record does not answer, such as what happens when two files
give one root different conditions. Rule 4 keeps the place free.

Groups ({ref}`ADR 0003 <adr-repository-groups>`) are names on entries and have
no definition of their own. If they get one, a condition could go there.
Deferred until then.

### Letting the command line override a condition

[Docker Compose](https://docs.docker.com/compose/how-tos/profiles/) starts a
service that is named even if its profile is inactive.
[pytest](https://docs.pytest.org/en/stable/how-to/skipping.html) does not: a
test marked `skipif` is skipped even when its node id is given. Rejected:
`vcspull sync flask` in a setup script would then do different things from the
same line with `--all`, and a glob such as `'flask*'` names nothing in
particular. A variable can be set for one run, as in
`VCSPULL_ROLE=web vcspull sync flask`. A hostname or a group cannot. Such an
entry has to be edited, or put in another file that is passed with `--file`.

### Negation

Rejected. In
[Kubernetes](https://kubernetes.io/docs/concepts/overview/working-with-objects/labels/),
`NotIn` and `!=` also select objects that lack the label. The same rule here
would apply an entry on a machine that cannot answer the question, such as "not
in `wheel`" on a system without groups. List the machines that should have the
entry, or give them a variable.

### An error for `unix_group` on Windows

An error would stop the whole file from loading, on the one machine where the
condition is most useful. The point of a condition is that one file can be read
everywhere.

### Checking conditions after files merge

Simpler to implement, since each entry is then checked once. Rejected: a
condition in a stronger file would also hide the weaker definition, so an entry
meant for the workstation would remove the repository from every other machine.

### Letting project files use `env`

`sync` contacts the hosts a file names. A cloned project could list one entry
per possible first letter, each with a pattern such as `API_TOKEN: 'a*'`, and
its server would learn the variable from the request it receives. Rejected for
`env`. A hostname, username, or group name leaks the same way. That is accepted,
because none of them is meant to be secret and a variable may be.

## Consequences

- One shared configuration syncs a different set on each machine. `vcspull
  status` gives the reason for each entry that is skipped, and `vcspull config
  ls` for each definition.
- Configurations without `if:` select what they selected before. JSON rows
  gain a field, and the `status` and `sync` summaries gain a count. The
  exception is a file with a reserved name, as rule 4 describes. It is now
  refused, and the repository or the workspace root has to be renamed
  ([#679](https://github.com/vcs-python/vcspull/issues/679)).
- vcspull 1.69.0 through 1.74.1 refuse a file that uses the key, with
  `'~/code/python/' -> 'django'.if: unknown key` and exit status 1. Older
  releases ignore the key and sync the entry everywhere. At the top of a file,
  only v1.76.0 and later read it, and v1.74.1 may sync the whole file. Upgrade
  every machine that shares a configuration before adding it.
- A condition on a variable depends on how vcspull was started. `cron` and
  systemd do not read a shell profile, so a scheduled `sync --all` skips the
  entry unless the job sets the variable. It prints the reason and exits 0, or
  syncs a weaker definition as rule 12 describes.
- Conditions choose what to sync. They protect nothing: anyone who can edit the
  file or set `LOGNAME` can change the outcome.
- `if` is a mapping of strings and lists on an entry, a shape that carries
  over to JSON and to the planned TOML format
  ([#464](https://github.com/vcs-python/vcspull/issues/464)).

## Not decided here

- **More facts**, such as the operating system or architecture. Each would be
  one more key under rule 1, and older releases would refuse it by name.
- **A command that explains one entry.** `status` and `config ls` print the
  reasons today, and {ref}`vcspull facts <cli-facts>` prints what conditions
  compare on a machine.

## References

- [#627](https://github.com/vcs-python/vcspull/issues/627): Config cannot limit
  repositories by host, user, or environment
- Ansible, [conditionals](https://docs.ansible.com/projects/ansible/latest/playbook_guide/playbooks_conditionals.html):
  a task whose condition is false is skipped
- git, [`config.c`](https://github.com/git/git/blob/b8df996/config.c):
  `includeIf` treats an unknown condition as false, the outcome rule 4 avoids
- pytest, [`src/_pytest/skipping.py`](https://github.com/pytest-dev/pytest/blob/083dabb/src/_pytest/skipping.py):
  a skip carries its reason, and naming the test does not lift it (rules 9 and
  10)
- Docker Compose, [profiles](https://docs.docker.com/compose/how-tos/profiles/):
  naming a service starts it without its profile, the outcome rule 9 avoids
- Kubernetes, [`staging/src/k8s.io/apimachinery/pkg/labels/selector.go`](https://github.com/kubernetes/kubernetes/blob/d699581/staging/src/k8s.io/apimachinery/pkg/labels/selector.go):
  `NotIn` matches an object without the label
- Salt, [`doc/faq.rst`](https://github.com/saltstack/salt/blob/e25996f/doc/faq.rst):
  facts a machine reports about itself are easy to change, so they are a poor
  guard for secrets
- CPython, [`Lib/getpass.py`](https://github.com/python/cpython/blob/v3.15.3/Lib/getpass.py):
  the variables a login name comes from (rule 5)
- CPython, [`Lib/fnmatch.py`](https://github.com/python/cpython/blob/v3.15.3/Lib/fnmatch.py):
  `fnmatch` follows the platform's case rules, so patterns use `fnmatchcase` to
  mean the same on every machine
- {ref}`adr-structural-project-containment`: what a project file may do
- {ref}`config-scopes`: how files in different scopes merge
