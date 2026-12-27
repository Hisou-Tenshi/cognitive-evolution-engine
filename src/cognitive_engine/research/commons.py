"""Resolve optional illustration requests once, after review. No image downloads."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from html import unescape
from typing import Any

import httpx
import nh3

from cognitive_engine.schemas.visuals import (
    CommonsImage,
    Diagram,
    DraftVisual,
    ImageRequest,
    PublishedVisual,
)

_TOKEN = "https://meta.wikimedia.org/w/rest.php/oauth2/access_token"
_API = "https://commons.wikimedia.org/w/api.php"
_AGENT = (
    "CognitiveEvolutionEngineBot/0.1 (https://github.com/Hisou-Tenshi/cognitive-evolution-engine)"
)
_LOG = logging.getLogger(__name__)


def _candidate(request: ImageRequest, page: dict[str, Any]) -> CommonsImage | None:
    """Reject ambiguous licenses, missing authors and unrelated file titles."""
    filename = page["title"].removeprefix("File:")
    words = set(re.findall(r"\w+", filename.casefold().replace("_", " ")))
    if not words.issuperset(re.findall(r"\w+", request.query.casefold())):
        return None
    info = page["imageinfo"][0]
    if info["mime"] not in {"image/jpeg", "image/png", "image/webp"} or info.get("badfile"):
        return None
    meta = info["extmetadata"]

    def plain(name: str) -> str:
        # extmetadata contains arbitrary HTML, including in author/credit fields.
        value = meta.get(name, {}).get("value", "")
        return " ".join(unescape(nh3.clean(value, tags=set())).split())

    artist = plain("Artist")
    if plain("Restrictions") or artist.lower() in {"", "unknown", "unknown author", "anonymous"}:
        return None
    credit = plain("Credit")
    attribution = plain("Attribution")
    image = CommonsImage(
        id=request.id,
        kind="commons",
        title=request.title,
        filename=filename,
        page=info["descriptionurl"],
        thumbnail=info["thumburl"],
        width=info["thumbwidth"],
        height=info["thumbheight"],
        artist=artist,
        attribution=attribution if attribution != artist else "",
        credit=credit if credit not in {"Own work", artist, attribution} else "",
        license=plain("LicenseShortName"),
    )
    url = plain("LicenseUrl").replace("http://", "https://", 1)
    if image.license in {"Public domain", "CC0"} and plain("Copyrighted").lower() != "false":
        return None
    if image.license != "Public domain" and not url:
        return None
    if url and url.rstrip("/") != image.license_url.rstrip("/"):
        return None
    return image


def _search(
    client: httpx.Client, token: str, request: ImageRequest, used: set[str]
) -> CommonsImage | None:
    response = client.get(
        _API,
        headers={"Authorization": f"Bearer {token}"},
        params={
            "action": "query",
            "format": "json",
            "formatversion": 2,
            "maxlag": 5,
            "generator": "search",
            "gsrnamespace": 6,
            "gsrsearch": f"{request.query} filetype:bitmap",
            "gsrlimit": 8,
            "prop": "imageinfo",
            "iiprop": "url|mime|size|extmetadata|badfile",
            "iiurlwidth": 960,
            "iiextmetadatalanguage": "en",
            "iiextmetadatafilter": (
                "Artist|Attribution|Credit|Restrictions|LicenseShortName|LicenseUrl|Copyrighted"
            ),
        },
    )
    data = response.raise_for_status().json()
    if "error" in data or "errors" in data:
        raise ValueError("Commons API error")
    pages = data.get("query", {}).get("pages", [])
    for page in sorted(pages, key=lambda p: p.get("index", 999)):
        try:
            image = _candidate(request, page)
        except (KeyError, IndexError, ValueError, TypeError, AttributeError):
            continue
        if image and image.page not in used:
            return image
    return None


def resolve_visuals(
    body: str,
    visuals: Sequence[DraftVisual],
    env: Mapping[str, str],
    *,
    transport: httpx.BaseTransport | None = None,
) -> tuple[str, list[PublishedVisual]]:
    """One token per article, serial queries, no retry on overload or authentication failure."""
    requests = [v for v in visuals if isinstance(v, ImageRequest)]
    key = env.get("WIKIMEDIA_KEY", "").strip()
    secret = env.get("WIKIMEDIA_SECRET", "").strip()
    resolved: dict[str, CommonsImage] = {}
    if requests and key and secret:
        try:
            with httpx.Client(
                headers={"User-Agent": _AGENT},
                timeout=10,
                transport=transport,
                follow_redirects=False,
            ) as client:
                response = client.post(
                    _TOKEN,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": key,
                        "client_secret": secret,
                    },
                )
                token = response.raise_for_status().json()["access_token"]
                if not isinstance(token, str) or not token.strip():
                    raise ValueError("Missing access token")
                for request in requests:
                    image = _search(client, token, request, {i.page for i in resolved.values()})
                    if image:
                        resolved[request.id] = image
        except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError) as exc:
            # Stop the batch even for HTTP 200 maxlag/ratelimited. Never log bodies or headers.
            _LOG.warning("Commons lookup stopped (%s)", type(exc).__name__)

    published: list[PublishedVisual] = []
    for visual in visuals:
        if isinstance(visual, Diagram):
            published.append(visual)
        elif visual.id in resolved:
            published.append(resolved[visual.id])
        else:
            body = body.replace(f"[[visual:{visual.id}]]", "")
            _LOG.info("Omitting unavailable Commons illustration %s", visual.id)
    return body.strip(), published
