"""Deterministic article hard gates (pure code, zero LLM calls).

Used in Phase 4's bounded Writer <-> Reviewer loop and in Phase 5 publication. Failures
return a list of concrete issue strings so Writer can repair them within max revisions.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from cognitive_engine.core.config import ReviewSettings
from cognitive_engine.publishing.markdown_render import valid_visual_paragraphs
from cognitive_engine.schemas.visuals import prose_length
from cognitive_engine.schemas.workflow import DraftArticle

_CITATION_RE = re.compile(r"\[\^(src_[0-9a-f]{12})\]")
def check_draft_hard_gates(
    draft: DraftArticle,
    *,
    allowed_source_ids: Iterable[str],
    review_settings: ReviewSettings,
    forbidden_substrings: Iterable[str] = (),
) -> list[str]:
    """Return all hard-gate violations (empty list means draft passes code gates)."""
    issues: list[str] = []
    allowed = set(allowed_source_ids)

    if draft.visuals and not valid_visual_paragraphs(draft.body_markdown):
        issues.append("visual_gate: use standalone visual paragraphs outside code and HTML")
    body_len = prose_length(draft.body_markdown)
    if not (review_settings.min_article_chars <= body_len <= review_settings.max_article_chars):
        issues.append(
            f"article_length_gate: body_markdown length {body_len} outside "
            f"[{review_settings.min_article_chars}, {review_settings.max_article_chars}] chars"
        )

    cited = set(_CITATION_RE.findall(draft.body_markdown))
    if not cited:
        issues.append("citation_gate: body_markdown has no [^src_xxxxxxxxxxxx] source citations")
    unknown_cited = sorted(cited - allowed)
    if unknown_cited:
        issues.append(f"source_whitelist_gate: citations not in verified sources: {unknown_cited}")

    visual_text = " ".join(v.model_dump_json() for v in draft.visuals)
    for bad in forbidden_substrings:
        needle = bad.strip()
        if needle and len(needle) >= 4 and (needle in draft.body_markdown or needle in visual_text):
            issues.append("privacy_gate: draft contains a forbidden private path/token string")
            break

    return issues
