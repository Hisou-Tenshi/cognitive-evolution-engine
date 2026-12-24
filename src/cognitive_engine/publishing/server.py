"""Local read-only static site server bound to 127.0.0.1 (GET/HEAD only)."""

from __future__ import annotations

import functools
import http.server
from pathlib import Path


class ReadOnlySiteHandler(http.server.SimpleHTTPRequestHandler):
    """Serves static files without directory listing side effects and rejects write methods."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - stdlib signature
        return

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        self.send_error(405, "Method Not Allowed")

    def do_PUT(self) -> None:  # noqa: N802
        self.send_error(405, "Method Not Allowed")

    def do_DELETE(self) -> None:  # noqa: N802
        self.send_error(405, "Method Not Allowed")

    def do_PATCH(self) -> None:  # noqa: N802
        self.send_error(405, "Method Not Allowed")

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()


def make_server(
    site_dir: str | Path, *, host: str = "127.0.0.1", port: int = 8000
) -> http.server.ThreadingHTTPServer:
    """Create a local read-only HTTP server (refuses non-loopback hosts)."""
    if host != "127.0.0.1":
        raise ValueError("serve only binds to 127.0.0.1 (loopback only)")
    site = Path(site_dir).resolve()
    if not site.is_dir():
        raise FileNotFoundError(f"Site directory not found: {site}")
    handler = functools.partial(ReadOnlySiteHandler, directory=str(site))
    server = http.server.ThreadingHTTPServer((host, int(port)), handler)
    server.daemon_threads = True
    return server
