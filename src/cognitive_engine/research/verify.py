"""URL safety, DOI normalization, HTML text extraction and title matching helpers."""

from __future__ import annotations

import ipaddress
import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urlparse

_DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")


def normalize_doi(raw: str | None) -> str | None:
    if not raw:
        return None
    value = raw.strip()
    lowered = value.lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "doi:"):
        if lowered.startswith(prefix):
            value = value[len(prefix) :]
            lowered = value.lower()
            break
    value = value.strip().rstrip(".,;)")
    if not _DOI_RE.match(value):
        return None
    return value.lower()


def is_safe_public_url(url: str) -> bool:
    """Block non-http(s), localhost, and private/loopback/link-local IP literals (SSRF guard)."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    if parsed.username or parsed.password:
        return False
    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


class _TextExtractor(HTMLParser):
    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
        elif tag in {"p", "h1", "h2", "h3", "h4", "li", "section", "div", "br"}:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag in {"p", "h1", "h2", "h3", "h4", "li", "section"}:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data.strip():
            self.parts.append(data)


def html_to_plain_text(html_text: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        # Fallback: strip tags via regex, never crash on malformed HTML.
        stripped = re.sub(r"<script\b.*?</script>", " ", html_text, flags=re.IGNORECASE | re.DOTALL)
        stripped = re.sub(r"<style\b.*?</style>", " ", stripped, flags=re.IGNORECASE | re.DOTALL)
        return _WS_RE.sub(" ", unescape(re.sub(r"<[^>]+>", " ", stripped))).strip()
    return _WS_RE.sub(" ", " ".join(parser.parts)).strip()


def _tokens_for_similarity(text: str) -> set[str]:
    lowered = text.lower()
    tokens = set(re.findall(r"[a-z0-9]+", lowered))
    cjk_chars = re.findall(r"[一-鿿]", lowered)
    for i in range(len(cjk_chars) - 1):
        tokens.add("".join(cjk_chars[i : i + 2]))
    return {t for t in tokens if len(t) > 1 or t.isascii()}


def title_similarity(a: str, b: str) -> float:
    """Jaccard-like token overlap in [0, 1] for verifying DOI metadata title consistency."""
    ta, tb = _tokens_for_similarity(a), _tokens_for_similarity(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def domain_matches_priority(url: str, priority_domains: list[str]) -> bool:
    host = (urlparse(url).hostname or "").lower()
    for dom in priority_domains:
        d = dom.lower().strip()
        if d and (host == d or host.endswith("." + d)):
            return True
    return False
