"""FastAPI application — the production transport.

Every route is a thin adapter over :mod:`nrcopilot.api.service`, which holds the
actual behaviour. Nothing here decides anything; it converts HTTP to a dict,
calls the service, and converts the answer back.

Import is deliberately tolerant: if FastAPI is not installed the module still
imports and ``create_app`` raises a message telling you what to do about it,
rather than exploding at import time and taking unrelated tooling with it.
"""

from __future__ import annotations

from typing import Any

from nrcopilot.api.service import CopilotService, ServiceError, get_service
from nrcopilot.common.config import AppConfig, get_config
from nrcopilot.common.logging import get_logger, setup_logging

log = get_logger(__name__)

try:  # pragma: no cover - depends on the environment
    from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import HTMLResponse, JSONResponse

    FASTAPI_AVAILABLE = True
except ImportError:  # pragma: no cover
    FASTAPI_AVAILABLE = False


API_PREFIX = "/api/v1"


def create_app(cfg: AppConfig | None = None) -> Any:
    """Build the FastAPI application."""
    if not FASTAPI_AVAILABLE:  # pragma: no cover
        raise RuntimeError(
            "FastAPI is not installed. Install the runtime dependencies with "
            "`pip install -r requirements.txt`, or run the dependency-free "
            "development server instead: `python -m nrcopilot.api.devserver`."
        )

    setup_logging()
    cfg = cfg or get_config()
    service = get_service(cfg)

    app = FastAPI(
        title="nr-copilot",
        version="1.0.0",
        description=(
            "5G NR AI troubleshooting copilot. Parses multi-vendor gNB and UE "
            "logs into a common event model, diagnoses failures with a telecom "
            "rule engine and cross-layer correlation, and grounds every answer "
            "in release-aware 3GPP specification text."
        ),
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.server.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # -- auth ------------------------------------------------------------
    def require_key(x_api_key: str | None = Header(default=None)) -> None:
        """Optional shared-secret gate.

        Off by default so the tool runs with no setup; when ``server.api_key``
        is configured every route requires it. Logs contain topology and
        subscriber identifiers, so an operator deploying this anywhere shared
        needs a way to close it.
        """
        if cfg.server.api_key and x_api_key != cfg.server.api_key:
            raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key.")

    guard = [Depends(require_key)]

    # -- error translation -----------------------------------------------
    @app.exception_handler(ServiceError)
    async def _service_error(_request: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"detail": exc.message})

    # -- metadata ---------------------------------------------------------
    @app.get("/health", tags=["meta"])
    @app.get(f"{API_PREFIX}/health", tags=["meta"])
    async def health() -> dict[str, Any]:
        return service.health()

    @app.get(f"{API_PREFIX}/releases", tags=["meta"], dependencies=guard)
    async def releases() -> dict[str, Any]:
        return service.releases()

    @app.get(f"{API_PREFIX}/capabilities", tags=["meta"], dependencies=guard)
    async def capabilities() -> dict[str, Any]:
        return service.capabilities()

    @app.get(f"{API_PREFIX}/rules", tags=["meta"], dependencies=guard)
    async def rules(release: str | None = None) -> dict[str, Any]:
        return service.rules(release)

    @app.get(f"{API_PREFIX}/metrics", tags=["meta"], dependencies=guard)
    async def metrics() -> dict[str, Any]:
        return service.metrics()

    # -- ingestion --------------------------------------------------------
    @app.post(f"{API_PREFIX}/upload", tags=["ingestion"], dependencies=guard)
    async def upload(
        files: list[UploadFile] = File(...),
        release: str | None = None,
        vendor: str | None = None,
    ) -> dict[str, Any]:
        payload = [(f.filename or "upload.log", await f.read()) for f in files]
        return service.upload(payload, release=release, vendor=vendor)

    @app.post(f"{API_PREFIX}/sample", tags=["ingestion"], dependencies=guard)
    async def sample(release: str | None = None) -> dict[str, Any]:
        return service.load_sample(release=release)

    @app.get(f"{API_PREFIX}/uploads", tags=["ingestion"], dependencies=guard)
    async def uploads() -> dict[str, Any]:
        return service.uploads_list()

    @app.get(f"{API_PREFIX}/sessions", tags=["ingestion"], dependencies=guard)
    async def sessions(upload_id: str | None = None) -> dict[str, Any]:
        return service.sessions(upload_id)

    # -- analysis ---------------------------------------------------------
    @app.post(f"{API_PREFIX}/analyze", tags=["analysis"], dependencies=guard)
    async def analyze(body: dict[str, Any]) -> dict[str, Any]:
        return service.analyze(body)

    @app.post(f"{API_PREFIX}/feature", tags=["analysis"], dependencies=guard)
    async def feature(body: dict[str, Any]) -> dict[str, Any]:
        return service.feature(body)

    @app.post(f"{API_PREFIX}/timeline", tags=["analysis"], dependencies=guard)
    async def timeline(body: dict[str, Any]) -> dict[str, Any]:
        return service.timeline(body)

    @app.post(f"{API_PREFIX}/search", tags=["analysis"], dependencies=guard)
    async def search(body: dict[str, Any]) -> dict[str, Any]:
        return service.search(body)

    # -- UI ---------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def index() -> str:
        from nrcopilot.ui.page import render_page  # noqa: PLC0415

        return render_page()

    log.info(
        "application ready",
        extra={"routes": len(app.routes), "auth": bool(cfg.server.api_key)},
    )
    return app


def main() -> int:  # pragma: no cover
    """``python -m nrcopilot.api.app`` — run with uvicorn."""
    import uvicorn

    cfg = get_config()
    uvicorn.run(
        "nrcopilot.api.app:app_instance",
        host=cfg.server.host,
        port=cfg.server.port,
        factory=False,
        log_level=cfg.logging.level.lower(),
    )
    return 0


# Module-level instance so `uvicorn nrcopilot.api.app:app_instance` works.
app_instance = create_app() if FASTAPI_AVAILABLE else None

if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
