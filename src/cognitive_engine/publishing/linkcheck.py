"""Internal link checker for the generated static site (zero external requests)."""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

_SKIP_SCHEMES = ("http://", "https://", "mailto:", "tel:", "data:", "javascript:")


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.ids: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        elem_id = attr_map.get("id", "").strip()
        if elem_id:
            self.ids.add(elem_id)
        if tag == "a" and attr_map.get("href"):
            self.links.append(attr_map["href"].strip())
        elif tag in {"img", "script"} and attr_map.get("src"):
            self.links.append(attr_map["src"].strip())
        elif tag == "link" and attr_map.get("href"):
            self.links.append(attr_map["href"].strip())


def _parse_html(path: Path) -> _PageParser:
    parser = _PageParser()
    parser.feed(path.read_text(encoding="utf-8"))
    parser.close()
    return parser


def check_site_links(site_dir: str | Path, *, base_path: str = "") -> list[str]:
    """Return human-readable broken internal link descriptions (empty list == all good)."""
    root = Path(site_dir).resolve()
    if not root.is_dir():
        return [f"site directory missing: {root}"]
    html_files = sorted(root.rglob("*.html"))
    if not html_files:
        return [f"no HTML files found under {root}"]
    parsed: dict[Path, _PageParser] = {p.resolve(): _parse_html(p) for p in html_files}
    base = base_path.rstrip("/")
    broken: list[str] = []

    for page in html_files:
        page_res = page.resolve()
        rel_page = page_res.relative_to(root).as_posix()
        for raw_link in parsed[page_res].links:
            if not raw_link or raw_link.startswith(_SKIP_SCHEMES):
                continue
            raw_path, _, fragment = raw_link.partition("#")
            path_part, _, _query = raw_path.partition("?")
            path_part = unquote(path_part)
            if not path_part:
                if fragment and fragment not in parsed[page_res].ids:
                    broken.append(f"{rel_page}: missing fragment #{fragment}")
                continue
            if path_part.startswith("/"):
                if base:
                    if not (path_part == base or path_part.startswith(base + "/")):
                        broken.append(f"{rel_page}: link {raw_link} outside base_path {base}")
                        continue
                    path_part = path_part[len(base) :] or "/"
                target = (root / path_part.lstrip("/")).resolve()
            else:
                target = (page_res.parent / path_part).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                broken.append(f"{rel_page}: link {raw_link} escapes site root")
                continue
            if target.is_dir() or path_part.endswith("/"):
                candidate = target / "index.html"
                if not candidate.is_file():
                    broken.append(f"{rel_page}: directory link {raw_link} missing index.html")
                    continue
                target = candidate
            elif not target.exists() and not target.suffix:
                candidate = target / "index.html"
                if candidate.is_file():
                    target = candidate
            if not target.is_file():
                broken.append(f"{rel_page}: broken link {raw_link}")
                continue
            if fragment and target.suffix == ".html":
                target_parser = parsed.get(target.resolve())
                if target_parser is None:
                    target_parser = _parse_html(target)
                if fragment not in target_parser.ids:
                    broken.append(f"{rel_page}: link {raw_link} missing fragment #{fragment}")
    return broken


def assert_no_broken_links(site_dir: str | Path, *, base_path: str = "") -> None:
    broken = check_site_links(site_dir, base_path=base_path)
    if broken:
        preview = "; ".join(broken[:5])
        raise ValueError(f"Broken internal links ({len(broken)}): {preview}")
