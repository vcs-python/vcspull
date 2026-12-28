"""Validation of vcspull configuration file."""

from __future__ import annotations

import dataclasses
import difflib
import math
import pathlib
import re
import typing as t
from collections.abc import Iterable, Mapping

from libvcs import GitOptions, HgOptions, SvnOptions
from libvcs._internal.types import VCSLiteral
from libvcs.sync.git import GitRemote
from libvcs.url import registry as url_tools

from vcspull import exc
from vcspull.types import ConditionsDict

# workaround: vcspull-daemon-url-schemes
EXTRA_EXPLICIT_URL_PATTERNS: dict[VCSLiteral, tuple[str, ...]] = {
    "git": (
        r"^(?:git\+git|git)://(?:[^/:@\u0000\r\n]+@)?[^/:@\u0000\r\n]+(?::[0-9]{1,5})?",
    ),
    "svn": (r"^svn://(?:[^/:@\u0000\r\n]+@)?[^/:@\u0000\r\n]+(?::[0-9]{1,5})?",),
}

#: ``ssh://`` alone names no VCS, but the user or the ending of such a URL does.
SSH_URL_PATTERNS: dict[VCSLiteral, str] = {
    "git": r"^ssh://(?:git@|[^\s?#]+\.git/?$)",
    "hg": r"^ssh://hg@",
}


def match_vcs_url(url: str) -> tuple[VCSLiteral, ...]:
    """Match explicit backend rules using stable ASCII word/digit semantics.

    Unicode hostnames and paths remain supported. For an unprefixed SCP URL
    whose path starts with a non-ASCII character, declare the backend.

    >>> match_vcs_url("git@host:project")
    ('git',)
    >>> match_vcs_url("git://git.example.com/project.git")
    ('git',)
    >>> match_vcs_url("svn://svn.example.com/project/trunk")
    ('svn',)
    >>> match_vcs_url("host:éx")
    ()
    >>> match_vcs_url("git+ssh://host/éx")
    ('git',)
    >>> match_vcs_url("ssh://git@github.com/pallets/flask")
    ('git',)
    >>> match_vcs_url("ssh://me@host/flask.git")
    ('git',)
    >>> match_vcs_url("ssh://hg@host/project")
    ('hg',)
    >>> match_vcs_url("ssh://me@host/project")
    ()
    """
    matches: list[VCSLiteral] = []
    for backend, parser in url_tools.registry.parser_map.items():
        backend_lit = t.cast("VCSLiteral", backend)
        rules = t.cast("t.Any", parser).rule_map
        matched_registry = any(
            rule.is_explicit
            and re.search(
                rule.pattern.pattern,
                url,
                (rule.pattern.flags & ~re.UNICODE) | re.ASCII,
            )
            for rule in rules.values()
        )
        matched_extra = any(
            re.search(pattern, url, re.ASCII)
            for pattern in EXTRA_EXPLICIT_URL_PATTERNS.get(backend_lit, ())
        )
        ssh_pattern = SSH_URL_PATTERNS.get(backend_lit)
        matched_ssh = ssh_pattern is not None and re.search(ssh_pattern, url, re.ASCII)
        if matched_registry or matched_extra or matched_ssh:
            matches.append(backend_lit)
    return tuple(matches)


def _config_integer(value: t.Any, *, location: str = "value") -> t.Any:
    """Normalize mathematical integers from JSON or YAML numeric values.

    >>> _config_integer(2.0)
    2
    >>> _config_integer(2.5)
    2.5
    """
    normalized = (
        int(value) if isinstance(value, float) and value.is_integer() else value
    )
    if type(normalized) is int and abs(normalized) > 2**53 - 1:
        msg = f"{location}: integer exceeds the exact JSON number range"
        raise exc.VCSPullError(msg)
    return normalized


def _is_json_value(value: t.Any, ancestors: frozenset[int] = frozenset()) -> bool:
    """Reject non-JSON YAML values and recursive aliases in metadata.

    >>> _is_json_value({"labels": ["python", None, True]})
    True
    >>> _is_json_value({1: "invalid key"})
    False
    """
    if value is None or isinstance(value, (str, bool, int)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if id(value) in ancestors:
        return False
    parents = ancestors | {id(value)}
    if isinstance(value, list):
        return all(_is_json_value(item, parents) for item in value)
    if isinstance(value, dict):
        return all(
            isinstance(key, str) and _is_json_value(item, parents)
            for key, item in value.items()
        )
    return False


def validate_metadata(value: t.Any, *, location: str = "metadata") -> None:
    """Require a finite JSON mapping before copying or comparing entries.

    >>> validate_metadata({"imported_from": "github:example"})
    """
    if not isinstance(value, dict) or not _is_json_value(value):
        msg = f"{location}: expected a JSON-compatible mapping"
        raise exc.VCSPullError(msg)


def _normalize_filter(
    value: t.Any, *, location: str, depth: int = 0, outer: bool = True
) -> t.Any:
    """Normalize numeric filter fields and require structured combinations.

    >>> _normalize_filter({"kind": "tree", "depth": 2.0}, location="filter")
    {'kind': 'tree', 'depth': 2}
    """
    if depth > 32:
        msg = f"{location}: filter nesting exceeds 32 levels"
        raise exc.VCSPullError(msg)
    if isinstance(value, str) and value.startswith("combine:"):
        msg = f"{location}: use a kind: combine mapping with filters, or a list"
        raise exc.VCSPullError(msg)
    if isinstance(value, list):
        return [
            _normalize_filter(
                item,
                location=f"{location}[{idx}]",
                depth=depth if outer else depth + 1,
                outer=False,
            )
            for idx, item in enumerate(value)
        ]
    if isinstance(value, dict):
        result = value.copy()
        for key in ("limit", "depth"):
            if key in result:
                result[key] = _config_integer(result[key], location=f"{location}.{key}")
        children = result.get("filters")
        if result.get("kind") == "combine" and isinstance(children, list):
            result["filters"] = [
                _normalize_filter(
                    item,
                    location=f"{location}.filters[{idx}]",
                    depth=depth + 1,
                    outer=False,
                )
                for idx, item in enumerate(children)
            ]
        return result
    return value


def _validate_backend_options(
    value: t.Any,
    options_type: type[GitOptions | HgOptions | SvnOptions],
    *,
    location: str,
) -> dict[str, t.Any]:
    """Validate backend fields at their original configuration location.

    >>> _validate_backend_options({"depth": 2.0}, GitOptions, location="git")
    {'depth': 2}
    """
    if not isinstance(value, dict):
        msg = f"{location}: expected a mapping"
        raise exc.VCSPullError(msg)
    options = value.copy()
    fields = {field.name for field in dataclasses.fields(options_type)}
    unknown = options.keys() - fields
    if unknown:
        msg = f"{location}.{min(map(str, unknown))}: unknown option"
        raise exc.VCSPullError(msg)
    if options_type is GitOptions:
        if "depth" in options:
            options["depth"] = _config_integer(
                options["depth"], location=f"{location}.depth"
            )
        if "filter" in options:
            options["filter"] = _normalize_filter(
                options["filter"], location=f"{location}.filter"
            )
    try:
        options_type(**options)
    except (TypeError, ValueError) as error:
        detail = str(error)
        key = next((key for key in options if detail.startswith(key)), "filter")
        if key == "filter" and detail.startswith("filter["):
            key = detail.split(":", 1)[0]
        msg = f"{location}.{key}: {detail}"
        raise exc.VCSPullError(msg) from error
    return options


def validate_legacy_options(value: dict[str, t.Any]) -> None:
    """Validate supplied legacy settings before precedence can hide errors.

    >>> validate_legacy_options({"repo": "git+https://example.com/r.git", "depth": 2})
    """
    options = value.get("options", {})
    if not isinstance(options, dict):
        msg = "options: expected a mapping"
        raise exc.VCSPullError(msg)
    allowed = {"rev", "shallow", "depth", "pin", "pin_reason", "allow_overwrite"}
    unknown = options.keys() - allowed
    if unknown:
        msg = f"options.{min(map(str, unknown))}: unknown legacy option"
        raise exc.VCSPullError(msg)
    context: dict[str, t.Any] = {
        key: value[key] for key in ("repo", "url", "vcs") if key in value
    }
    for prefix, fields in (("", value), ("options.", options)):
        if fields.get("rev") is not None:
            validate_working_copy(
                {"rev": fields["rev"]}, location=prefix.rstrip(".") or "repository"
            )
        if fields.get("shallow") is not None and not isinstance(
            fields["shallow"], bool
        ):
            msg = f"{prefix}shallow: expected a boolean"
            raise exc.VCSPullError(msg)
        if fields.get("depth") is not None:
            _validate_backend_options(
                {"depth": fields["depth"]},
                GitOptions,
                location=prefix.rstrip(".") or "repository",
            )
        if fields.get("depth") is not None or fields.get("shallow") is True:
            validate_repo_entry(
                dict(context), location=prefix.rstrip(".") or "repository"
            )
            raw_url = context.get("url", context.get("repo"))
            matches = match_vcs_url(raw_url) if isinstance(raw_url, str) else ()
            inferred = matches[0] if len(matches) == 1 else None
            backend = context.get("vcs") or inferred
            if fields.get("depth") is not None and backend != "git":
                msg = (
                    f"{prefix}depth: options do not match the repository VCS "
                    f"({backend or 'unknown'})"
                )
                raise exc.VCSPullError(msg)
            if fields.get("shallow") is True and backend not in ("git", "hg", "svn"):
                msg = (
                    f"{prefix}shallow: options do not match the repository VCS "
                    f"({backend or 'unknown'})"
                )
                raise exc.VCSPullError(msg)
        if prefix:
            for key in ("pin", "pin_reason", "allow_overwrite"):
                if key in fields:
                    validate_repo_entry(
                        {**context, key: fields[key]}, location="options"
                    )
    for name, options_type in (
        ("git", GitOptions),
        ("hg", HgOptions),
        ("svn", SvnOptions),
    ):
        alias = f"{name}_options"
        if alias in value:
            _validate_backend_options(value[alias], options_type, location=alias)
            validate_repo_entry({**context, name: {}}, location=alias)


def validate_working_copy(
    value: object,
    *,
    location: str = "working_copy",
    worktree: bool = False,
) -> None:
    """Require one target and validate its drift/dirty policy without VCS I/O.

    Raises
    ------
    vcspull.exc.VCSPullError
        If ``value`` is not a mapping, omits or duplicates target selectors,
        uses option-like refs or remotes, or sets an unsupported policy.

    Examples
    --------
    >>> validate_working_copy({"branch": "main", "sync": {"dirty": "preserve"}})
    >>> validate_working_copy({"dir": "../wt", "tag": "v1.0"}, worktree=True)
    """

    def fail(key: str, message: str) -> t.NoReturn:
        prefix = f"{location}.{key}" if key else location
        msg = f"{prefix}: {message}"
        raise exc.VCSPullError(msg)

    if not isinstance(value, dict):
        fail("", "expected a mapping")
    ref_keys = ("branch", "tag", "commit", "rev")
    allowed = {*ref_keys, "remote", "sync"}
    if worktree:
        allowed.update(("dir", "detach", "lock", "lock_reason"))
        if not value.get("dir"):
            fail("", "missing required 'dir' field")
        if not isinstance(value["dir"], str):
            fail("dir", "'dir' must be a string")
    unknown = value.keys() - allowed
    if unknown:
        fail(min(map(str, unknown)), "unknown key")

    refs = [key for key in ref_keys if key in value]
    if not refs:
        fail("", "must specify one of: branch, tag, commit, or rev")
    if len(refs) > 1:
        fail("", "cannot specify multiple refs (branch, tag, commit, rev)")
    ref = refs[0]
    selected = value[ref]
    if ref == "rev" and type(selected) is int:
        _config_integer(selected, location=f"{location}.{ref}")
        if selected < 0:
            fail(ref, "revision must be nonnegative")
    else:
        if not isinstance(selected, str):
            # YAML reads 1.0 and 1.10 as the numbers 1 and 1.1.
            advice = "" if isinstance(selected, (dict, list)) else ": put it in quotes"
            fail(ref, f"'{ref}' must be a string{advice}")
        if not selected:
            fail(ref, "empty ref value")
        if selected.startswith("-") or "\0" in selected:
            fail(ref, "ref must not begin with '-' or contain NUL")

    if "remote" in value and (
        not isinstance(value["remote"], str) or not value["remote"]
    ):
        fail("remote", "expected a nonempty remote name")
    if "remote" in value and (
        value["remote"].startswith("-") or "\0" in value["remote"]
    ):
        fail("remote", "remote must not begin with '-' or contain NUL")
    if "sync" in value:
        policy = value["sync"]
        if not isinstance(policy, dict):
            fail("sync", "expected a mapping")
        unknown_policy = policy.keys() - {"drift", "dirty"}
        if unknown_policy:
            fail(f"sync.{min(map(str, unknown_policy))}", "unknown key")
        for key, choices in (
            ("drift", ("keep", "follow", "warn")),
            ("dirty", ("abort", "preserve", "discard")),
        ):
            if key in policy and policy[key] not in choices:
                fail(f"sync.{key}", f"expected one of {', '.join(choices)}")
    if worktree:
        for key in ("detach", "lock"):
            if key in value and not isinstance(value[key], bool):
                fail(key, "expected a boolean")
        if "lock_reason" in value and not isinstance(value["lock_reason"], str):
            fail("lock_reason", "expected a string")


#: Maximum character length of a repository ``alias``.
ALIAS_MAX_LENGTH = 255
#: Shared between the loader and the published JSON Schema; valid in Python ``re``
#: and ECMAScript, with ``(?![\s\S])`` so a trailing newline never matches.
ALIAS_PATTERN = rf"^[A-Za-z0-9_][A-Za-z0-9_.\-]{{0,{ALIAS_MAX_LENGTH - 1}}}(?![\s\S])"
_ALIAS_RE = re.compile(ALIAS_PATTERN)
#: Human-readable syntax and length rule included in ``alias`` validation errors.
ALIAS_RULE = (
    "must start with a letter, digit, or underscore, contain only letters, "
    f"digits, _, ., and -, and be at most {ALIAS_MAX_LENGTH} characters"
)


def alias_problem(value: object) -> str | None:
    """Return why ``value`` cannot be an ``alias``, or ``None`` when valid.

    Parameters
    ----------
    value : object
        Candidate ``alias`` value from a configuration file or CLI flag.

    Returns
    -------
    str | None
        Human-readable validation failure stating :data:`ALIAS_RULE`, or
        ``None`` when ``value`` is a valid alias.

    Examples
    --------
    >>> alias_problem("libtmux-docs")
    >>> alias_problem("_x.y-z")
    >>> alias_problem("git+x") == ALIAS_RULE
    True
    >>> alias_problem("a/b") is not None
    True
    >>> alias_problem("a" * 256) is not None
    True
    >>> alias_problem("")
    'expected a nonempty string; an alias must start with ...'
    >>> print(alias_problem(123))
    expected a string; an alias must start with ... (got the number 123; quote it ...
    >>> print(alias_problem(True))
    expected a string; an alias ... (got the boolean true; YAML reads yes, no, ...
    >>> print(alias_problem(None))
    expected a string; an alias ... (got null, an empty value; give a string, ...
    >>> print(alias_problem(["a", "b"]))
    expected a string; an alias ... (got a list; an entry holds one alias)
    >>> print(alias_problem({"a": "b"}))
    expected a string; an alias ... (got a mapping; an entry holds one alias)
    """
    if isinstance(value, str):
        if not value:
            return f"expected a nonempty string; an alias {ALIAS_RULE}"
        return None if _ALIAS_RE.search(value) else ALIAS_RULE
    if isinstance(value, bool):
        got = (
            f"got the boolean {str(value).lower()}; YAML reads yes, no, on, off, "
            'true, and false as booleans, so quote the word, for example alias: "yes"'
        )
    elif isinstance(value, (int, float)):
        got = (
            f"got the number {value}; quote it so that it is read as a string, "
            f'for example alias: "{value}"'
        )
    elif value is None:
        got = "got null, an empty value; give a string, or remove the alias key"
    elif isinstance(value, (list, tuple)):
        got = "got a list; an entry holds one alias"
    elif isinstance(value, dict):
        got = "got a mapping; an entry holds one alias"
    else:
        got = f"got {type(value).__name__}; an entry holds one alias"
    return f"expected a string; an alias {ALIAS_RULE} ({got})"


def groups_problem(value: object) -> str | None:
    """Return why ``value`` cannot be ``groups``, or ``None`` when valid.

    Parameters
    ----------
    value : object
        Candidate ``groups`` value from a configuration file.

    Returns
    -------
    str | None
        Human-readable validation failure naming the fix, or ``None`` when
        ``value`` is a list of valid group names. An empty list is valid.

    Examples
    --------
    >>> groups_problem(["maintained", "web"])
    >>> groups_problem([])
    >>> groups_problem("maintained")
    'expected a list of group names, for example groups: [maintained]'
    >>> groups_problem([["web"]])
    'item 1 is not a name; expected a list of group names, for example groups: [web]'
    >>> groups_problem(["web", 2026])
    'item 2 was read as 2026, not as text; put the name in quotes'
    >>> groups_problem(["web apps"])
    "'web apps' is not a group name; a group must start with a letter, ..."
    """
    named = isinstance(value, str) and _ALIAS_RE.search(value)
    example = value if named else "web"
    expected = f"expected a list of group names, for example groups: [{example}]"
    if not isinstance(value, list):
        return expected
    for position, name in enumerate(value, start=1):
        if name is None or isinstance(name, (list, dict)):
            return f"item {position} is not a name; {expected}"
        if not isinstance(name, str):
            return (
                f"item {position} was read as {name}, not as text; "
                "put the name in quotes"
            )
        if not _ALIAS_RE.search(name):
            return f"{name!r} is not a group name; a group {ALIAS_RULE}"
    return None


CONDITIONS = tuple(ConditionsDict.__annotations__)
"""Names of the conditions an entry can carry."""

RESERVED_NAMES = ("if", *CONDITIONS)
"""Names that no repository or workspace root can have.

Only ``if`` has a meaning outside an entry, and only at the top of a file.
"""


def reserved_name_problem(name: str) -> str | None:
    """Return why no repository can be called *name*, or ``None`` if one can.

    Examples
    --------
    >>> reserved_name_problem("env")
    "'env' is the name of a condition"
    >>> reserved_name_problem("env-files")
    """
    return f"{name!r} is the name of a condition" if name in RESERVED_NAMES else None


def validate_conditions(value: object, *, location: str = "if") -> None:
    """Require at least one known condition, each with text patterns.

    Raises
    ------
    vcspull.exc.VCSPullError
        If ``value`` is not a mapping of known conditions to patterns.

    Examples
    --------
    >>> validate_conditions({"hostname": ["laptop", "desktop-*"], "env": {"CI": "*"}})
    >>> validate_conditions({"host": "laptop"})
    Traceback (most recent call last):
    ...
    vcspull.exc.VCSPullError: if.host: unknown condition; expected one of env, ...
    """
    names = ", ".join(CONDITIONS)
    if not isinstance(value, dict) or not value:
        msg = (
            f"{location}: expected a mapping such as {{hostname: laptop}}, not an "
            f"expression; it takes one or more of {names}"
        )
        raise exc.VCSPullError(msg)
    for key, wanted in value.items():
        if key not in CONDITIONS:
            msg = f"{location}.{key}: unknown condition; expected one of {names}"
            raise exc.VCSPullError(msg)
        if key != "env":
            _validate_patterns(wanted, location=f"{location}.{key}")
            continue
        if not isinstance(wanted, dict) or not wanted:
            msg = (
                f"{location}.env: expected variable names with their values, "
                "for example env: {VCSPULL_ROLE: web}"
            )
            raise exc.VCSPullError(msg)
        for name, patterns in wanted.items():
            if not isinstance(name, str) or not name or "=" in name:
                msg = (
                    f"{location}.env: {name!r} is not a variable name; "
                    "if YAML read it as another type, put it in quotes"
                )
                raise exc.VCSPullError(msg)
            _validate_patterns(patterns, location=f"{location}.env.{name}")


def misplaced_conditions(sections: Iterable[tuple[object, object]]) -> str | None:
    """Return what is wrong with conditions in the wrong place, or ``None``.

    Read as a workspace root or a repository, they would hold nothing back.
    Their values do not matter, because a variable can hold a URL too.
    *sections* are the workspace roots of a file, without the ``if:`` at its top
    and with any repeated root as often as the file has it.

    Examples
    --------
    >>> misplaced_conditions([("hostname", "laptop")])
    "'hostname': conditions go under 'if', on an entry or at the top of the file; ..."
    >>> url = "git+https://github.com/example/env.git"
    >>> misplaced_conditions([("~/code/", {"env": url})])
    "'~/code/' -> 'env': conditions go under 'if', on an entry or at the top ..."
    >>> misplaced_conditions([("~/code/", {"env-files": url}), ("./env/", {})])
    """
    advice = "conditions go under 'if', on an entry or at the top of the file"
    for root, entries in sections:
        if root in RESERVED_NAMES:
            return f"{root!r}: {advice}; write a folder of that name as './{root}/'"
        for name in RESERVED_NAMES:
            if isinstance(entries, dict) and name in entries:
                return (
                    f"{root!r} -> {name!r}: {advice}; a repository needs another "
                    "name, and 'path' if its folder keeps this one"
                )
    return None


def _validate_patterns(value: object, *, location: str) -> None:
    """Require a string or a nonempty list of strings.

    Examples
    --------
    >>> _validate_patterns("workstation-*", location="if.hostname")
    >>> _validate_patterns(True, location="if.env.CI")
    Traceback (most recent call last):
    ...
    vcspull.exc.VCSPullError: if.env.CI: read as True, not as text; put ...
    >>> _validate_patterns({"not": "laptop"}, location="if.hostname")
    Traceback (most recent call last):
    ...
    vcspull.exc.VCSPullError: if.hostname: expected a pattern or a list of patterns
    """
    patterns = value if isinstance(value, list) else [value]
    if not patterns or any(
        item is None or isinstance(item, (dict, list)) for item in patterns
    ):
        msg = f"{location}: expected a pattern or a list of patterns"
        raise exc.VCSPullError(msg)
    for pattern in patterns:
        if not isinstance(pattern, str):
            msg = (
                f"{location}: read as {pattern!r}, not as text; put the value in "
                "quotes, or use '*' to accept any value"
            )
            raise exc.VCSPullError(msg)


def validate_repo_entry(value: dict[str, t.Any], *, location: str) -> None:
    """Validate canonical repository fields before any checkout is constructed.

    Raises
    ------
    vcspull.exc.VCSPullError
        If ``value`` contains unknown keys, a missing or invalid URL, a backend
        mismatch, or malformed target, option, remote, pin, or metadata fields.

    Examples
    --------
    >>> validate_repo_entry(
    ...     {"repo": "git+https://example.com/r.git", "git": {"depth": 1}},
    ...     location="entry",
    ... )
    """

    def fail(key: str, message: str) -> t.NoReturn:
        msg = f"{location}.{key}: {message}"
        raise exc.VCSPullError(msg)

    allowed = {
        "repo",
        "url",
        "name",
        "alias",
        "groups",
        "if",
        "path",
        "workspace_root",
        "vcs",
        "metadata",
        "working_copy",
        "worktrees",
        "remotes",
        "shell_command_after",
        "git",
        "hg",
        "svn",
        "pin",
        "pin_reason",
        "allow_overwrite",
    }
    unknown = value.keys() - allowed
    if unknown:
        key = min(map(str, unknown))
        near = difflib.get_close_matches(key, allowed, n=1)
        hint = (
            "; conditions go under 'if'"
            if key in CONDITIONS
            else f"; did you mean {near[0]!r}?"
            if near
            else ""
        )
        fail(key, f"unknown key{hint}")
    for alias in ("repo", "url"):
        if alias in value and (
            not isinstance(value[alias], str)
            or not value[alias]
            or "\0" in value[alias]
        ):
            fail(alias, "expected a nonempty URL string without NUL")
    url = value.get("url", value.get("repo"))
    if not isinstance(url, str) or not url or "\0" in url:
        fail("repo", "expected a nonempty URL string without NUL")
    matches = match_vcs_url(url)
    inferred = matches[0] if len(matches) == 1 else None
    declared = value.get("vcs")
    if declared is not None and declared not in ("git", "hg", "svn"):
        fail("vcs", "expected git, hg, or svn")
    if declared is not None and inferred is not None and declared != inferred:
        fail("vcs", "does not match the repository URL")
    backend = declared or inferred
    for name, options_type in (
        ("git", GitOptions),
        ("hg", HgOptions),
        ("svn", SvnOptions),
    ):
        if name not in value:
            continue
        if name != backend:
            fail(
                name,
                f"options do not match the repository VCS ({backend or 'unknown'})",
            )
        value[name] = _validate_backend_options(
            value[name], options_type, location=f"{location}.{name}"
        )
    for key in ("name", "workspace_root"):
        if key in value and (not isinstance(value[key], str) or not value[key]):
            fail(key, "expected a nonempty string")
    if "alias" in value:
        problem = alias_problem(value["alias"])
        if problem is not None:
            fail("alias", problem)
    if "groups" in value:
        problem = groups_problem(value["groups"])
        if problem is not None:
            fail("groups", problem)
    if "if" in value:
        validate_conditions(value["if"], location=f"{location}.if")
    if "path" in value and not isinstance(value["path"], (str, pathlib.Path)):
        fail("path", "expected a path string")
    if "metadata" in value:
        validate_metadata(value["metadata"], location=f"{location}.metadata")
    if "shell_command_after" in value:
        commands = value["shell_command_after"]
        if (
            commands is not None
            and not isinstance(commands, str)
            and not (
                isinstance(commands, list)
                and all(isinstance(item, str) for item in commands)
            )
        ):
            fail("shell_command_after", "expected a string, list of strings, or null")
    if "pin" in value:
        pin = value["pin"]
        if isinstance(pin, dict):
            unknown_pin = pin.keys() - {"import", "add", "discover", "fmt", "merge"}
            if unknown_pin:
                fail(f"pin.{min(map(str, unknown_pin))}", "unknown operation")
            for key, enabled in pin.items():
                if not isinstance(enabled, bool):
                    fail(f"pin.{key}", "expected a boolean")
        elif not isinstance(pin, bool):
            fail("pin", "expected a boolean or operation mapping")
    if "allow_overwrite" in value and not isinstance(value["allow_overwrite"], bool):
        fail("allow_overwrite", "expected a boolean")
    if value.get("pin_reason") is not None and not isinstance(value["pin_reason"], str):
        fail("pin_reason", "expected a string or null")
    if "remotes" in value:
        remotes = value["remotes"]
        if not isinstance(remotes, dict):
            fail("remotes", "expected a mapping")
        for name, remote in remotes.items():
            if (
                not isinstance(name, str)
                or not name
                or any(c in name for c in "\r\n\0")
            ):
                fail(
                    "remotes",
                    "expected nonempty remote names without line breaks or NUL",
                )
            if isinstance(remote, GitRemote):
                continue
            if isinstance(remote, str):
                if not remote or any(c in remote for c in "\r\n\0"):
                    fail(
                        f"remotes.{name}",
                        "expected a nonempty URL without line breaks or NUL",
                    )
                continue
            if not isinstance(remote, dict):
                fail(
                    f"remotes.{name}",
                    "expected a URL string or fetch_url/push_url mapping",
                )
            for key in ("fetch_url", "push_url"):
                if (
                    key not in remote
                    or not isinstance(remote[key], str)
                    or not remote[key]
                ):
                    fail(f"remotes.{name}.{key}", "expected a nonempty URL")
                if any(c in remote[key] for c in "\r\n\0"):
                    fail(
                        f"remotes.{name}.{key}",
                        "URL must not contain line breaks or NUL",
                    )
            unknown_remote = remote.keys() - {"fetch_url", "push_url"}
            if unknown_remote:
                fail(f"remotes.{name}.{min(map(str, unknown_remote))}", "unknown key")


_InputKeyT = t.TypeVar("_InputKeyT")
_InputValueT = t.TypeVar("_InputValueT")


def is_valid_config(
    config: Mapping[_InputKeyT, _InputValueT],
) -> t.TypeGuard[Mapping[str | pathlib.Path, _InputValueT]]:
    """Recognize workspace mappings before validating individual entry fields.

    The guard preserves each workspace's value type and narrows its root key
    to a string or path. A workspace root may have nothing under it. A repository
    mapping must contain ``url`` or ``repo``.
    During extraction, :func:`validate_repo_entry` checks field values and
    reports their location.

    Examples
    --------
    >>> is_valid_config({"~/code/": {"flask": "git+https://example.com/flask.git"}})
    True
    >>> is_valid_config({"~/code/": {"flask": {}}})
    False
    >>> is_valid_config({pathlib.Path("work"): {"flask": {"url": None}}})
    True
    """
    if not isinstance(config, dict):
        return False

    for k, v in config.items():
        if not isinstance(k, str) and not isinstance(k, pathlib.Path):
            return False

        if v is None:
            continue

        if not isinstance(v, dict):
            return False

        for repo in v.values():
            if not isinstance(repo, (str, dict, pathlib.Path)):
                return False

            if isinstance(repo, dict) and "url" not in repo and "repo" not in repo:
                return False

    return True
