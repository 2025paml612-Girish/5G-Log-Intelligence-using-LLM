"""Dependency-free development server.

    python -m nrcopilot.api.devserver

Serves exactly the same routes as the FastAPI app, using only the standard
library. It exists for two situations that are both real rather than
hypothetical:

* **An environment with no package index.** An air-gapped operator network, or
  a CI container without PyPI access, cannot install FastAPI. The copilot should
  still start.
* **Verifying the UI without a framework.** The single-page app is exercised
  against this server in tests, so the front end is covered even where the
  production transport cannot be imported.

Both transports delegate to :mod:`nrcopilot.api.service`, so there is one
implementation of every endpoint and the two cannot drift. This is a development
and fallback server: it is threaded but has none of the production concerns
uvicorn handles, and it says so on startup.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from nrcopilot.api.service import CopilotService, ServiceError, get_service
from nrcopilot.common.config import AppConfig, get_config
from nrcopilot.common.logging import get_logger, setup_logging
from nrcopilot.common.utils import json_default

log = get_logger(__name__)

API_PREFIX = "/api/v1"
MAX_BODY_BYTES = 512 * 1024 * 1024


def _route(service: CopilotService, method: str, path: str,
           query: dict[str, list[str]], body: Any) -> tuple[int, Any]:
    """Map one request onto the service. Shared by both transports' contracts."""
    def first(name: str) -> str | None:
        values = query.get(name)
        return values[0] if values else None

    if method == "GET":
        if path in ("/health", f"{API_PREFIX}/health"):
            return 200, service.health()
        if path == f"{API_PREFIX}/releases":
            return 200, service.releases()
        if path == f"{API_PREFIX}/capabilities":
            return 200, service.capabilities()
        if path == f"{API_PREFIX}/rules":
            return 200, service.rules(first("release"))
        if path == f"{API_PREFIX}/metrics":
            return 200, service.metrics()
        if path == f"{API_PREFIX}/uploads":
            return 200, service.uploads_list()
        if path == f"{API_PREFIX}/sessions":
            return 200, service.sessions(first("upload_id"))

    if method == "POST":
        if path == f"{API_PREFIX}/sample":
            return 200, service.load_sample(release=first("release") or (body or {}).get("release"))
        if path == f"{API_PREFIX}/analyze":
            return 200, service.analyze(body or {})
        if path == f"{API_PREFIX}/feature":
            return 200, service.feature(body or {})
        if path == f"{API_PREFIX}/timeline":
            return 200, service.timeline(body or {})
        if path == f"{API_PREFIX}/search":
            return 200, service.search(body or {})

    return 404, {"detail": f"No route for {method} {path}."}


_DISPOSITION = re.compile(rb'name="([^"]*)"(?:;\s*filename="([^"]*)")?', re.IGNORECASE)


def parse_multipart(content_type: str, body: bytes) -> tuple[list[tuple[str, bytes]], dict[str, str]]:
    """Split a multipart/form-data body into files and plain fields.

    Written out rather than delegated to :mod:`cgi`, which is deprecated and was
    removed in Python 3.13 — a dependency-free fallback server that stops working
    on a new Python is not much of a fallback. This handles the subset a browser
    file upload actually produces.
    """
    match = re.search(r'boundary="?([^";]+)"?', content_type, re.IGNORECASE)
    if not match:
        raise ValueError("multipart body has no boundary.")

    delimiter = b"--" + match.group(1).strip().encode()
    files: list[tuple[str, bytes]] = []
    fields: dict[str, str] = {}

    for part in body.split(delimiter):
        part = part.strip(b"\r\n")
        if not part or part in (b"--", b""):
            continue
        head, _, payload = part.partition(b"\r\n\r\n")
        if not _:
            continue
        disposition = _DISPOSITION.search(head)
        if not disposition:
            continue
        name = disposition.group(1).decode("utf-8", "replace")
        filename = disposition.group(2)
        # The trailing CRLF belongs to the delimiter, not the content.
        payload = payload[:-2] if payload.endswith(b"\r\n") else payload
        if filename:
            files.append((filename.decode("utf-8", "replace"), payload))
        else:
            fields[name] = payload.decode("utf-8", "replace")

    return files, fields


class Handler(BaseHTTPRequestHandler):
    server_version = "nr-copilot-dev"
    service: CopilotService
    cfg: AppConfig

    # -- plumbing ---------------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        log.info("%s %s", self.command, self.path)

    def _send(self, status: int, payload: Any, content_type: str = "application/json") -> None:
        if content_type == "application/json":
            data = json.dumps(payload, default=json_default).encode("utf-8")
        else:
            data = payload.encode("utf-8") if isinstance(payload, str) else payload
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _authorised(self, path: str) -> bool:
        if not self.cfg.server.api_key:
            return True
        if path in ("/health", f"{API_PREFIX}/health", "/"):
            return True
        return self.headers.get("X-API-Key") == self.cfg.server.api_key

    # -- verbs ------------------------------------------------------------
    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send(204, b"", content_type="text/plain")

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if not self._authorised(parsed.path):
            self._send(401, {"detail": "Invalid or missing X-API-Key."})
            return

        if parsed.path in ("/", "/index.html"):
            from nrcopilot.ui.page import render_page  # noqa: PLC0415

            self._send(200, render_page(), content_type="text/html; charset=utf-8")
            return

        self._dispatch("GET", parsed.path, parse_qs(parsed.query), None)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if not self._authorised(parsed.path):
            self._send(401, {"detail": "Invalid or missing X-API-Key."})
            return

        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            self._send(413, {"detail": "Request body too large."})
            return

        content_type = self.headers.get("Content-Type", "")
        query = parse_qs(parsed.query)

        if parsed.path == f"{API_PREFIX}/upload":
            self._handle_upload(content_type, length, query)
            return

        body: Any = None
        if length:
            raw = self.rfile.read(length)
            try:
                body = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                self._send(400, {"detail": "Request body is not valid JSON."})
                return

        self._dispatch("POST", parsed.path, query, body)

    # -- handlers ---------------------------------------------------------
    def _handle_upload(self, content_type: str, length: int,
                       query: dict[str, list[str]]) -> None:
        if not content_type.startswith("multipart/form-data"):
            self._send(400, {"detail": "Upload must be multipart/form-data."})
            return

        raw = self.rfile.read(length) if length else b""
        try:
            files, fields = parse_multipart(content_type, raw)
        except ValueError as exc:
            self._send(400, {"detail": str(exc)})
            return

        def field(name: str) -> str | None:
            values = query.get(name)
            if values:
                return values[0]
            return fields.get(name)

        try:
            self._send(200, self.service.upload(
                files, release=field("release"), vendor=field("vendor")
            ))
        except ServiceError as exc:
            self._send(exc.status, {"detail": exc.message})

    def _dispatch(self, method: str, path: str,
                  query: dict[str, list[str]], body: Any) -> None:
        try:
            status, payload = _route(self.service, method, path, query, body)
        except ServiceError as exc:
            status, payload = exc.status, {"detail": exc.message}
        except Exception as exc:  # noqa: BLE001
            log.exception("unhandled error serving %s %s", method, path)
            status, payload = 500, {"detail": f"Internal error: {exc}"}
        self._send(status, payload)


def serve(cfg: AppConfig | None = None, *, host: str | None = None,
          port: int | None = None) -> None:  # pragma: no cover
    setup_logging()
    cfg = cfg or get_config()
    handler = type("BoundHandler", (Handler,), {
        "service": get_service(cfg), "cfg": cfg,
    })
    address = (host or cfg.server.host, int(port or cfg.server.port))
    server = ThreadingHTTPServer(address, handler)

    print(f"\n  nr-copilot development server")
    print(f"  UI  : http://localhost:{address[1]}/")
    print(f"  API : http://localhost:{address[1]}{API_PREFIX}/")
    print("\n  This is the dependency-free fallback transport. For production "
          "use the\n  FastAPI app: `uvicorn nrcopilot.api.app:app_instance`.\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  stopping\n")
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:  # pragma: no cover
    parser = argparse.ArgumentParser(prog="nrcopilot.api.devserver", description=__doc__)
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)
    serve(host=args.host, port=args.port)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
