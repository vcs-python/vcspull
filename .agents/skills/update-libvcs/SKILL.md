---
name: update-libvcs
description: "Use when asked to update, bump, or upgrade libvcs in vcspull, or check for new libvcs releases; splits bump, code, test, and CHANGES commits."
argument-hint: "[target-version] [--dry-run] [--no-pr]"
---

# Update libvcs in vcspull

Update vcspull's `libvcs` dependency on a dedicated branch as separate atomic
commits: dependency lock bump, source adaptation, test updates, and `CHANGES`.

<invocation-arguments>
$ARGUMENTS
</invocation-arguments>

If `$ARGUMENTS` is unexpanded, read optional arguments from the user's request:

- `<target-version>`: specific `libvcs` version to target (defaults to the
  latest published release).
- `--dry-run`: inspect upstream changes, report the impact tier, and stop
  before editing files or creating a branch.
- `--no-pr`: stop after local verification without pushing or opening a PR.

## 1. Inspect current and upstream versions

Read the current `libvcs` constraint from `pyproject.toml`:

```console
$ grep 'libvcs' pyproject.toml
```

Check the currently installed `libvcs` package version:

```console
$ uv pip show libvcs
```

Check available PyPI versions:

```console
$ uv run python -m pip index versions libvcs
```

If a local `~/work/python/libvcs` checkout exists, fetch tags and inspect the
commit range and `CHANGES` between the current floor and target version:

```console
$ git -C ~/work/python/libvcs fetch --tags origin
```

```console
$ git -C ~/work/python/libvcs log v<current>..v<target> --oneline
```

If `~/work/python/libvcs` is absent, read the target release notes from
`https://github.com/vcs-python/libvcs/blob/v<target>/CHANGES`.

If vcspull already requires the latest version and no `<target-version>` was
requested, report `vcspull is already on libvcs v<current>` and stop.

Classify the update before editing:

- Maintenance bump (no API or behavior impact on vcspull): 2 commits
  (`pyproject.toml` + `uv.lock`, then `CHANGES`).
- Adaptation (renamed symbols, changed signatures, or changed command/sync
  output): 3-4 commits (dependency bump, `src/` adaptation, `tests/` updates,
  `CHANGES`).
- Feature adoption (exposing new `libvcs` options or capabilities in vcspull):
  3-5 commits (dependency bump, feature + tests, `CHANGES`).

If `--dry-run` is set, report the version delta, upstream highlights, and
planned commit sequence, then stop. Otherwise present the plan and confirm with
the user before editing (if no question tool is available and the user did not
already authorize edits, print the plan and stop).

## 2. Bump pyproject.toml and uv.lock

Create a branch for the update:

```console
$ git checkout -b update-libvcs-<target>
```

Update `dependencies` in `pyproject.toml` using vcspull's minor-series range
constraint (for example `"libvcs>=0.47.0,<0.48.0"`).

Check `pyproject.toml` for any `[tool.uv.sources]` override pointing `libvcs`
at a git branch or local path and remove it before locking so `uv.lock`
resolves against PyPI.

Refresh the lockfile (pass `--refresh-package libvcs` when the release was just
published to PyPI):

```console
$ uv lock --upgrade-package libvcs
```

Sync the environment and verify the resolved version:

```console
$ uv sync --all-extras --dev
```

```console
$ uv run python -c "import libvcs; print(libvcs.__version__)"
```

Stage only `pyproject.toml` and `uv.lock` and commit:

```text
py(deps) libvcs <old> -> <new>

See also: https://libvcs.git-pull.com/history.html#libvcs-<version-slug>
```

The anchor slug replaces dots with hyphens and appends the release date when
known (for example `libvcs-0-44-0-2026-06-21`).

## 3. Adapt vcspull source

Skip this step when `libvcs` has no breaking or adopted API changes.

Locate `libvcs` call sites across `src/vcspull/`:

```console
$ git grep -n 'libvcs' src/
```

Update imports, type annotations, options, and sync/worktree call sites, plus
NumPy docstrings and doctests on any new or changed functions.

Verify types and tests before committing `src/` changes:

```console
$ uv run ty check --error-on-warning .
```

```console
$ uv run pytest
```

Stage only `src/` files (and `schemas/` if config schema types changed and
`scripts/generate_schema.py` was rerun) and commit with a blank line between
`why:` and `what:`:

```text
<scope>(fix|feat[detail]): <concise description>

why: <upstream API change or user capability>

what:
- <specific code change>
```

## 4. Adapt tests

Skip this step when existing tests already pass and no new behavior needs
coverage.

Add or update tests in `tests/` using `libvcs.pytest_plugin` fixtures
(`create_git_remote_repo`, `git_repo`, `svn_repo`, `hg_repo`) and `NamedTuple`
parametrization per `.github/CONTRIBUTING.md`.

Run the test suite:

```console
$ uv run pytest
```

Stage only `tests/` (and `conftest.py` if touched) and commit:

```text
tests(fix|feat[detail]): <concise description>

why: <behavior or fixture change from libvcs <new>>

what:
- <specific test update>
```

## 5. Update CHANGES

Insert changelog entries immediately below
`<!-- END PLACEHOLDER - ADD NEW CHANGELOG ENTRIES BELOW THIS LINE -->` in
`CHANGES`, following `.github/WRITING.md` subheading order (`### Breaking
changes`, `### Dependencies`, `### What's new`, `### Fixes`,
`### Documentation`, `### Development`) and writing no unreleased lead
paragraph:

- Record the floor bump under `### Dependencies`:

  ```markdown
  ### Dependencies

  Minimum `libvcs>=<new>` (was `>=<old>`). <One or two sentences on what the
  floor change brings or guards (#PR).>
  ```

- When vcspull adopts user-visible features, document each deliverable under
  `### What's new` as `#### <Deliverable title> (#PR)` followed by prose
  paragraphs (not bullets).
- Put bug fixes under `### Fixes` and breaking vcspull config/CLI changes under
  `### Breaking changes` with `# Before` / `# After` blocks. Use `(#???)` only
  when no PR number exists yet, and replace it once the PR opens.

Stage only `CHANGES` and commit:

```text
docs(CHANGES) Note libvcs v<new> bump
```

## 6. Run gates and open PR

Run all repository quality gates:

```console
$ uv run ruff format .
```

```console
$ uv run ruff check . --fix --show-fixes
```

```console
$ uv run ty check --error-on-warning .
```

```console
$ uv run pytest
```

Review the branch commit stack:

```console
$ git log --oneline origin/master..HEAD
```

If `--no-pr` is set, stop here and report the branch and commits. Otherwise
push the branch and open the pull request (keep PR body lines unwrapped per
`.github/WRITING.md`):

```console
$ git push -u origin update-libvcs-<target>
```

```console
$ gh pr create --title "py(deps) libvcs <old> -> <new>" --body-file <body-file>
```

## Commit exemplars

Maintenance floor bump (`72487b34`, `5c8b2859`):

```text
py(deps) libvcs 0.43.0 -> 0.44.0

See also: https://libvcs.git-pull.com/history.html#libvcs-0-44-0-2026-06-21
```

```text
docs(CHANGES) Note libvcs v0.44.0 bump
```

Feature and API adaptation bump (`07d5fc5a` + adaptation commits):

```text
py(deps) libvcs 0.46.0 -> 0.47.0

why: Consume typed checkout positions, backend options, partial-clone
filters, dirty-checkout recovery, and locked worktree creation from the
released libvcs 0.47.0 package on PyPI.

what:
- Require libvcs>=0.47.0,<0.48.0 in pyproject.toml
- Refresh uv.lock against PyPI
```
