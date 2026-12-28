"""CLI utilities for vcspull."""

from __future__ import annotations

import argparse
import builtins
import io
import logging
import os
import pathlib
import sys
import textwrap
import typing as t

from libvcs.__about__ import __version__ as libvcs_version

from vcspull import exc
from vcspull.__about__ import __version__
from vcspull.log import setup_logger
from vcspull.types import ConfigStyle
from vcspull.util import write_stderr, write_stdout

from ._colors import Colors, get_color_mode
from ._formatter import VcspullHelpFormatter
from .add import add_repo, create_add_subparser, handle_add_command
from .config import (
    config_ls,
    create_config_subparser,
)
from .discover import create_discover_subparser, discover_repos
from .facts import create_facts_subparser, show_facts
from .fmt import create_fmt_subparser, format_config_file
from .import_cmd import create_import_subparser
from .list import create_list_subparser, list_repos
from .migrate import create_migrate_subparser, migrate_config_file
from .search import create_search_subparser, search_repos
from .status import create_status_subparser, status_repos
from .sync import _exit_on_sigint, create_sync_subparser, stop_on_termination, sync
from .worktree import create_worktree_subparser, handle_worktree_command

log = logging.getLogger(__name__)


SubparserTuple: t.TypeAlias = tuple[
    argparse.ArgumentParser,  # sync
    argparse.ArgumentParser,  # list
    argparse.ArgumentParser,  # status
    argparse.ArgumentParser,  # search
    argparse.ArgumentParser,  # add
    argparse.ArgumentParser,  # discover
    argparse.ArgumentParser,  # fmt
    argparse.ArgumentParser,  # migrate
    argparse.ArgumentParser,  # import
    argparse.ArgumentParser,  # worktree
    argparse.ArgumentParser,  # config
]


def build_description(
    intro: str,
    example_blocks: t.Sequence[tuple[str | None, t.Sequence[str]]],
) -> str:
    """Assemble help text with optional example sections."""
    sections: builtins.list[str] = []
    intro_text = textwrap.dedent(intro).strip()
    if intro_text:
        sections.append(intro_text)

    for heading, commands in example_blocks:
        if not commands:
            continue
        title = "examples:" if heading is None else f"{heading} examples:"
        lines = [title]
        lines.extend(f"  {command}" for command in commands)
        sections.append("\n".join(lines))

    return "\n\n".join(sections)


CLI_DESCRIPTION = build_description(
    """
    Manage multiple VCS repositories from a single configuration file.
    """,
    (
        (
            "sync",
            [
                "vcspull sync --all",
                "vcspull sync --jobs 4 --all",
                'vcspull sync "django-*"',
                "vcspull sync libtmux-docs",
                "vcspull sync --group web",
                "vcspull sync --include-worktrees --all",
                "vcspull sync --dry-run --all",
                "vcspull sync -f ./myrepos.yaml --all",
                "vcspull sync -w ~/code myproject",
            ],
        ),
        (
            "list",
            [
                "vcspull list",
                'vcspull list "django-*"',
                "vcspull list libtmux-docs",
                "vcspull list --group maintained --group web",
                "vcspull list --tree",
                "vcspull list --json",
            ],
        ),
        (
            "search",
            [
                "vcspull search django",
                "vcspull search name:django url:github",
                "vcspull search --fixed-strings 'git+https://github.com/org/repo.git'",
                "vcspull search --ignore-case --any django flask",
            ],
        ),
        (
            "add",
            [
                "vcspull add ~/code/mylib",
                "vcspull add ~/src/mylib --workspace ~/code",
                (
                    "vcspull add ~/code/mylib "
                    "--url https://github.com/example/mylib.git --dry-run"
                ),
            ],
        ),
        (
            "discover",
            [
                "vcspull discover ~/code",
                "vcspull discover ~/code --recursive --yes",
                "vcspull discover ~/code -w ~/projects --dry-run",
            ],
        ),
        (
            "fmt",
            [
                "vcspull fmt",
                "vcspull fmt -f ./myrepos.yaml",
                "vcspull fmt --write",
                "vcspull fmt --all",
            ],
        ),
        (
            "import",
            [
                "vcspull import github torvalds -w ~/repos/linux --mode user",
                "vcspull import github django -w ~/study/python --mode org",
                "vcspull import gitlab gitlab-org/ci-cd -w ~/work --mode org",
                "vcspull import codeberg user -w ~/oss --json",
            ],
        ),
        (
            "facts",
            [
                "vcspull facts",
                "vcspull facts hostname",
                "vcspull facts --json",
            ],
        ),
    ),
)

SYNC_DESCRIPTION = build_description(
    """
    Synchronize VCS repositories.

    A term matches an entry's name or its alias ('alias:' key). A term that
    names an alias two entries share selects both. An entry whose 'if:' key
    does not match this machine is skipped, with the reason. The key compares
    env, hostname, username, or unix_group; VCSPULL_ROLE below stands for a
    variable of your own.
    """,
    (
        (
            None,
            [
                "vcspull sync --all",
                "vcspull sync --jobs 4 --all",
                'vcspull sync "django-*"',
                "vcspull sync libtmux-docs",
                "vcspull sync --group web",
                "vcspull sync --include-worktrees --all",
                "vcspull sync --dry-run --all",
                "VCSPULL_ROLE=web vcspull sync --all",
                "vcspull sync -f ./myrepos.yaml --all",
                "vcspull sync -w ~/code myproject",
            ],
        ),
    ),
)

LIST_DESCRIPTION = build_description(
    """
    List configured repositories.

    A term matches an entry's name or its alias. An entry whose 'if:' key does
    not match this machine is listed as skipped, with the reason.
    """,
    (
        (
            None,
            [
                "vcspull list",
                'vcspull list "django-*"',
                "vcspull list libtmux-docs",
                "vcspull list --group maintained --group web",
                "vcspull list --tree",
                "vcspull list --json",
            ],
        ),
    ),
)

SEARCH_DESCRIPTION = build_description(
    """
    Search configured repositories.

    Search patterns are regular expressions by default, matched against names
    and aliases among other fields, with optional field prefixes like name:,
    alias:, path:, url:, or workspace:. An entry whose 'if:' key does not match
    this machine is listed as skipped, with the reason.
    """,
    (
        (
            None,
            [
                "vcspull search django",
                "vcspull search name:django url:github",
                "vcspull search alias:libtmux-docs",
                "vcspull search --group web url:github",
                "vcspull search --fixed-strings 'git+https://github.com/org/repo.git'",
                "vcspull search --ignore-case --any django flask",
            ],
        ),
    ),
)

STATUS_DESCRIPTION = build_description(
    """
    Check status of repositories.

    A term matches an entry's name or its alias. An entry whose 'if:' key does
    not match this machine is listed as skipped, with the reason.
    """,
    (
        (
            None,
            [
                "vcspull status",
                'vcspull status "django-*"',
                "vcspull status libtmux-docs",
                "vcspull status --group web",
                "vcspull status --detailed",
                "vcspull status --json",
            ],
        ),
    ),
)

ADD_DESCRIPTION = build_description(
    """
    Add a single repository to the configuration.

    --alias records an extra handle; on a checkout that is already
    configured it attaches the alias to that entry and changes nothing else.
    """,
    (
        (
            None,
            [
                "vcspull add ~/code/mylib",
                "vcspull add https://github.com/example/mylib.git",
                "vcspull add ~/src/mylib --workspace ~/code",
                "vcspull add https://git.example.com/.git --name mylib",
                ("vcspull add ~/code/mylib --url https://github.com/example/mylib.git"),
            ],
        ),
        (
            "Aliases",
            [
                "vcspull add ~/code/mylib --alias mylib-core",
                "vcspull add ~/code/mylib --alias mylib-core --dry-run",
            ],
        ),
        (
            "Pinning",
            [
                "vcspull add ~/code/mylib --pin v1.0",
                "vcspull add git+https://github.com/example/mylib.git@v1.0",
                "vcspull add ~/code/mylib --shallow",
                "vcspull add ~/code/mylib --depth 50",
            ],
        ),
        (
            "Automation",
            [
                "vcspull add ~/code/mylib --dry-run",
                "vcspull add https://github.com/example/mylib.git --yes",
                "vcspull add ~/code/mylib --file ~/configs/python.yaml",
                "vcspull add ~/code/mylib --no-merge",
            ],
        ),
    ),
)

DISCOVER_DESCRIPTION = build_description(
    """
    Discover and add repositories from filesystem.

    Scans a directory for git repositories and adds them to the configuration.
    """,
    (
        (
            None,
            [
                "vcspull discover ~/code",
                "vcspull discover ~/code --recursive --yes",
                "vcspull discover ~/code -w ~/projects --dry-run",
            ],
        ),
    ),
)

FMT_DESCRIPTION = build_description(
    """
    Format vcspull configuration files for consistency.

    Normalizes repository entries, sorts sections, and can write changes
    back to disk or format all discovered configuration files.
    """,
    (
        (
            None,
            [
                "vcspull fmt",
                "vcspull fmt -f ./myrepos.yaml",
                "vcspull fmt --write",
                "vcspull fmt --all",
            ],
        ),
    ),
)

MIGRATE_DESCRIPTION = build_description(
    """
    Separate checkout targets, backend options, and entry policy.

    Moves legacy tuning into working_copy and git/hg/svn blocks, with pin
    policy at the entry level. Preview changes by default; --write saves them.
    """,
    (
        (
            None,
            [
                "vcspull migrate",
                "vcspull migrate -f ./myrepos.yaml",
                "vcspull migrate --write",
                "vcspull migrate --all --write",
            ],
        ),
    ),
)

IMPORT_DESCRIPTION = build_description(
    """
    Import repositories from remote services.

    Fetches repository lists from a remote hosting service and adds them to
    the vcspull configuration.  Choose a service subcommand for details:

      github (gh)       GitHub or GitHub Enterprise
      gitlab (gl)       GitLab (gitlab.com or self-hosted)
      codeberg (cb)     Codeberg
      gitea             Self-hosted Gitea instance
      forgejo           Self-hosted Forgejo instance
      codecommit (cc)   AWS CodeCommit
    """,
    (
        (
            None,
            [
                "vcspull import github torvalds -w ~/repos/linux",
                "vcspull import gh django -w ~/study/python --mode org",
                "vcspull import gitlab mygroup -w ~/work --mode org",
                "vcspull import codecommit -w ~/work/aws --region us-east-1",
            ],
        ),
    ),
)

CONFIG_DESCRIPTION = build_description(
    """
    Inspect the configuration scopes in effect.

    'vcspull config ls' prints every configuration file vcspull would load
    from the current directory, weakest first, with its scope, its repository
    count, and whether a nearer file overrode any of its entries. It then lists
    every definition whose 'if:' key does not match this machine, every shared,
    kept, ignored, lost, or dropped alias, and every entry that is not in a group
    because a nearer file states other groups for it.
    """,
    (
        (
            None,
            [
                "vcspull config ls",
                "vcspull --no-project config ls",
            ],
        ),
    ),
)

FACTS_DESCRIPTION = build_description(
    """
    Show what 'if:' conditions compare on this machine.

    The output is YAML that uses the keys of 'if:', so a line, or all of it, can
    be pasted under 'if:' and matches this machine. Of the environment, only
    the variables that a condition compares are named, each with whether it is
    set and never with its value.
    """,
    (
        (
            None,
            [
                "vcspull facts",
                "vcspull facts hostname",
                "vcspull facts unix_group",
                "vcspull facts --json",
                "vcspull facts -f ./myrepos.yaml",
            ],
        ),
    ),
)

WORKTREE_DESCRIPTION = build_description(
    """
    Manage git worktrees for repositories.

    Worktrees allow checking out multiple branches/tags/commits of a repository
    simultaneously in separate directories.
    """,
    (
        (
            None,
            [
                "vcspull worktree list",
                "vcspull worktree sync",
                "vcspull worktree sync --dry-run",
                "vcspull worktree sync --group web",
                "vcspull worktree prune",
            ],
        ),
    ),
)


def _scope_parser() -> argparse.ArgumentParser:
    """Return the shared parent parser for commands that resolve the stack."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(
        "--no-project",
        action="store_true",
        default=argparse.SUPPRESS,
        help="skip .vcspull.* files found above the working directory",
    )
    return parser


@t.overload
def create_parser(
    return_subparsers: t.Literal[True],
) -> tuple[argparse.ArgumentParser, SubparserTuple]: ...


@t.overload
def create_parser(
    return_subparsers: t.Literal[False] = False,
) -> argparse.ArgumentParser: ...


def create_parser(
    return_subparsers: bool = False,
) -> argparse.ArgumentParser | tuple[argparse.ArgumentParser, SubparserTuple]:
    """Create CLI argument parser for vcspull."""
    scope_parent = _scope_parser()

    parser = argparse.ArgumentParser(
        prog="vcspull",
        formatter_class=VcspullHelpFormatter,
        description=CLI_DESCRIPTION,
        parents=[scope_parent],
    )
    parser.add_argument(
        "--version",
        "-V",
        action="version",
        version=f"%(prog)s {__version__}, libvcs {libvcs_version}",
    )
    parser.add_argument(
        "--log-level",
        metavar="level",
        action="store",
        type=str.lower,
        choices=("debug", "info", "warning", "error", "critical"),
        default="info",
        help="log level (debug, info, warning, error, critical)",
    )
    subparsers = parser.add_subparsers(dest="subparser_name")

    # Sync command
    sync_parser = subparsers.add_parser(
        "sync",
        help="synchronize repositories",
        formatter_class=VcspullHelpFormatter,
        description=SYNC_DESCRIPTION,
        parents=[scope_parent],
    )
    create_sync_subparser(sync_parser)

    # List command
    list_parser = subparsers.add_parser(
        "list",
        help="list configured repositories",
        formatter_class=VcspullHelpFormatter,
        description=LIST_DESCRIPTION,
        parents=[scope_parent],
    )
    create_list_subparser(list_parser)

    # Status command
    status_parser = subparsers.add_parser(
        "status",
        help="check repository status",
        formatter_class=VcspullHelpFormatter,
        description=STATUS_DESCRIPTION,
        parents=[scope_parent],
    )
    create_status_subparser(status_parser)

    # Search command
    search_parser = subparsers.add_parser(
        "search",
        help="search configured repositories",
        formatter_class=VcspullHelpFormatter,
        description=SEARCH_DESCRIPTION,
        parents=[scope_parent],
    )
    create_search_subparser(search_parser)

    # Add command
    add_parser = subparsers.add_parser(
        "add",
        help="add a single repository",
        formatter_class=VcspullHelpFormatter,
        description=ADD_DESCRIPTION,
        parents=[scope_parent],
    )
    create_add_subparser(add_parser)

    # Discover command
    discover_parser = subparsers.add_parser(
        "discover",
        help="discover repositories from filesystem",
        formatter_class=VcspullHelpFormatter,
        description=DISCOVER_DESCRIPTION,
        parents=[scope_parent],
    )
    create_discover_subparser(discover_parser)

    # Fmt command
    fmt_parser = subparsers.add_parser(
        "fmt",
        help="format configuration files",
        formatter_class=VcspullHelpFormatter,
        description=FMT_DESCRIPTION,
        parents=[scope_parent],
    )
    create_fmt_subparser(fmt_parser)

    # Migrate command
    migrate_parser = subparsers.add_parser(
        "migrate",
        help="migrate checkout targets, backend options, and entry policy",
        formatter_class=VcspullHelpFormatter,
        description=MIGRATE_DESCRIPTION,
        parents=[scope_parent],
    )
    create_migrate_subparser(migrate_parser)

    # Import command
    import_parser = subparsers.add_parser(
        "import",
        help="import repositories from remote services",
        formatter_class=VcspullHelpFormatter,
        description=IMPORT_DESCRIPTION,
        parents=[scope_parent],
    )
    create_import_subparser(import_parser)

    # Config command
    config_parser = subparsers.add_parser(
        "config",
        help="inspect the configuration scopes in effect",
        formatter_class=VcspullHelpFormatter,
        description=CONFIG_DESCRIPTION,
        parents=[scope_parent],
    )
    create_config_subparser(config_parser, scope_parent)

    # Facts command
    facts_parser = subparsers.add_parser(
        "facts",
        help="show what if: compares on this machine",
        formatter_class=VcspullHelpFormatter,
        description=FACTS_DESCRIPTION,
        parents=[scope_parent],
    )
    create_facts_subparser(facts_parser)

    # Worktree command
    worktree_parser = subparsers.add_parser(
        "worktree",
        help="manage git worktrees",
        formatter_class=VcspullHelpFormatter,
        description=WORKTREE_DESCRIPTION,
        parents=[scope_parent],
    )
    create_worktree_subparser(worktree_parser, scope_parent)

    if return_subparsers:
        # Return all parsers needed by cli() function
        return parser, (
            sync_parser,
            list_parser,
            status_parser,
            search_parser,
            add_parser,
            discover_parser,
            fmt_parser,
            migrate_parser,
            import_parser,
            worktree_parser,
            config_parser,
        )
    return parser


def cli(_args: builtins.list[str] | None = None) -> None:
    """CLI entry point for vcspull.

    A :exc:`vcspull.exc.VCSPullError` is the tool telling you something
    actionable — an invalid configuration, an unreadable file — so it is
    reported as one line rather than a traceback. Run with
    ``--log-level debug`` to see the stack. Ctrl-C ends any command the same way,
    and so do SIGTERM, SIGHUP, and SIGQUIT.
    """
    for stream in (sys.stdout, sys.stderr):
        # An encoding without "✓" or "→" must not end a command halfway.
        if isinstance(stream, io.TextIOWrapper) and stream.errors == "strict":
            stream.reconfigure(errors="replace")
    # Without this, git status locks a checkout to refresh its index, and the user's
    # own Git command, or another vcspull, finds it in use.
    os.environ.setdefault("GIT_OPTIONAL_LOCKS", "0")
    try:
        with stop_on_termination():
            _run(_args)
    except KeyboardInterrupt:
        log.debug("vcspull interrupted", exc_info=True)
        write_stdout("")
        write_stderr("\nInterrupted by user.\n")
        _exit_on_sigint()
    except exc.VCSPullError as error:
        log.debug("vcspull command failed", exc_info=True)
        write_stderr(f"vcspull: {error}\n")
        raise SystemExit(1) from error
    except SystemExit as error:
        if not isinstance(error.code, str):
            raise
        # Python would print the message after this returns, too late to
        # handle a closed pipe.
        write_stderr(f"{error.code}\n")
        raise SystemExit(1) from error
    finally:
        # The same goes for help text and usage errors that are still buffered.
        write_stdout("")
        write_stderr("")


def _run(_args: builtins.list[str] | None) -> None:
    """Parse arguments and dispatch to the selected subcommand."""
    parser, subparsers = create_parser(return_subparsers=True)
    (
        sync_parser,
        _list_parser,
        _status_parser,
        search_parser,
        add_parser,
        discover_parser,
        _fmt_parser,
        _migrate_parser,
        _import_parser,
        _worktree_parser,
        config_parser,
    ) = subparsers
    args, extra = parser.parse_known_args(_args)
    # argparse only takes the terms that come before the first option.
    terms = "query_terms" if hasattr(args, "query_terms") else "repo_patterns"
    if extra and hasattr(args, terms) and not any(arg[:1] == "-" for arg in extra):
        setattr(args, terms, [*getattr(args, terms), *extra])
    elif extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    if getattr(args, "workspace_root", None) == "":
        parser.error("argument --workspace: expected a directory, got an empty text")
    if args.subparser_name in {"fmt", "migrate"} and args.all and args.config:
        parser.error("argument --file: not allowed with argument --all")

    # ``args.verbosity`` is only set by the sync subcommand; default 0
    # everywhere else. The sync ``-v`` ladder (0 → libvcs WARNING; 1 → INFO;
    # 2+ → DEBUG) is documented in :func:`vcspull.log.setup_logger`.
    color_mode = get_color_mode(getattr(args, "color", None))
    setup_logger(
        log=log,
        level=args.log_level.upper(),
        verbosity=getattr(args, "verbosity", 0),
        color=Colors(color_mode).enabled,
        stderr_color=Colors(color_mode, sys.stderr).enabled,
        to_stderr=getattr(args, "output_json", False)
        or getattr(args, "output_ndjson", False),
    )

    if args.subparser_name is None:
        parser.print_help()
        return

    if args.subparser_name == "sync":
        sync(
            repo_patterns=args.repo_patterns,
            config=pathlib.Path(args.config) if args.config else None,
            workspace_root=getattr(args, "workspace_root", None),
            dry_run=getattr(args, "dry_run", False),
            output_json=getattr(args, "output_json", False),
            output_ndjson=getattr(args, "output_ndjson", False),
            color=getattr(args, "color", "auto"),
            exit_on_error=args.exit_on_error,
            show_unchanged=getattr(args, "show_unchanged", False),
            summary_only=getattr(args, "summary_only", False),
            long_view=getattr(args, "long_view", False),
            relative_paths=getattr(args, "relative_paths", False),
            fetch=getattr(args, "fetch", False),
            offline=getattr(args, "offline", False),
            verbosity=getattr(args, "verbosity", 0),
            sync_all=getattr(args, "sync_all", False),
            parser=sync_parser,
            include_worktrees=getattr(args, "include_worktrees", False),
            timeout=getattr(args, "timeout", None),
            log_file=getattr(args, "log_file", None),
            no_log_file=getattr(args, "no_log_file", False),
            panel_lines=getattr(args, "panel_lines", None),
            jobs=getattr(args, "jobs", None),
            yes=getattr(args, "yes", False),
            include_project=not getattr(args, "no_project", False),
            groups=args.groups,
        )
    elif args.subparser_name == "list":
        list_repos(
            repo_patterns=args.repo_patterns,
            config_path=pathlib.Path(args.config) if args.config else None,
            workspace_root=getattr(args, "workspace_root", None),
            tree=args.tree,
            output_json=args.output_json,
            output_ndjson=args.output_ndjson,
            color=args.color,
            include_worktrees=getattr(args, "include_worktrees", False),
            include_project=not getattr(args, "no_project", False),
            groups=args.groups,
        )
    elif args.subparser_name == "status":
        status_repos(
            repo_patterns=args.repo_patterns,
            config_path=pathlib.Path(args.config) if args.config else None,
            workspace_root=getattr(args, "workspace_root", None),
            detailed=args.detailed,
            output_json=args.output_json,
            output_ndjson=args.output_ndjson,
            color=args.color,
            concurrent=not getattr(args, "no_concurrent", False),
            max_concurrent=getattr(args, "max_concurrent", None),
            include_project=not getattr(args, "no_project", False),
            groups=args.groups,
            timeout=args.timeout,
        )
    elif args.subparser_name == "search":
        if not args.query_terms:
            if getattr(args, "workspace_root", None):
                search_parser.error("--workspace needs a query to search for")
            if args.groups:
                search_parser.error("--group needs a query to search for")
            if args.output_json or args.output_ndjson:
                search_parser.error("--json and --ndjson need a query to search for")
            search_parser.print_help()
            return
        search_repos(
            query_terms=args.query_terms,
            config_path=pathlib.Path(args.config) if args.config else None,
            workspace_root=getattr(args, "workspace_root", None),
            output_json=args.output_json,
            output_ndjson=args.output_ndjson,
            color=args.color,
            fields=getattr(args, "fields", None),
            ignore_case=getattr(args, "ignore_case", False),
            smart_case=getattr(args, "smart_case", False),
            fixed_strings=getattr(args, "fixed_strings", False),
            word_regexp=getattr(args, "word_regexp", False),
            invert_match=getattr(args, "invert_match", False),
            match_any=getattr(args, "match_any", False),
            include_project=not getattr(args, "no_project", False),
            groups=args.groups,
        )
    elif args.subparser_name == "add":
        if not args.repo_path:
            add_parser.print_help()
            return
        result = handle_add_command(args)
        if result:
            raise SystemExit(result)
    elif args.subparser_name == "discover":
        if not args.scan_dir:
            discover_parser.print_help()
            return
        result = discover_repos(
            scan_dir_str=args.scan_dir,
            config_file_path_str=args.config,
            recursive=args.recursive,
            workspace_root_override=args.workspace_root_path,
            yes=args.yes,
            dry_run=args.dry_run,
            merge_duplicates=args.merge_duplicates,
            include_worktrees=getattr(args, "include_worktrees", False),
            rev=getattr(args, "pin", None),
            shallow=getattr(args, "shallow", False),
            depth=getattr(args, "depth", None),
            include_project=not getattr(args, "no_project", False),
            color=getattr(args, "color", "auto"),
        )
        if result:
            raise SystemExit(result)
    elif args.subparser_name == "fmt":
        result = format_config_file(
            args.config,
            args.write,
            args.all,
            merge_roots=args.merge_roots,
            style=ConfigStyle(args.style) if args.style else None,
            include_project=not getattr(args, "no_project", False),
        )
        if result:
            raise SystemExit(result)
    elif args.subparser_name == "migrate":
        result = migrate_config_file(
            args.config,
            args.write,
            args.all,
            include_project=not getattr(args, "no_project", False),
        )
        if result:
            raise SystemExit(result)
    elif args.subparser_name == "import":
        handler = getattr(args, "import_handler", None)
        if handler is None:
            _import_parser.print_help()
            return
        result = handler(args)
        if result:
            raise SystemExit(result)
    elif args.subparser_name == "config":
        if args.config_command != "ls":
            config_parser.print_help()
            return
        config_ls(
            include_project=not getattr(args, "no_project", False),
        )
    elif args.subparser_name == "facts":
        show_facts(
            fact=args.fact,
            config_path=pathlib.Path(args.config) if args.config else None,
            output_json=args.output_json,
            output_ndjson=args.output_ndjson,
            color=args.color,
            include_project=not getattr(args, "no_project", False),
        )
    elif args.subparser_name == "worktree":
        handle_worktree_command(args)
