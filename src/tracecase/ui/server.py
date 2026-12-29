"""FastAPI server application and lifecycle management for Tracecase Studio."""

from __future__ import annotations

import hmac
import logging
import os
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from tracecase import __version__
from tracecase.ui.api import router as api_router
from tracecase.ui.executor import orchestrator

logger = logging.getLogger("tracecase.ui.server")
STATIC_DIR = Path(__file__).parent / "static"
ASSETS_DIR = STATIC_DIR / "assets"


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await orchestrator.shutdown()


def create_app() -> FastAPI:
    """Create and configure the FastAPI web application."""
    app = FastAPI(
        title="Tracecase Studio",
        description="Autonomous Web QA Studio for recording, replaying, and inspecting browser tests.",
        version=__version__,
        lifespan=lifespan,
    )

    # Scoped CORS origins (defaults to local Studio / Vite dev origins; override via TRACECASE_ALLOWED_ORIGINS)
    raw_origins = os.getenv("TRACECASE_ALLOWED_ORIGINS", "")
    if raw_origins.strip():
        allowed_origins = [o.strip() for o in raw_origins.split(",") if o.strip()]
    else:
        allowed_origins = [
            "http://127.0.0.1:8000",
            "http://localhost:8000",
            "http://127.0.0.1:5173",
            "http://localhost:5173",
        ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Optional Bearer / X-Tracecase-Token auth guard for shared internal QA deployments
    configured_token = os.getenv("TRACECASE_API_TOKEN", "").strip()
    if configured_token:
        @app.middleware("http")
        async def _api_token_guard(request: Request, call_next):
            path = request.url.path
            if path.startswith("/api/") and request.method != "OPTIONS":
                auth_header = request.headers.get("Authorization", "")
                bearer = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
                header_tok = request.headers.get("X-Tracecase-Token", "").strip()
                query_tok = request.query_params.get("token", "").strip()
                supplied = bearer or header_tok or query_tok
                if not supplied or not hmac.compare_digest(supplied, configured_token):
                    return JSONResponse(
                        status_code=401,
                        content={"detail": "Unauthorized: valid TRACECASE_API_TOKEN required."},
                    )
            return await call_next(request)

    # Mount API routes
    app.include_router(api_router)

    # Mount static assets if assets directory exists
    if ASSETS_DIR.exists():
        app.mount("/assets", StaticFiles(directory=str(ASSETS_DIR)), name="assets")

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def _serve_index() -> HTMLResponse:
        index_file = STATIC_DIR / "index.html"
        if index_file.exists():
            return HTMLResponse(content=index_file.read_text(encoding="utf-8"))
        return HTMLResponse("<h2>Tracecase Studio is running. Static UI not found.</h2>")

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        return _serve_index()

    # SPA catch-all for client-side routing (React Router)
    @app.get("/{full_path:path}", response_class=HTMLResponse)
    async def catch_all(request: Request, full_path: str) -> HTMLResponse:
        # Don't intercept API or static routes
        if full_path.startswith(("api/", "assets/", "static/")):
            return HTMLResponse(status_code=404, content="Not Found")
        return _serve_index()

    return app


def start_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    open_browser: bool = True,
    log_level: str = "info",
) -> None:
    """Launch the uvicorn web server."""
    if host not in ("127.0.0.1", "localhost", "::1") and not os.getenv("TRACECASE_API_TOKEN", "").strip():
        logger.warning(
            "Tracecase Studio is binding to non-loopback host '%s' without TRACECASE_API_TOKEN set. "
            "Set TRACECASE_API_TOKEN before exposing Studio to a shared internal QA network.",
            host,
        )
    app = create_app()

    if open_browser:
        url = f"http://{host}:{port}"
        import threading
        import time

        def _open() -> None:
            time.sleep(1.2)
            webbrowser.open(url)

        threading.Thread(target=_open, daemon=True).start()

    uvicorn.run(app, host=host, port=port, log_level=log_level)
