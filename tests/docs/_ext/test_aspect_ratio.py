"""Tests for the extension that gives demo images their real size."""

from __future__ import annotations

import struct
import typing as t
from types import SimpleNamespace

import aspect_ratio

if t.TYPE_CHECKING:
    import pathlib

    import pytest


def test_an_image_keeps_its_own_size_when_another_has_its_name(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the file that a page uses decides how large the page shows it."""
    monkeypatch.setattr(aspect_ratio, "_sizes", {})
    for folder, size in (("unused", (1400, 212)), ("used", (579, 152))):
        (tmp_path / folder).mkdir()
        header = b"GIF89a" + struct.pack("<HH", *size)
        (tmp_path / folder / "demo.gif").write_bytes(header)
    images = {"used/demo.gif": ({"index"}, "demo.gif")}
    app = t.cast("t.Any", SimpleNamespace(srcdir=tmp_path))
    env = t.cast("t.Any", SimpleNamespace(images=images))
    context = {"body": '<img alt="Demo" src="_images/demo.gif" />'}

    aspect_ratio._index_sizes(app, env)
    aspect_ratio._inject(app, "index", "page.html", context, None)

    assert "width:579px;max-width:100%;aspect-ratio:579/152" in context["body"]
