"""Browser review surface authorized by one-use desktop links."""

import os
from pathlib import Path
import time

from fastapi import Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import Field
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from sync_service.app import configured_origins, create_app
from sync_service.protocol import Message
from sync_service.rate_limits import enforce_rate_limit
from sync_service.store import ReviewStore, StoreError


COOKIE = "ls_review_phone"


class Scan(Message):
    ticket: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


def _browser(request: Request):
    origin = request.headers.get("origin")
    if (request.headers.get("X-LinguaSpark") != "web"
            or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
            or (origin and origin != f"{request.url.scheme}://{request.headers.get('host')}")):
        raise HTTPException(403, "请从当前网页操作")


def _desktop(credentials: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False))):
    if credentials is None or credentials.credentials.startswith("scan."):
        raise HTTPException(401, "请从电脑端操作")
    return credentials.credentials


def _set_cookie(request, response, value):
    # Omit Path so browsers scope the cookie to the public /<prefix>/v1 directory,
    # even when Caddy strips the prefix before forwarding.
    loopback = request.url.hostname in ("localhost", "127.0.0.1", "::1")
    response.set_cookie(COOKIE, value, max_age=30 * 86400 if value else 0, path=None,
                        secure=not loopback or request.url.scheme == "https", httponly=True, samesite="strict")


def create_browser_app(engine, *, now=time.time, allowed_origins=()):
    def access(request: Request):
        value = request.cookies.get(COOKIE, "")
        if not value:
            raise HTTPException(401, "请重新扫描电脑上的二维码")
        _browser(request)
        with engine.connect() as db:
            sid = ReviewStore(db, int(now())).scan_session_id(value)
        if sid != request.headers.get("X-LinguaSpark-Session"):
            raise HTTPException(401, "手机授权已变化，请刷新页面。")
        return value

    app = create_app(engine, now=now, allowed_origins=allowed_origins, browser_access=access)

    def limits(group):
        def check(request: Request):
            enforce_rate_limit(engine, request, group, int(now()))
        return [Depends(check)]

    @app.post("/v1/web-scan", dependencies=[Depends(_browser), *limits("pair_claim")])
    def scan(message: Scan, request: Request, response: Response):
        try:
            with engine.begin() as db:
                store = ReviewStore(db, int(now()))
                old = request.cookies.get(COOKIE)
                if old and old.startswith("scan."):
                    store.logout(old)
                value = store.redeem_web_link(message.ticket)
                sid = store.scan_session_id(value)
        except IntegrityError as exc:
            raise StoreError(410, "二维码已使用或绑定已变更，请重新生成。") from exc
        _set_cookie(request, response, value)
        return {"session_id": sid}

    @app.get("/v1/web-session", dependencies=[Depends(_browser)])
    def session(request: Request):
        try:
            with engine.connect() as db:
                sid = ReviewStore(db, int(now())).scan_session_id(request.cookies.get(COOKIE, ""))
        except StoreError:
            sid = None
        return {"session_id": sid}

    @app.post("/v1/web-logout", status_code=204)
    def logout(request: Request, response: Response, value: str = Depends(access)):
        with engine.begin() as db:
            ReviewStore(db, int(now())).logout(value)
        _set_cookie(request, response, "")

    @app.post("/v1/desktop/web-status", dependencies=limits("pair_status"))
    def link_status(secret: str = Depends(_desktop)):
        with engine.connect() as db:
            return ReviewStore(db, int(now())).web_link_status(secret)

    @app.post("/v1/desktop/web-cancel", dependencies=limits("pair_finish"))
    def cancel(secret: str = Depends(_desktop)):
        with engine.begin() as db:
            return ReviewStore(db, int(now())).web_link_status(secret, cancel=True)

    @app.post("/v1/desktop/web-revoke", dependencies=limits("pair_finish"))
    def revoke(secret: str = Depends(_desktop)):
        with engine.begin() as db:
            ReviewStore(db, int(now())).revoke_web_access(secret)
        return {"revoked": True}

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
        create_engine(url, pool_pre_ping=True),
        allowed_origins=configured_origins(),
    )
