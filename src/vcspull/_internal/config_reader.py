from __future__ import annotations

import collections
import copy
import json
import os
import pathlib
import typing as t

import yaml

if t.TYPE_CHECKING:
    from collections.abc import Iterable

_KeyT = t.TypeVar("_KeyT")
_ValueT = t.TypeVar("_ValueT")

_TWO_CONDITIONS = "'if' is there twice at the top; put every condition under one"

FormatLiteral = t.Literal["json", "yaml"]
_SUPPORTED_CONFIG_SUFFIXES: dict[str, FormatLiteral] = {
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
}


def config_format_from_path(path: pathlib.Path) -> FormatLiteral | None:
    """Return config format inferred from a path or symlink target.

    The visible path remains the config identity, but symlinks may point
    at a differently named target. When the target advertises a supported
    config suffix, prefer that format; otherwise fall back to the visible
    path suffix.

    Parameters
    ----------
    path : pathlib.Path
        Path to inspect.

    Returns
    -------
    FormatLiteral | None
        ``"json"`` or ``"yaml"`` when a supported suffix is found,
        otherwise ``None``.

    Examples
    --------
    >>> config_format_from_path(pathlib.Path("config.yaml"))
    'yaml'
    >>> import tempfile
    >>> with tempfile.TemporaryDirectory() as tmp:
    ...     root = pathlib.Path(tmp)
    ...     target = root / "config.json"
    ...     _ = target.write_text("{}", encoding="utf-8")
    ...     link = root / ".vcspull.yaml"
    ...     link.symlink_to(target)
    ...     config_format_from_path(link)
    'json'
    """
    path_format = _SUPPORTED_CONFIG_SUFFIXES.get(path.suffix.lower())

    target_format: FormatLiteral | None = None
    # Unlike their pathlib counterparts before Python 3.14, these never raise.
    if os.path.islink(path):  # noqa: PTH114
        resolved = pathlib.Path(os.path.realpath(path))
        target_format = _SUPPORTED_CONFIG_SUFFIXES.get(resolved.suffix.lower())

    return target_format or path_format


RawConfigData: t.TypeAlias = dict[t.Any, t.Any]


class ConfigReader:
    r"""Parse string data (YAML and JSON) into a dictionary.

    >>> cfg = ConfigReader({ "session_name": "my session" })
    >>> cfg.dump("yaml")
    'session_name: my session\n'
    >>> cfg.dump("json")
    '{\n  "session_name": "my session"\n}'
    """

    def __init__(self, content: RawConfigData) -> None:
        self.content = content

    @staticmethod
    def _load(fmt: FormatLiteral, content: str) -> dict[str, t.Any]:
        """Load raw config data and directly return it.

        >>> ConfigReader._load("json", '{ "session_name": "my session" }')
        {'session_name': 'my session'}

        >>> ConfigReader._load("yaml", 'session_name: my session')
        {'session_name': 'my session'}
        """
        if fmt == "yaml":
            return t.cast(
                "dict[str, t.Any]",
                yaml.load(
                    content,
                    Loader=yaml.SafeLoader,
                ),
            )
        if fmt == "json":
            return t.cast("dict[str, t.Any]", json.loads(content))
        msg = f"{fmt} not supported in configuration"
        raise NotImplementedError(msg)

    @classmethod
    def load(cls, fmt: FormatLiteral, content: str) -> ConfigReader:
        """Load raw config data into a ConfigReader instance (to dump later).

        >>> cfg = ConfigReader.load("json", '{ "session_name": "my session" }')
        >>> cfg
        <vcspull._internal.config_reader.ConfigReader object at ...>
        >>> cfg.content
        {'session_name': 'my session'}

        >>> cfg = ConfigReader.load("yaml", 'session_name: my session')
        >>> cfg
        <vcspull._internal.config_reader.ConfigReader object at ...>
        >>> cfg.content
        {'session_name': 'my session'}
        """
        return cls(
            content=cls._load(
                fmt=fmt,
                content=content,
            ),
        )

    @classmethod
    def _from_file(cls, path: pathlib.Path) -> dict[str, t.Any]:
        r"""Load data from file path directly to dictionary.

        **YAML file**

        *For demonstration only,* create a YAML file:

        >>> yaml_file = tmp_path / 'my_config.yaml'
        >>> yaml_file.write_text('session_name: my session', encoding='utf-8')
        24

        *Read YAML file*:

        >>> ConfigReader._from_file(yaml_file)
        {'session_name': 'my session'}

        **JSON file**

        *For demonstration only,* create a JSON file:

        >>> json_file = tmp_path / 'my_config.json'
        >>> json_file.write_text('{"session_name": "my session"}', encoding='utf-8')
        30

        *Read JSON file*:

        >>> ConfigReader._from_file(json_file)
        {'session_name': 'my session'}
        """
        assert isinstance(path, pathlib.Path)
        content = path.read_text(encoding="utf-8")

        # TODO(#?): Align this loader with the duplicate-aware YAML handling that
        # ``vcspull fmt`` introduced in November 2025. The formatter now uses a
        # custom SafeLoader subclass to retain and merge duplicate workspace root
        # sections so repos are never overwritten. ConfigReader currently drops
        # later duplicates because PyYAML keeps only the last key. Options:
        # 1) Extract the formatter's loader/merge helpers into a shared utility
        #    that ConfigReader can reuse here;
        # 2) Replace ConfigReader entirely when reading vcspull configs and call
        #    the formatter helpers directly;
        # 3) Keep this basic loader but add an opt-in path for duplicate-aware
        #    parsing so commands like ``vcspull add`` can avoid data loss.
        # ``vcspull add`` now uses ``DuplicateAwareConfigReader`` for reading
        # (see ``cli/add.py``). This basic loader remains for simpler read
        # contexts. Option 1 (shared utility) is the cleanest long-term path.

        fmt = config_format_from_path(path)
        if fmt is None:
            msg = f"{path.suffix} not supported in {path}"
            raise NotImplementedError(msg)

        return cls._load(
            fmt=fmt,
            content=content,
        )

    @classmethod
    def from_file(cls, path: pathlib.Path) -> ConfigReader:
        r"""Load data from file path.

        **YAML file**

        *For demonstration only,* create a YAML file:

        >>> yaml_file = tmp_path / 'my_config.yaml'
        >>> yaml_file.write_text('session_name: my session', encoding='utf-8')
        24

        *Read YAML file*:

        >>> cfg = ConfigReader.from_file(yaml_file)
        >>> cfg
        <vcspull._internal.config_reader.ConfigReader object at ...>

        >>> cfg.content
        {'session_name': 'my session'}

        **JSON file**

        *For demonstration only,* create a JSON file:

        >>> json_file = tmp_path / 'my_config.json'
        >>> json_file.write_text('{"session_name": "my session"}', encoding='utf-8')
        30

        *Read JSON file*:

        >>> cfg = ConfigReader.from_file(json_file)
        >>> cfg
        <vcspull._internal.config_reader.ConfigReader object at ...>

        >>> cfg.content
        {'session_name': 'my session'}
        """
        return cls(content=cls._from_file(path=path))

    @staticmethod
    def _dump(
        fmt: FormatLiteral,
        content: RawConfigData,
        indent: int = 2,
        sort_keys: bool = True,
        anchors: bool = True,
        **kwargs: t.Any,
    ) -> str:
        r"""Dump directly.

        YAML sorts mapping keys unless ``sort_keys=False``; JSON never does.
        ``anchors=False`` writes a value that YAML would share out in full each
        time, for text that is joined with other text.

        >>> ConfigReader._dump("yaml", { "session_name": "my session" })
        'session_name: my session\n'

        >>> ConfigReader._dump("yaml", {"b": 1, "a": 2}, sort_keys=False)
        'b: 1\na: 2\n'

        >>> ConfigReader._dump("yaml", {"~/código/": 1})
        '~/código/: 1\n'

        >>> worktrees = [{"dir": "../tmux-3.6", "tag": "3.6"}]
        >>> tmux = {"tmux": worktrees, "tmux-docs": worktrees}
        >>> "&id001" in ConfigReader._dump("yaml", tmux)
        True
        >>> "&id001" in ConfigReader._dump("yaml", tmux, anchors=False)
        False

        >>> ConfigReader._dump("json", { "session_name": "my session" })
        '{\n  "session_name": "my session"\n}'
        """
        if fmt == "yaml":
            return yaml.dump(
                content,
                indent=2,
                default_flow_style=False,
                sort_keys=sort_keys,
                allow_unicode=True,
                Dumper=yaml.SafeDumper if anchors else _NoAnchorDumper,
            )
        if fmt == "json":
            return json.dumps(
                content,
                indent=2,
                ensure_ascii=False,
            )
        msg = f"{fmt} not supported in config"
        raise NotImplementedError(msg)

    def dump(self, fmt: FormatLiteral, indent: int = 2, **kwargs: t.Any) -> str:
        r"""Dump via ConfigReader instance.

        >>> cfg = ConfigReader({ "session_name": "my session" })
        >>> cfg.dump("yaml")
        'session_name: my session\n'
        >>> cfg.dump("json")
        '{\n  "session_name": "my session"\n}'
        """
        return self._dump(
            fmt=fmt,
            content=self.content,
            indent=indent,
            **kwargs,
        )


def kind_of(value: object) -> str:
    """Return what a YAML or JSON *value* is called in an error message.

    Examples
    --------
    >>> [kind_of(value) for value in ([], {}, "flask", 5)]
    ['a list', 'a mapping', 'a single value', 'a single value']
    """
    if isinstance(value, list):
        return "a list"
    return "a mapping" if isinstance(value, dict) else "a single value"


def split_condition(
    items: Iterable[tuple[_KeyT, _ValueT]],
) -> tuple[dict[str, _ValueT], list[tuple[_KeyT, _ValueT]]]:
    """Separate the ``if:`` at the top of a file from its workspace roots.

    The condition comes back as the section it is, ready to be written again, and
    is empty if the file has none. The last of several counts.

    Examples
    --------
    >>> split_condition([("if", {"hostname": "laptop"}), ("~/code/", {})])
    ({'if': {'hostname': 'laptop'}}, [('~/code/', {})])
    >>> split_condition([("~/code/", {})])
    ({}, [('~/code/', {})])
    """
    condition: dict[str, _ValueT] = {}
    roots: list[tuple[_KeyT, _ValueT]] = []
    for key, value in items:
        if key == "if":
            condition = {"if": value}
        else:
            roots.append((key, value))
    return condition, roots


def _roots(data: object) -> dict[str, t.Any]:
    """Return what a configuration file holds as its workspace roots.

    Examples
    --------
    >>> _roots(None)
    {}
    >>> _roots(["~/code/"])
    Traceback (most recent call last):
    ...
    TypeError: expected workspace roots such as '~/code/' at the top, not a list
    """
    if data is None:
        return {}
    if not isinstance(data, dict):
        msg = (
            "expected workspace roots such as '~/code/' at the top, not "
            f"{kind_of(data)}"
        )
        raise TypeError(msg)
    return data


class _NoAnchorDumper(yaml.SafeDumper):
    """SafeDumper that never writes anchors or aliases."""

    def ignore_aliases(self, data: object) -> bool:
        """Treat every value as if it appeared once."""
        return True


class MisreadLabel(t.NamedTuple):
    """A workspace root or repository name that YAML does not read as text."""

    kind: str
    line: int
    text: str


def _root_key(loader: yaml.SafeLoader, node: yaml.nodes.Node) -> object:
    """Return the top-level key that *node* stands for.

    YAML reads a bare ``~`` as null. At the top of a configuration file it is the
    home directory.

    Examples
    --------
    >>> [_root_key(yaml.SafeLoader(""), yaml.compose(key)) for key in ("~", "null")]
    ['~', None]
    """
    key: object = loader.construct_object(node)
    return "~" if key is None and node.value == "~" else key


class _LocatingSafeLoader(yaml.SafeLoader):
    """SafeLoader that says where a value is that does not fit its type.

    PyYAML reads ``2024-13-01`` as a date and lets the error of the date escape.

    Examples
    --------
    >>> yaml.load("rev: 2024-13-01", Loader=_LocatingSafeLoader)
    Traceback (most recent call last):
    ...
    yaml.constructor.ConstructorError: not a valid timestamp; quote it to keep it as
    text
      in "<unicode string>", line 1, column 6:
        rev: 2024-13-01
             ^
    """

    def construct_object(self, node: yaml.nodes.Node, deep: bool = False) -> object:
        """Build the value of *node*."""
        if node in self.recursive_objects:
            raise yaml.constructor.ConstructorError(
                None, None, "a value cannot contain itself", node.start_mark
            )
        try:
            value: object = super().construct_object(node, deep)
        except (AttributeError, LookupError, ValueError) as error:
            kind = node.tag.rpartition(":")[2]
            raise yaml.constructor.ConstructorError(
                None,
                None,
                f"not a valid {kind}; quote it to keep it as text",
                node.start_mark,
            ) from error
        return value


def _construct_list(
    loader: _LocatingSafeLoader, node: yaml.nodes.SequenceNode
) -> list[t.Any]:
    """Build the list of *node* at once, so that it cannot contain itself.

    Examples
    --------
    >>> yaml.load("x: &a [*a]", Loader=_LocatingSafeLoader)
    Traceback (most recent call last):
    ...
    yaml.constructor.ConstructorError: a value cannot contain itself
      in "<unicode string>", line 1, column 4:
        x: &a [*a]
           ^
    """
    return loader.construct_sequence(node, deep=True)


_LocatingSafeLoader.add_constructor("tag:yaml.org,2002:seq", _construct_list)


class _DuplicateTrackingSafeLoader(_LocatingSafeLoader):
    """SafeLoader that records duplicate top-level keys.

    Notes
    -----
    PyYAML constructs sequence (list) items AFTER exiting parent mappings,
    so simple depth-counting doesn't work for nested structures. Instead,
    we explicitly track the root mapping node and only consider keys as
    top-level if they're direct children of that root node.
    """

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self.top_level_key_values: dict[t.Any, list[t.Any]] = {}
        self._root_mapping_node: yaml.nodes.MappingNode | None = None
        self.top_level_items: list[tuple[t.Any, t.Any]] = []


def _duplicate_tracking_construct_mapping(
    loader: _DuplicateTrackingSafeLoader,
    node: yaml.nodes.MappingNode,
    deep: bool = False,
) -> dict[t.Any, t.Any]:
    # First mapping encountered is the root - remember it
    if loader._root_mapping_node is None:
        loader._root_mapping_node = node

    loader.flatten_mapping(node)
    mapping: dict[t.Any, t.Any] = {}

    for key_node, value_node in node.value:
        construct = t.cast(
            "t.Callable[[yaml.nodes.Node], t.Any]",
            loader.construct_object,
        )
        at_root = node is loader._root_mapping_node
        key = _root_key(loader, key_node) if at_root else construct(key_node)
        if not isinstance(key, collections.abc.Hashable):
            raise yaml.constructor.ConstructorError(
                None,
                None,
                "a key must be text, not a list or a mapping",
                key_node.start_mark,
            )
        value = construct(value_node)

        # Only track keys that are direct children of the root mapping
        if at_root:
            # Copied once loading ends: PyYAML fills nested lists last, and a
            # copy made here would keep them empty.
            loader.top_level_key_values.setdefault(key, []).append(value)
            loader.top_level_items.append((key, value))

        mapping[key] = value

    return mapping


_DuplicateTrackingSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _duplicate_tracking_construct_mapping,
)


def _key_location(path: tuple[object, ...]) -> str:
    """Return where a key sits in a configuration file.

    Examples
    --------
    >>> _key_location(("~/code/", "flask", "worktrees", 0, "dir"))
    "'~/code/' -> 'flask' -> 'worktrees'[0] -> 'dir'"
    """
    location = ""
    for part in path:
        if isinstance(part, int):
            location += f"[{part}]"
        else:
            location += f"{' -> ' if location else ''}{part!r}"
    return location


def _repeated_yaml_keys(root: yaml.nodes.Node | None) -> list[str]:
    r"""Return the keys below the top level that a mapping names more than once.

    Keys that a merge (``<<``) brings in are not repeats, and top-level keys are
    left out because their sections are merged.

    Examples
    --------
    >>> _repeated_yaml_keys(yaml.compose("~/a/:\n  x: u\n  x: v\n~/a/:\n  x: w\n"))
    ["'~/a/' -> 'x'"]
    >>> _repeated_yaml_keys(yaml.compose("a: &b {x: u}\nc: {<<: *b, x: v}\n"))
    []
    """
    found: list[str] = []
    visited: set[int] = set()

    def visit(node: yaml.nodes.Node, path: tuple[object, ...]) -> None:
        if id(node) in visited:
            return
        visited.add(id(node))
        if isinstance(node, yaml.nodes.SequenceNode):
            for index, item in enumerate(node.value):
                visit(item, (*path, index))
        elif isinstance(node, yaml.nodes.MappingNode):
            counts: collections.Counter[tuple[str, str]] = collections.Counter()
            for key_node, value_node in node.value:
                here = (*path, str(key_node.value))
                if (
                    isinstance(key_node, yaml.nodes.ScalarNode)
                    and key_node.tag != "tag:yaml.org,2002:merge"
                    and node is not root
                ):
                    key = (key_node.tag, key_node.value)
                    counts[key] += 1
                    if counts[key] == 2:
                        found.append(_key_location(here))
                visit(value_node, here)

    if root is not None:
        visit(root, ())
    return found


class _JSONObject(list[tuple[str, object]]):
    """Members of a JSON object in file order, repeated names included."""


def _parse_json(content: str) -> tuple[object, list[str]]:
    """Return the data in *content* and the keys an object names more than once.

    Examples
    --------
    >>> _parse_json('{"~/a/": {"x": "u"}, "~/a/": {"x": "v", "x": "w"}}')
    ({'~/a/': {'x': 'w'}}, ["'~/a/'", "'~/a/' -> 'x'"])
    """
    found: list[str] = []

    def build(value: object, path: tuple[object, ...]) -> object:
        if isinstance(value, _JSONObject):
            counts = collections.Counter(name for name, _member in value)
            found.extend(
                _key_location((*path, name)) for name, n in counts.items() if n > 1
            )
            return {name: build(member, (*path, name)) for name, member in value}
        if isinstance(value, list):
            return [build(item, (*path, index)) for index, item in enumerate(value)]
        return value

    return build(json.loads(content, object_pairs_hook=_JSONObject), ()), found


class DuplicateAwareConfigReader(ConfigReader):
    """ConfigReader that tracks repeated workspace sections and keys.

    An ``if:`` at the top of the file is no workspace root, so it is kept out of
    all of them.
    """

    content: dict[str, t.Any]
    condition: dict[str, t.Any]
    """The ``if:`` of the whole file as a section, or an empty mapping."""

    def __init__(
        self,
        content: dict[str, t.Any],
        *,
        duplicate_sections: dict[str, list[t.Any]] | None = None,
        top_level_items: list[tuple[str, t.Any]] | None = None,
        repeated_keys: list[str] | None = None,
    ) -> None:
        self.condition, roots = split_condition(content.items())
        super().__init__(dict(roots) if self.condition else content)
        self._duplicate_sections = duplicate_sections or {}
        self._top_level_items = split_condition(top_level_items or [])[1]
        self._repeated_keys = repeated_keys or []

    @property
    def duplicate_sections(self) -> dict[str, list[t.Any]]:
        """Mapping of top-level keys to the list of duplicated values."""
        return self._duplicate_sections

    @property
    def top_level_items(self) -> list[tuple[str, t.Any]]:
        """Ordered list of top-level items, including duplicates."""
        return copy.deepcopy(self._top_level_items)

    @property
    def repeated_keys(self) -> list[str]:
        """Location of each key whose earlier values the file loses."""
        return list(self._repeated_keys)

    @classmethod
    def _from_yaml(cls, content: str) -> DuplicateAwareConfigReader:
        loader = _DuplicateTrackingSafeLoader(content)

        try:
            node = loader.get_single_node()
            # Read before construction, which folds merged keys into the node.
            repeated_keys = _repeated_yaml_keys(node)
            data = None if node is None else loader.construct_document(node)
        finally:
            loader.dispose()

        loaded = _roots(data)

        duplicate_sections = {
            t.cast("str", key): [copy.deepcopy(value) for value in values]
            for key, values in loader.top_level_key_values.items()
            if len(values) > 1
        }
        if "if" in duplicate_sections:
            raise TypeError(_TWO_CONDITIONS)

        top_level_items = [
            (t.cast("str", key), copy.deepcopy(value))
            for key, value in loader.top_level_items
        ]

        return cls(
            loaded,
            duplicate_sections=duplicate_sections,
            top_level_items=top_level_items,
            repeated_keys=repeated_keys,
        )

    @classmethod
    def from_text(cls, content: str, fmt: FormatLiteral) -> DuplicateAwareConfigReader:
        r"""Parse *content* in *fmt*, recording what a plain load would lose.

        Raises
        ------
        TypeError
            When *content* does not hold a mapping at the top level, or has two
            conditions there.

        Examples
        --------
        >>> text = "~/a/:\n  x: u\n~/a/:\n  y: v\n"
        >>> reader = DuplicateAwareConfigReader.from_text(text, "yaml")
        >>> sorted(reader.duplicate_sections)
        ['~/a/']
        >>> DuplicateAwareConfigReader.from_text('["~/a/"]', "json")
        Traceback (most recent call last):
        ...
        TypeError: expected workspace roots such as '~/code/' at the top, not a list
        """
        if fmt == "yaml":
            return cls._from_yaml(content)
        data, repeated_keys = _parse_json(content)
        if _key_location(("if",)) in repeated_keys:
            raise TypeError(_TWO_CONDITIONS)
        return cls(_roots(data), repeated_keys=repeated_keys)

    @classmethod
    def from_file(cls, path: pathlib.Path) -> DuplicateAwareConfigReader:
        r"""Load *path*, recording what a plain load would lose.

        Examples
        --------
        >>> config_file = tmp_path / "repeated.yaml"
        >>> _ = config_file.write_text("~/a/:\n  x: u\n  x: v\n", encoding="utf-8")
        >>> reader = DuplicateAwareConfigReader.from_file(config_file)
        >>> reader.content, reader.repeated_keys
        ({'~/a/': {'x': 'v'}}, ["'~/a/' -> 'x'"])
        """
        fmt = config_format_from_path(path)
        if fmt is None:
            msg = f"{path.suffix} not supported in {path}"
            raise NotImplementedError(msg)
        return cls.from_text(path.read_text(encoding="utf-8"), fmt)

    @classmethod
    def _from_file(cls, path: pathlib.Path) -> dict[str, t.Any]:
        return cls.from_file(path).content

    @classmethod
    def load_with_duplicates(
        cls,
        path: pathlib.Path,
    ) -> tuple[dict[str, t.Any], dict[str, list[t.Any]], list[tuple[str, t.Any]]]:
        reader = cls.from_file(path)
        return reader.content, reader.duplicate_sections, reader.top_level_items

    @classmethod
    def load_items(cls, path: pathlib.Path) -> list[tuple[object, object]]:
        r"""Return every top-level ``(key, value)`` pair of *path*, in file order.

        Duplicate top-level keys are kept, and every value is fully built and
        independent of the others, even where the file shares one value through
        a YAML anchor.

        Raises
        ------
        TypeError
            When the file does not hold a mapping at the top level.

        Examples
        --------
        >>> config_file = tmp_path / "items.yaml"
        >>> _ = config_file.write_text(
        ...     "~/a/:\n  x: {repo: u, worktrees: [{dir: d, tag: v1}]}\n"
        ...     "~/a/:\n  y: u2\n",
        ...     encoding="utf-8",
        ... )
        >>> DuplicateAwareConfigReader.load_items(config_file)
        [('~/a/', {'x': {'repo': 'u', 'worktrees': [{'dir': 'd', 'tag': 'v1'}]}}),
         ('~/a/', {'y': 'u2'})]
        """
        fmt = config_format_from_path(path)
        if fmt is None:
            msg = f"{path.suffix} not supported in {path}"
            raise NotImplementedError(msg)
        return cls.parse_items(path.read_text(encoding="utf-8"), fmt)

    @classmethod
    def parse_items(
        cls,
        content: str,
        fmt: FormatLiteral,
    ) -> list[tuple[object, object]]:
        """Return the top-level pairs of config *content*; see :meth:`load_items`.

        Examples
        --------
        >>> DuplicateAwareConfigReader.parse_items('{"~/a/": {"x": "u"}}', "json")
        [('~/a/', {'x': 'u'})]
        """
        if fmt == "json":
            roots = _roots(ConfigReader._load("json", content))
            return [(key, copy.deepcopy(value)) for key, value in roots.items()]

        loader = _LocatingSafeLoader(content)
        try:
            node = loader.get_single_node()
            if not isinstance(node, yaml.nodes.MappingNode):
                data = None if node is None else loader.construct_document(node)
                return list(_roots(data).items())
            loader.flatten_mapping(node)
            pairs = [
                (
                    _root_key(loader, key_node),
                    loader.construct_object(value_node, deep=True),
                )
                for key_node, value_node in node.value
            ]
        finally:
            loader.dispose()
        return [(key, copy.deepcopy(value)) for key, value in pairs]

    @staticmethod
    def misread_label(content: str) -> MisreadLabel | None:
        r"""Return the first YAML root or repository name that is not a string.

        Examples
        --------
        >>> DuplicateAwareConfigReader.misread_label("~:\n  x: u\non:\n  y: u\n")
        MisreadLabel(kind='workspace root', line=3, text='on')
        >>> DuplicateAwareConfigReader.misread_label("~/a/:\n  2048: u\n")
        MisreadLabel(kind='repository name', line=2, text='2048')
        >>> DuplicateAwareConfigReader.misread_label("~/a/:\n  x: u\n")
        """
        loader = yaml.SafeLoader(content)
        try:
            root = loader.get_single_node()
            for node, section in root.value if root is not None else ():
                if not isinstance(_root_key(loader, node), str):
                    return MisreadLabel(
                        "workspace root", node.start_mark.line + 1, str(node.value)
                    )
                if not isinstance(section, yaml.MappingNode):
                    continue
                for name, _entry in section.value:
                    # A merge key (<<) names another section, not a repository.
                    if name.tag == "tag:yaml.org,2002:merge":
                        continue
                    if not isinstance(loader.construct_object(name, deep=True), str):
                        return MisreadLabel(
                            "repository name", name.start_mark.line + 1, str(name.value)
                        )
        finally:
            loader.dispose()
        return None
