"""Markdown -> sanitized HTML with LaTeX math protection and source citation anchors.

Uses ``markdown`` (extra/toc/sane_lists) + ``pymdownx.arithmatex`` (generic delimiters so
client-side local KaTeX auto-render handles formulas) + ``nh3`` allowlist sanitization.
Raw HTML/scripts/event handlers are stripped; external links receive rel="noopener noreferrer".
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any

import markdown
import nh3
from jinja2 import Template

from cognitive_engine.schemas.visuals import SLOT, PublishedVisual

_VISUAL_PARAGRAPH = re.compile(r"<p>" + SLOT.pattern + r"</p>")

_CITATION_RE = re.compile(r"\[\^(src_[0-9a-f]{12})\]")

_ALLOWED_TAGS = {
    "p",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "ul",
    "ol",
    "li",
    "blockquote",
    "pre",
    "code",
    "table",
    "thead",
    "tbody",
    "tr",
    "th",
    "td",
    "hr",
    "br",
    "strong",
    "em",
    "del",
    "sup",
    "sub",
    "a",
    "span",
    "div",
    "details",
    "summary",
    "figure",
    "figcaption",
}
_ALLOWED_ATTRIBUTES = {
    "a": {"href", "title", "target", "aria-label"},
    "span": {"class", "id"},
    "div": {"class", "id"},
    "li": {"id"},
    "code": {"class"},
    "th": {"colspan", "rowspan", "align"},
    "td": {"colspan", "rowspan", "align"},
    "sup": {"class", "id"},
    "details": {"open"},
}


def render_markdown_with_citations(body_markdown: str, sources: Iterable[Any] = ()) -> str:
    """Render article Markdown to sanitized HTML.

    ``[^src_xxxxxxxxxxxx]`` citations are converted to superscript anchors pointing at
    ``#source-src_xxxxxxxxxxxx`` (source list is rendered separately by the template).
    """
    number_by_id: dict[str, int] = {}
    for idx, src in enumerate(sources, start=1):
        sid = getattr(src, "source_id", None)
        if isinstance(sid, str):
            number_by_id[sid] = idx

    def _replace_citation(match: re.Match[str]) -> str:
        sid = match.group(1)
        num = number_by_id.get(sid)
        if num is None:
            return match.group(0)
        return (
            f'<sup class="cite"><a href="#source-{sid}" aria-label="来源 {num}">[{num}]</a></sup>'
        )

    text = _CITATION_RE.sub(_replace_citation, body_markdown)
    raw_html = markdown.markdown(
        text,
        extensions=["extra", "toc", "sane_lists", "pymdownx.arithmatex"],
        extension_configs={"pymdownx.arithmatex": {"generic": True}},
    )
    return nh3.clean(
        raw_html,
        tags=_ALLOWED_TAGS,
        attributes=_ALLOWED_ATTRIBUTES,
        url_schemes={"http", "https", "mailto"},
        link_rel="noopener noreferrer",
        strip_comments=True,
    )


def render_visuals(
    html: str,
    visuals: Sequence[PublishedVisual],
    source_numbers: dict[str, int],
    template: Template,
) -> str:
    """Substitute entire paragraphs once, after nh3. No new Markdown permissions."""
    by_id = {v.id: v for v in visuals}
    number = 0

    def render(match: re.Match[str]) -> str:
        nonlocal number
        visual = by_id.pop(match.group(1))
        number += 1
        return template.render(
            v=visual,
            number=number,
            source_number=source_numbers[visual.source_id] if visual.kind != "commons" else None,
        )

    result = _VISUAL_PARAGRAPH.sub(render, html)
    if by_id:
        raise ValueError("Visual slots must render as standalone Markdown paragraphs")
    return result


def valid_visual_paragraphs(body: str) -> bool:
    """Reject slots inside fenced code, comments and other non-paragraph contexts."""
    html = render_markdown_with_citations(body)
    return _VISUAL_PARAGRAPH.findall(html) == SLOT.findall(body)
