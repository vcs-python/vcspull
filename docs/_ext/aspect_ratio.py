"""Reserve demo image space via aspect-ratio so pages don't shift on load (CLS).

Sphinx's HTML writer renders image ``:width:`` as an inline pixel style, which
overrides the theme's ``height: auto`` and distorts responsive images. Instead
this stamps each demo ``<img>`` with ``width:<W>px; max-width:100%;
aspect-ratio:W/H`` (computed from the source GIF): the gif shows at its real
size, shrinks on a narrow screen, never scales up, and the browser reserves the
correct box before it loads (no layout shift).
"""

from __future__ import annotations

import re
import typing as t
from pathlib import Path

from sphinx.util.images import get_image_size

if t.TYPE_CHECKING:
    import collections.abc

    from docutils import nodes
    from sphinx.application import Sphinx
    from sphinx.environment import BuildEnvironment
    from sphinx.util.typing import ExtensionMetadata

_IMG = re.compile(r'<img\b[^>]*?\bsrc="[^"]+?/([^"/]+?\.gif)"[^>]*?/?>')
_STYLE = re.compile(r'style="[^"]*"')
_sizes: dict[str, tuple[int, int]] = {}


def _index_sizes(app: Sphinx, env: BuildEnvironment) -> None:
    """Map each published GIF to its ``(width, height)``.

    Sphinx's own list of images tells files with the same name apart: it says
    which source a page uses, and the name it's published under.
    """
    for source, (_, published) in env.images.items():
        if published.endswith(".gif"):
            size = get_image_size(Path(app.srcdir) / source)
            if size is not None:
                _sizes[published] = size


def _inject(
    app: Sphinx,
    pagename: str,
    templatename: str,
    context: collections.abc.MutableMapping[str, str],
    doctree: nodes.document | None,
) -> None:
    """Rewrite demo ``<img>`` tags to carry their real size and shape."""
    del app, pagename, templatename, doctree
    body = context.get("body")
    if not isinstance(body, str) or "_images/" not in body:
        return

    def repl(match: re.Match[str]) -> str:
        tag, name = match.group(0), match.group(1)
        size = _sizes.get(name)
        if size is None or "aspect-ratio" in tag:
            return tag
        style = f"width:{size[0]}px;max-width:100%;aspect-ratio:{size[0]}/{size[1]}"
        if 'style="' in tag:
            return _STYLE.sub(f'style="{style}"', tag)
        return tag[:-1].rstrip("/") + f' style="{style}" />'

    context["body"] = _IMG.sub(repl, body)


def setup(app: Sphinx) -> ExtensionMetadata:
    """Register the aspect-ratio injector."""
    app.connect("env-updated", _index_sizes)
    app.connect("html-page-context", _inject)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
