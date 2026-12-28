(cli-import-gitlab)=

# vcspull import gitlab

Import repositories from [GitLab](https://gitlab.com) or a self-hosted
GitLab instance.

## Command

```{eval-rst}
.. argparse::
    :module: vcspull.cli
    :func: create_parser
    :prog: vcspull
    :path: import gitlab
```

## Subgroup targeting

Use slash notation to target a specific subgroup or sub-subgroup directly:

```console
$ vcspull import gl my-group/my-subgroup \
    --mode org \
    --workspace ~/code/
```

```console
$ vcspull import gl my-group/my-subgroup/my-leaf \
    --mode org \
    --workspace ~/code/
```

The `TARGET` argument accepts any depth of slash-separated group path.

## Group flattening

When importing a GitLab group with `--mode org`, vcspull preserves subgroup
structure as nested workspace directories by default. Use `--flatten-groups` to
place all repositories directly in the base workspace:

```console
$ vcspull import gl my-group \
    --mode org \
    --workspace ~/code/ \
    --flatten-groups
```

### Workspace structure by target and flag

Given a group tree `my-group → sub → leaf`, importing from `~/code/`:

| Target | `--flatten-groups` | Workspace sections written |
|--------|:-----------------:|---------------------------|
| `my-group` | no | `~/code/`, `~/code/sub/`, `~/code/sub/leaf/` |
| `my-group` | yes | `~/code/` only |
| `my-group/sub` | no | `~/code/`, `~/code/leaf/` |
| `my-group/sub` | yes | `~/code/` only |
| `my-group/sub/leaf` | no | `~/code/` only (leaf — no further nesting) |
| `my-group/sub/leaf` | yes | `~/code/` only |

When the target is already the deepest group (a leaf), `--flatten-groups` has
no effect — all repositories already land in the base workspace.

## Including shared repositories

By default, repositories shared into a group from another namespace are
excluded. Use `--with-shared` to include them when importing in `--mode org`:

```console
$ vcspull import gl my-group \
    --mode org \
    --workspace ~/code/ \
    --with-shared
```

`--with-shared` has no effect in user mode or search mode; a warning is
emitted if the flag is passed in those contexts.

## Archived groups and subgroups

By default, `vcspull import gitlab` excludes archived projects, projects inside
archived groups or ancestor subgroups, and groups or projects scheduled for
delayed deletion. You do not need `--skip-group` to keep retired subgroups out
of your {ref}`configuration <configuration>`.

Pass `--archived` when you want to import archived projects and archived
subgroups as well:

```console
$ vcspull import gl my-group \
    --mode org \
    --workspace ~/code/ \
    --archived
```

When a subgroup is archived on GitLab after an earlier import, running with
`--sync` or `--prune` removes its stale repository entries and drops any
workspace root section that pruning empties. For example, with this
`~/.vcspull.yaml` from before `my-group/legacy-team` was archived:

```yaml
~/code/:
  core:
    repo: git+git@gitlab.com:my-group/core.git
    metadata:
      imported_from: gitlab:my-group
~/code/legacy-team/:
  old-api:
    repo: git+git@gitlab.com:my-group/legacy-team/old-api.git
    metadata:
      imported_from: gitlab:my-group
```

Preview the reconciliation first with `--dry-run`:

```vcspull-console
$ vcspull import gl my-group \
    --mode org \
    --workspace ~/code/ \
    --sync \
    --dry-run
→ Fetching repositories from GitLab...

✓ Found 1 repositories
[DRY-RUN] Would prune: old-api (no longer on remote)
[DRY-RUN] Would remove empty workspace section: ~/code/legacy-team/
[DRY-RUN] Would prune 1 stale entries
[DRY-RUN] 1 repositories unchanged

→ Dry run complete. Would write to ~/.vcspull.yaml
```

Running `vcspull import gl my-group --mode org --workspace ~/code/ --sync`
removes both `old-api` and the emptied `~/code/legacy-team/` workspace root:

```yaml
~/code/:
  core:
    repo: git+git@gitlab.com:my-group/core.git
    metadata:
      imported_from: gitlab:my-group
```

Pre-existing empty workspace sections (`~/placeholder/: {}`) and sections that
still hold {ref}`pinned <config-pin>` or untracked entries are left intact. To
keep a specific repository checkout after its GitLab subgroup is archived, pin
that entry against `import` updates:

```{literalinclude} ../../../examples/gitlab-subgroups.yaml
:language: yaml
```

If you target a subgroup directly (`vcspull import gl my-group/legacy-team
--mode org --workspace ~/code/legacy-team/ --sync`) after that subgroup or an
ancestor group is archived, vcspull confirms the group's archived status with
GitLab before pruning stale `gitlab:my-group/legacy-team` entries; an
unauthenticated empty response on an active group never prunes existing
entries.

On `gitlab.com` and self-hosted GitLab 18.8 or newer, GitLab filters inactive
ancestor namespaces server-side in a single listing request. On self-hosted
GitLab releases earlier than 18.8, vcspull falls back automatically to
inspecting the target group and its descendant groups so archived subgroups are
still excluded.

## Skipping subgroups

Use `--skip-group` to exclude all repositories whose owner path contains a
specific group name segment. Matching is case-insensitive and segment-based:

```console
$ vcspull import gl my-group \
    --mode org \
    --workspace ~/code/ \
    --skip-group bots
```

Repeat the flag to skip multiple groups:

```console
$ vcspull import gl my-group \
    --mode org \
    --workspace ~/code/ \
    --skip-group bots \
    --skip-group archived
```

The flag matches any path segment: `--skip-group bots` skips repos owned by
`my-group/bots` or `my-group/bots/subteam` but not `my-group/robotics`.

> **Note**: Passing the root group name itself (`--skip-group my-org` when
> importing `my-org`) will silently exclude every repository, since all repo
> paths include the root group as a path segment.

## Authentication

- **Env vars**: `GITLAB_TOKEN` (primary), `GL_TOKEN` (fallback)
- **Classic personal access token**: `read_api` scope (minimum for private
  groups/projects, search mode, and self-hosted version detection)
- **Fine-grained personal access token**: grant **Group: Read** and **Project:
  Read** on the **Group and project** resources tab (plus **Global Search: Use**
  on the **User and instance** tab if you use `--mode search`)
- **Create at**: <https://gitlab.com/-/user_settings/personal_access_tokens>
  (self-hosted: `https://<instance>/-/user_settings/personal_access_tokens`)

Set the token:

```console
$ export GITLAB_TOKEN=glpat-...
```

Then import:

```console
$ vcspull import gl myuser --workspace ~/code/
```
