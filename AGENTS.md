# AGENTS.md

vcspull manages and synchronizes many git, svn, and mercurial repositories
from a single YAML or JSON configuration file, via the `vcspull` CLI.

Follow the conventions already in the tree, and keep a change scoped to what
was asked for.

## What is here

| Path | What it is |
| ---- | ---------- |
| `src/vcspull/cli/` | CLI subcommands: `sync`, `add`, `discover`, `import`, `list`, `search`, `status`, `fmt`, `migrate`, `worktree` |
| `src/vcspull/config.py` | Load and parse the YAML/JSON workspace configuration |
| `src/vcspull/_internal/` | Implementation detail; no stability guarantee across versions |
| `src/vcspull/exc.py` | Exceptions |
| `src/vcspull/log.py` | CLI logging setup and formatters |
| `tests/` | pytest suite |
| `docs/` | Sphinx documentation source |
| `docs/_ext/` | Custom Pygments lexers and doctested extension code |
| `scripts/` | Runtime dependency smoke test |
| `CHANGES` | Changelog, rendered at `docs/history.md` |

## Which policy applies

- Documentation, user-facing text, `CHANGES`, release notes, commit messages,
  docstrings, and source comments:
  [.github/WRITING.md](.github/WRITING.md)
- Design, planning, and pull request review decisions:
  [REVIEW.md](REVIEW.md)
- Environment, the gates, tests, documentation builds, releases, and pull
  requests: [.github/CONTRIBUTING.md](.github/CONTRIBUTING.md)

Each of those is the single home for its subject. Where a rule seems to be
stated twice, the file listed above is the one that governs.

## Change discipline

- Make the smallest coherent change that solves the verified problem; keep
  unrelated cleanup out of it.
- Reuse an existing file, helper, API, or test before adding a new one.
- Add a file only for a durable boundary — a distinct responsibility,
  independent reuse, or splitting an oversized module — not for a single-use
  helper or a one-line re-export.
- Add a test for every user-visible behaviour change, and a `CHANGES` entry
  for every change to the public API, CLI, configuration, or output.
- A passing gate is evidence only once it has been shown capable of failing.
  Pair a new test with a deliberate break that proves it bites.
- Before planning code changes, check the owning module and sibling entry
  points against [REVIEW.md](REVIEW.md).

vcspull's release cadence is coupled to `libvcs`, which does the actual git,
svn, and hg work; `[tool.uv.exclude-newer-package]` in `pyproject.toml`
exempts `libvcs` and the documentation toolchain from the `exclude-newer`
cooldown so `uv sync` is never blocked on it. Never discard uncommitted work
without an explicit `--write`/`--yes`/confirmation from the caller — see
[the destructive-operation invariant](.github/WRITING.md#cli-output-and-error-messages).

## Python typing

Give callers the most precise signature that covers supported behavior. Use
`object` for a parameter only when every value is valid or when the function
accepts unknown input for validation. Narrow unknown values before using them.
Reserve `Any` for an inherently dynamic interface where Python cannot express
the input contract. Explain the reason there and keep unchecked values out of
the rest of the API.

Before weakening a type, inspect real callers and try a precise alternative.
A union can describe known alternatives, a protocol can name the operations a
caller must provide, and a type parameter can preserve the relationship between
an input and its result. Try both a supported call and a plausible misuse with
ty. Check what downstream callers infer, whether the error is understandable,
and whether existing valid calls still work. Never widen a type, cast a value,
or suppress a diagnostic solely to make the checker pass.

## References

- Changelog: `CHANGES` (rendered at <https://vcspull.git-pull.com/history.html>)
- Documentation: <https://vcspull.git-pull.com>
- Upstream VCS layer: [libvcs](https://github.com/vcs-python/libvcs)
