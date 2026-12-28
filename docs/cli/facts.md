(cli-facts)=

# vcspull facts

An entry with a {ref}`condition <config-conditions>` applies only on the
machines that match it. `vcspull facts` prints what this machine has to compare
with, so that you can copy a value into `if:` rather than guess how it is
spelled. Run it on the machine that the entry is for.

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: facts
```

## Writing a condition

With this in `~/.vcspull.yaml`:

```yaml
~/code/python/:
  flask:
    repo: git+https://github.com/pallets/flask.git
    if:
      env:
        VCSPULL_ROLE: work
```

On a machine named `laptop`, for the user `ana`:

```vcspull-console
$ vcspull facts
hostname: laptop
username: ana
unix_group: [ana]
# env: VCSPULL_ROLE is not set
```

The output is YAML, and its names are the keys of `if:`. Paste a line, or
several, under `if:` and the entry applies on this machine:

```yaml
if:
  hostname: laptop
  username: ana
```

- A list under `unix_group` means that one group is enough, so the list of your
  groups matches as it is. Keep the groups that say something about the machine,
  such as `docker`.
- A condition is a {ref}`pattern <config-conditions-keys>`, so a `*`, `?`, or
  `[` in a value is written to stand for itself.
- What this machine lacks is a comment. On Windows you see
  `# unix_group: this system has no Unix groups`.

## Environment variables

Of the environment, you see only the variables that a condition compares, each
with whether it is set. vcspull never prints a value, in any form of output,
because a variable may hold a secret. A variable that is set to nothing counts
as set, as it does for `if:`.

The names come from every definition in the {ref}`configuration files in effect
<config-scopes>`, also one that is skipped here or replaced by a stronger file.
A project file that vcspull skips adds none. With `--file`, the names are those
of that file.

These lines are comments, because a condition on a variable needs a value, and
vcspull prints none. Write it yourself, as in `env: {VCSPULL_ROLE: work}`.

## One value

Name a key to print its value alone, for a script:

```vcspull-console
$ vcspull facts hostname
laptop
```

The value is as the machine has it, without quotes or escapes. `unix_group`
prints one group per line, and `env` one variable per line:

```vcspull-console
$ VCSPULL_ROLE=work vcspull facts env
VCSPULL_ROLE: set
```

If there is nothing to print, such as `unix_group` on Windows, the reason is on
standard error and the exit status is 1.

## JSON output

`--json` prints one object, and `--ndjson` prints it on one line:

```vcspull-console
$ vcspull facts --ndjson
{"hostname": "laptop", "username": "ana", "unix_group": ["ana"], "env": {"VCSPULL_ROLE": false}}
```

`env` says for each variable whether it is set, and what this machine lacks is
`null`. With a key, the object has that key only:

```console
$ vcspull facts unix_group --json
```

## When a file cannot be used

The machine's values are printed whatever state your configuration is in, and
without one. A file that cannot be read, or a project file that vcspull skips,
is named on standard error with the reason. Its variables are left out, and the
exit status stays 0. JSON output has no such warnings. A `--file` that does not
exist is an error.

`vcspull facts hostname`, `username`, and `unix_group` do not read your configuration,
so a script that uses them gets no warnings about it.
