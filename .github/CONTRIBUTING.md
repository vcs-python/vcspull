# Contributing

Thanks for looking. A bug report with a reproduction, or a pull request that
fixes a verified problem, is the most useful contribution right now. Discuss
a substantial change via an issue before making it.

How this project writes prose — README, `CHANGES`, release notes, commit
messages, docstrings, and source comments — is set out separately in
[WRITING.md](WRITING.md). Read that before changing any of it. The constraints
every change is held to, and the map of what is where, are in
[AGENTS.md](../AGENTS.md).

## Getting set up

Install [git](https://git-scm.com/) and
[uv](https://docs.astral.sh/uv/getting-started/installation/), clone the
repository, then install the dependency groups:

```console
$ uv sync --all-extras --dev
```

## The gates

CI is the order of record; every gate it runs has to pass before a change is
done (see `.github/workflows/tests.yml`).

Format:

```console
$ uv run ruff format .
```

Lint:

```console
$ uv run ruff check . --fix --show-fixes
```

Type-check:

```console
$ uv run ty check --error-on-warning .
```

ty checks every maintained Python file. Ruff checks function annotations.

Test:

```console
$ uv run py.test
```

Documentation is a gate, not a courtesy. Doctests under `src/vcspull`,
`docs/_ext`, and `scripts` are executed by `pytest`; `vcspull …` commands
shown in `docs/*.md` and in the CLI's help text are checked against the real
argument parser by the same test run. `README.md` is verified by neither
mechanism and stays honest by hand. Which check applies to which file, and
the one edit that silently deletes a doctest, are in
[WRITING.md](WRITING.md#documented-examples-that-run).

Before claiming a test or a gate works, show it failing. A gate that has
never been red is an assumption. For bug fixes and behavioral changes,
verify new or updated `pytest` regressions fail inside the real owner
call when modified production files are restored to `<base>` and newly
added production files are removed temporarily:

```console
$ : "${BITE_TEST:?set BITE_TEST to the regression test}" && \
  wt=$(mktemp -d) && \
  git worktree add --quiet --detach "$wt" HEAD && \
  ( cd "$wt" && \
    base=${BITE_BASE:-origin/master} && \
    git diff --name-only --no-renames "$base" HEAD | \
    grep -E '\.py$' | \
    grep -Ev '(^|/)tests?/|(^|/)conftest\.py$|(^|/)test_[^/]*\.py$|_test\.py$' \
      > bite.files && \
    git restore --source="$base" --worktree \
      --pathspec-from-file=bite.files && \
    { uv run pytest -rf "$BITE_TEST" 2>&1 | tee bite.log; \
      grep -E '^FAILED ' bite.log | \
        grep -F -- "$BITE_TEST" | \
        grep -Ev 'ImportError|ModuleNotFoundError'; } ); \
  bite=$?; \
  git worktree remove --force "$wt"; \
  test "$bite" -eq 0
```

This runs in a disposable `git worktree` at `HEAD`, so the checkout and any
uncommitted edit stay untouched; commit the change first. Set `BITE_TEST` to a
pytest node id such as `tests/test_x.py::test_name`. `BITE_BASE` defaults to
`origin/master`; set it to the pre-fix commit when the defect was introduced
earlier in the same pull request. The command succeeds only when the runner
reports that test as failed, and it prints the failure line. A missing runner,
a build error or an import error prints no such line, so it is not a bite.
Check that the printed failure is the assertion that describes the defect.

### Configuration schema

Regenerate the published editor schema after changing configuration types or
validation, using the first Python version in `.tool-versions`:

```console
$ uv run python scripts/generate_schema.py
```

Check the committed artifact without writing:

```console
$ uv run python scripts/generate_schema.py --check
```

The agreement tests validate original documents with standard JSON Schema
and the config loader. Schema dependencies belong in the development group;
keep them out of runtime imports.

### Imports and typing

- `from __future__ import annotations` at the top of every file — `ruff`'s
  isort configuration (`required-imports` in `[tool.ruff.lint.isort]`)
  enforces this; a missing one is a lint failure, not a style note.
- Namespace imports for the standard library: `import pathlib`, not
  `from pathlib import Path`. Third-party packages may use idiomatic
  `from X import Y` imports.
- `import typing as t`, accessed via the namespace: `t.NamedTuple`,
  `t.TYPE_CHECKING`, and so on.

Docstring conventions (NumPy style, doctest requirements) are in
[WRITING.md](WRITING.md#docstrings) — they are prose policy, not a workflow
step.

## Tests

Tests are written as standalone functions (`test_*`), not grouped into
`class TestFoo:` blocks — use descriptive function names and file
organization instead. This applies to pytest tests, not doctests.

`just test -m syrupy_snapshot` checks the ordinary and terminal goldens
on Python 3.12 or later. Refresh the selected goldens after changing CLI
output with the same marker.

```console
$ just test -m syrupy_snapshot --snapshot-update
```

Append a pytest node ID to refresh one case.

**libvcs fixtures.** The suite leans on libvcs's pytest plugin:
`create_git_remote_repo`, `create_svn_remote_repo`, `create_hg_remote_repo`
(factory fixtures), `git_repo`, `svn_repo`, `hg_repo` (pre-made repository
instances), and `set_home`, `gitconfig`, `hgconfig`, `git_commit_envvars`
(environment fixtures). Reach for these before writing a new one.

**Parametrized CLI tests** use `typing.NamedTuple` fixtures:

```python
class CLIFixture(t.NamedTuple):
    test_id: str
    cli_args: list[str]
    expected_exit_code: int


@pytest.mark.parametrize(
    list(CLIFixture._fields),
    CLI_FIXTURES,
    ids=[test.test_id for test in CLI_FIXTURES],
)
def test_cli_subcommands(...):
    ...
```

**Mocking.** `monkeypatch` for environment variables, globals, and
attributes; `mocker` (from `pytest-mock`) for application code. Document
every mock with a comment explaining what is mocked and why.

**Configuration file tests** go through the project's own helpers —
`vcspull.tests.helpers.write_config` or `save_config_yaml` — rather than a
direct `yaml.dump` or `file.write_text`.

**Logging assertions** read `caplog.records`, not `caplog.text`: scope
capture with `caplog.at_level(logging.DEBUG, logger="vcspull.cli")`, filter
records rather than index by position
(`[r for r in caplog.records if hasattr(r, "vcs_cmd")]`), and assert on the
structured fields (`record.vcs_exit_code == 0`) instead of string-matching
the rendered message. `caplog.record_tuples` cannot see `extra` fields — use
`caplog.records`.

**Runtime dependency smoke test.** Verifies the published wheel runs without
the dev/test extras by importing every `vcspull` module and exercising each
CLI subcommand with `--help` in an isolated environment:

```console
$ uv run \
    --isolated \
    --no-cache \
    --no-dev \
    --no-editable \
    --frozen \
    python scripts/runtime_dep_smoketest.py
```

The same check has a pytest wrapper behind a dedicated marker, and both are
network-dependent because `uv` builds the wheel in an isolated environment
with the runtime dependencies from `uv.lock`:

```console
$ uv run pytest \
    -m scripts__runtime_dep_smoketest \
    scripts/test_runtime_dep_smoketest.py
```

**Debugging a failing test.** Rerun on every file change with `just start`
(wraps [pytest-watcher](https://github.com/olzhasar/pytest-watcher)). Drop
into `pdb` on the first failure by setting `PYTEST_ADDOPTS`:

```console
$ env PYTEST_ADDOPTS="-x -s --pdb" just start
```

With [ipython](https://ipython.org/) installed, use its debugger instead:

```console
$ env PYTEST_ADDOPTS="--pdbcls=IPython.terminal.debugger:TerminalPdb" \
    just start
```

## Logging conventions

These rules guide new and changed logging code; existing code may not yet
conform.

- `logging.getLogger(__name__)` in every module; a `NullHandler` in library
  `__init__.py` files. Never configure handlers, levels, or formatters in
  library code — that is the application's job. The CLI's own configuration
  is in `vcspull.log.setup_logger`.
- Pass structured context via `extra` rather than folding it into the message
  string. Core keys are stable, scalar, and safe at any level: `vcs_cmd`,
  `vcs_type`, `vcs_url`, `vcs_exit_code`, `vcs_repo_path`,
  `vcspull_config_path`. Treat them as compatibility-sensitive — downstream
  users build dashboards and alerts on them. Heavy keys (`vcs_stdout`,
  `vcs_stderr`, both `list[str]`) are DEBUG-only and should be capped or
  truncated.
- `snake_case`, `vcs_`-prefixed keys; prefer stable scalars over ad-hoc
  objects.
- Lazy formatting: `logger.debug("msg %s", val)`, not an f-string. This skips
  the interpolation entirely when the level is filtered, and keeps
  aggregator grouping intact (an f-string makes every call site a unique
  message). Guard an expensive `val` with
  `if logger.isEnabledFor(logging.DEBUG)`.
- Increment `stacklevel` for each wrapper layer so `%(filename)s:%(lineno)d`
  and OTel's `code.filepath` point at the real caller; re-check whenever call
  depth changes.
- For an object with stable identity (a repository, a remote, a sync run),
  use `LoggerAdapter` instead of repeating the same `extra` on every call.
- Level by audience, not severity of code path:

  | Level | Use for | Examples |
  | ----- | ------- | -------- |
  | `DEBUG` | Internal mechanics, VCS I/O | VCS command + stdout, URL parsing steps |
  | `INFO` | Repository lifecycle, user-visible operations | Repository cloned, sync completed |
  | `WARNING` | Recoverable issues, deprecation, user-actionable config | Deprecated VCS option, unrecognized remote |
  | `ERROR` | Failures that stop an operation | VCS command failed, invalid URL |

  Config discovery noise belongs in `DEBUG`; only a surprising or
  user-actionable config issue rises to `WARNING`.
- `logger.exception()` only inside an `except` block you are not
  re-raising from. `logger.error(..., exc_info=True)` when the traceback is
  needed outside an `except` block. Avoid `logger.exception()` followed by
  `raise` — it duplicates the traceback.
- Avoid: f-strings/`.format()` in log calls; unguarded logging in hot loops;
  catch-log-reraise without adding context; `print()` for diagnostics;
  logging a secret env var's value (log the key name only); non-scalar
  ad-hoc objects in `extra`; requiring custom `extra` fields in a format
  string without a safe default (a missing key raises `KeyError`).

Message wording — lowercase, past tense, no trailing punctuation — and the
stdout/stderr split are prose policy, not a workflow step:
[WRITING.md](WRITING.md#cli-output-and-error-messages).

## Documentation

[Sphinx](https://www.sphinx-doc.org/) generates the documentation. Build it:

```console
$ just build-docs
```

Preview with live reload while editing:

```console
$ cd docs
```

```console
$ just start
```

`just build-docs` is also the only check that catches a broken MyST
cross-reference — build the docs before committing a change under `docs/`.
See [MyST roles](WRITING.md#markdown-and-cross-references) for the role and
anchor conventions the build enforces.

### Demo recordings

The animated demos under `docs/_static/demos/asciinema/*.gif` — embedded
in the CLI pages, the homepage, and the README — are rendered from the
asciinema casts beside them. The `/screen-record` skill records a cast and
renders it with `agg`. `setup-sandbox.sh`, committed one folder up, rebuilds
the config and repositories every recording drives against, so record again
from it rather than hand-editing a frame.

One post-step the skill does not do: **crop each shipped GIF to its
content.** `agg` renders the full terminal width, but a command's
output fills only part of it, leaving a wide horizontal band of dead space
that makes the demo read small once embedded. ffmpeg `cropdetect`,
ImageMagick `TrimBounds`, and `cropdetect=mode=mvedges` all fail on a
non-black, full-frame terminal capture — the background sits above the
black threshold, so every frame reads as content and nothing is trimmed.
The approach that holds is an ImageMagick union-trim that pads with the
terminal's *own* background:

```console
$ magick demo.gif -coalesce -fuzz 4% -trim +repage \
    -bordercolor "$(magick demo.gif[0] -format '%[pixel:p{0,0}]' info:)" \
    -border 10 \
    -layers Optimize \
    demo-cropped.gif
```

`-fuzz 4% -trim` crops to the content bounding box. Sampling the pad colour
from the GIF's own corner pixel — the terminal background — makes the 10px
margin bit-identical to the terminal, so it reads as breathing room rather
than a frame. Each crop adapts to its command: wide output stays wide,
short output tightens, and `-layers Optimize` keeps the file small.

## Releasing

Never create tags. Never push tags. The owner handles tagging and tag
pushes, because a tag triggers the publish workflow. See
[Release commits](WRITING.md#release-commits).

1. Update `CHANGES`: add the `## vcspull vX.Y.Z (YYYY-MM-DD)` header below
   the unreleased placeholder's `END PLACEHOLDER` marker.
2. Bump `version` in `pyproject.toml` and `__version__` in
   `src/vcspull/__about__.py` — both are hardcoded and must match; neither is
   derived from the other.
3. Commit the bump, then create a signed tag: `git tag -s v<version>`.
4. Push the branch, then push the tag: `git push --tags`.

Pushing the tag is what starts the release: `.github/workflows/tests.yml`'s
`release` job runs on `push` to a `refs/tags/*` ref, builds the package, and
publishes it to PyPI via trusted publishing. There is no separate manual
`uv build` / `uv publish` step.

## Pull requests

Use [REVIEW.md](../REVIEW.md) for design and pull request review.

One subject per pull request. Unrelated cleanup found along the way belongs
in its own commit, and usually in its own pull request.

Discuss a substantial change via an issue before making it.

Commit format is in [WRITING.md](WRITING.md#commits).

You may merge the pull request once you have the sign-off of one other
developer. If you do not have permission to do that, request a reviewer to
merge it for you.

## Decorum

- Participants will be tolerant of opposing views.
- Participants must ensure that their language and actions are free of
  personal attacks and disparaging personal remarks.
- When interpreting the words and actions of others, participants should
  always assume good intentions.
- Behaviour which can be reasonably considered harassment will not be
  tolerated.

Based on [Ruby's Community Conduct Guideline](https://www.ruby-lang.org/en/conduct/).

## Security

Please do not open a public issue for a vulnerability. Report it privately
through the repository's
[Security tab](https://github.com/vcs-python/vcspull/security/advisories/new)
on GitHub.
