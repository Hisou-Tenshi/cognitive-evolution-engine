#!/usr/bin/env python3
"""Verify the locally built static site: serve on 127.0.0.1 ephemeral port and check pages.

Usage:
    .venv/bin/python scripts/verify_local_site.py [--site-dir site] [--base-path ""]

Checks HTTP 200 for the 5 page types + local KaTeX/CSS/JS assets, key DOM nodes, and zero
broken internal links via ``cognitive_engine.publishing.linkcheck``. No external requests.
"""

from __future__ import annotations

import argparse
import sys
import threading
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from cognitive_engine.publishing.linkcheck import check_site_links  # noqa: E402
from cognitive_engine.publishing.server import make_server  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--site-dir", type=Path, default=REPO_ROOT / "site")
    parser.add_argument("--base-path", type=str, default="")
    args = parser.parse_args()
    site_dir = args.site_dir.resolve()
    if not (site_dir / "index.html").is_file():
        print(
            f"Site not built at {site_dir}. Run: cognitive-engine build-site",
            file=sys.stderr,
        )
        return 1
    broken = check_site_links(site_dir, base_path=args.base_path)
    if broken:
        print(f"Broken links: {broken[:5]}", file=sys.stderr)
        return 1

    server = make_server(site_dir, port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    # The local server mounts site_dir at /, even for a Pages project subpath.
    base = f"http://127.0.0.1:{port}"
    try:
        with httpx.Client(timeout=10.0, trust_env=False) as client:
            index = client.get(f"{base}/")
            assert index.status_code == 200 and 'name="viewport"' in index.text
            pages = [
                ("/", "首页"),
                ("/articles/", "文章列表"),
                ("/disciplines/", "学科总览"),
                ("/knowledge/", "知识索引"),
                ("/about/", "关于"),
            ]
            article_links = []
            for path, label in pages:
                resp = client.get(f"{base}{path}")
                print(f"{label}: {resp.status_code} {path}")
                assert resp.status_code == 200, (label, resp.status_code)
                if path == "/articles/":
                    import re

                    article_links = sorted(
                        set(re.findall(r'href="([^"]*?/articles/\d{8}-[^"/]+/)"', resp.text))
                    )
            for link in article_links[:5]:
                rel = link[len(args.base_path.rstrip("/")) :] if args.base_path else link
                resp = client.get(f"{base}{rel}")
                print(f"文章详情: {resp.status_code} {rel}")
                assert resp.status_code == 200 and 'id="survey-root"' in resp.text
            for asset in [
                "/static/css/style.css",
                "/static/js/site.js",
                "/static/vendor/katex/katex.min.css",
                "/static/vendor/katex/katex.min.js",
                "/static/vendor/katex/contrib/auto-render.min.js",
            ]:
                resp = client.get(f"{base}{asset}")
                assert resp.status_code == 200, (asset, resp.status_code)
            print("Local site verification OK (pages, assets, links).")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
