"""A password-gated browser preview using the same pairing and review API."""

import os
from pathlib import Path
import secrets
import time

from fastapi import Request
from fastapi.staticfiles import StaticFiles
from sqlalchemy import create_engine

from sync_service.app import configured_origins, create_app
from sync_service.store import StoreError


def create_browser_app(engine, access_key: str, *, now=time.time, allowed_origins=()):
    if not 32 <= len(access_key) <= 256:
        raise ValueError("LINGUASPARK_BROWSER_ACCESS_KEY must contain 32–256 characters")
    expected = access_key.encode("utf-8")

    def resolve_key(code: str) -> str:
        if not secrets.compare_digest(code.encode("utf-8"), expected):
            raise StoreError(401, "网页访问密钥不正确")
        return "browser-preview"

    app = create_app(engine, resolve_key, now=now, allowed_origins=allowed_origins)

    @app.middleware("http")
    async def response_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        return response

    app.mount("/", StaticFiles(directory=Path(__file__).with_name("browser_assets"), html=True))
    return app


def create_deployed_browser_app():
    url = os.environ["LINGUASPARK_DATABASE_URL"]
    if not url.startswith("postgresql+psycopg://"):
        raise ValueError("LINGUASPARK_DATABASE_URL must use postgresql+psycopg")
    return create_browser_app(
        create_engine(url, pool_pre_ping=True), os.environ["LINGUASPARK_BROWSER_ACCESS_KEY"],
        allowed_origins=configured_origins(),
    )
