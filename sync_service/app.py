"""FastAPI entry point for account sign-in, pairing and review synchronization."""

import logging
import os
import time
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from sync_service.protocol import (
    AddressProof, Claim, Exchange, FinishPair, Login, Pair, PairCode, Rating, Restore, SessionList,
)
from sync_service.rate_limits import enforce_rate_limit
from sync_service.store import ReviewStore, StoreError


def configured_origins() -> tuple[str, ...]:
    return tuple(value.strip() for value in os.getenv("LINGUASPARK_SYNC_ORIGINS", "").split(",") if value.strip())


def create_app(engine, resolve_wechat_code=None, *, now=time.time, allowed_origins=()) -> FastAPI:
    origins = frozenset(allowed_origins)
    app = FastAPI(title="LinguaSpark 复习同步", docs_url=None, redoc_url=None, openapi_url=None)
    bearer = HTTPBearer(auto_error=False)

    def token(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> str:
        if not credentials or not 20 <= len(credentials.credentials) <= 128:
            raise HTTPException(401, "请先登录或绑定设备")
        return credentials.credentials

    def limits(group):
        def check(request: Request):
            enforce_rate_limit(engine, request, group, int(now()))

        return [Depends(check)]

    @app.exception_handler(StoreError)
    async def store_error(_request: Request, exc: StoreError):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status)

    @app.get("/health")
    def health():
        with engine.connect() as db:
            db.execute(text("SELECT 1 FROM review_accounts LIMIT 1"))
        return {"status": "ok"}

    @app.post("/v1/login", dependencies=limits("login"))
    def login(message: Login):
        if resolve_wechat_code is None:
            with engine.begin() as db:
                return {"token": ReviewStore(db, int(now())).login_web(message.code)}

        openid = resolve_wechat_code(message.code)
        with engine.begin() as db:
            return {"token": ReviewStore(db, int(now())).login(openid)}

    @app.post("/v1/logout", status_code=204)
    def logout(credential: str = Depends(token)):
        with engine.begin() as db:
            ReviewStore(db, int(now())).logout(credential)
        return Response(status_code=204)

    @app.get("/v1/sessions", response_model=SessionList)
    def list_sessions(credential: str = Depends(token)):
        with engine.begin() as db:
            return {"sessions": ReviewStore(db, int(now())).list_sessions(credential)}

    @app.delete("/v1/sessions/{session_id}", status_code=204)
    def revoke_session(session_id: UUID, credential: str = Depends(token)):
        with engine.begin() as db:
            ReviewStore(db, int(now())).revoke_session(credential, str(session_id))
        return Response(status_code=204)

    @app.post("/v1/pairs", dependencies=limits("pair_create"))
    def pair(message: Pair):
        with engine.begin() as db:
            return ReviewStore(db, int(now())).start_pair(str(message.installation_id), message.mode)

    @app.post("/v1/pairs/inspect", dependencies=limits("pair_claim"))
    def inspect_pair(message: PairCode, credential: str = Depends(token)):
        with engine.begin() as db:
            store = ReviewStore(db, int(now()))
            return store.inspect_pair(store.phone(credential), message.code)

    @app.post("/v1/pairs/claim", dependencies=limits("pair_claim"))
    def claim(message: Claim, credential: str = Depends(token)):
        with engine.begin() as db:
            store = ReviewStore(db, int(now()))
            return store.claim(credential, message.code, message.confirm_replace)

    @app.post("/v1/pairs/status", dependencies=limits("pair_status"))
    def pair_status(credential: str = Depends(token)):
        with engine.begin() as db:
            return ReviewStore(db, int(now())).pair_status(credential)

    @app.post("/v1/pairs/finish", dependencies=limits("pair_finish"))
    def finish(message: FinishPair, credential: str = Depends(token)):
        try:
            with engine.begin() as db:
                profile = str(message.expected_profile_id) if message.expected_profile_id else None
                return {"profile_id": ReviewStore(db, int(now())).finish_pair(
                    credential, message.verification_code, profile
                )}
        except IntegrityError as exc:
            raise StoreError(409, "此桌面词库已经关联到微信账户") from exc

    @app.delete("/v1/desktop", status_code=204)
    def revoke(credential: str = Depends(token)):
        with engine.begin() as db:
            store = ReviewStore(db, int(now()))
            store.revoke_desktop(credential)
        return Response(status_code=204)

    @app.post("/v1/desktop/address-proof", dependencies=limits("address_proof"))
    def address_proof(message: AddressProof):
        if message.origin not in origins:
            raise StoreError(403, "服务未授权此同步地址")
        with engine.begin() as db:
            return {"proof": ReviewStore(db, int(now())).address_proof(
                str(message.profile_id), str(message.installation_id), message.origin, message.nonce
            )}

    @app.post("/v1/desktop/restore")
    def restore(message: Restore, credential: str = Depends(token)):
        with engine.begin() as db:
            store = ReviewStore(db, int(now()))
            return store.restore(store.desktop(credential), str(message.after) if message.after else None)

    @app.post("/v1/sync")
    def sync(message: Exchange, credential: str = Depends(token)):
        with engine.begin() as db:
            store = ReviewStore(db, int(now()))
            return store.exchange(store.desktop(credential),
                                  [op.model_dump(mode="json") for op in message.operations],
                                  message.cursor)

    @app.get("/v1/due")
    def due(credential: str = Depends(token)):
        with engine.begin() as db:
            store = ReviewStore(db, int(now()))
            return store.due(store.phone(credential))

    @app.post("/v1/reviews")
    def review(message: Rating, credential: str = Depends(token)):
        with engine.begin() as db:
            store = ReviewStore(db, int(now()))
            account, _ = store.lock_phone(credential)
            operation = f"linguaspark:{message.instance_id}:{message.round_id}:{message.rating.value}"
            event_id = str(uuid5(NAMESPACE_URL, operation))
            return store.apply(account["id"], dict(kind="review", event_id=event_id, **message.model_dump(mode="json")))

    return app


def create_production_app() -> FastAPI:
    url = os.environ["LINGUASPARK_DATABASE_URL"]
    if not url.startswith("postgresql+psycopg://"):
        raise ValueError("LINGUASPARK_DATABASE_URL must use postgresql+psycopg")
    app_id = os.environ["LINGUASPARK_WECHAT_APP_ID"]
    secret = os.environ["LINGUASPARK_WECHAT_APP_SECRET"]
    # WeChat's exchange endpoint requires the app secret in the query string.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    def resolve(code: str) -> str:
        try:
            response = httpx.get("https://api.weixin.qq.com/sns/jscode2session",
                                 params={"appid": app_id, "secret": secret, "js_code": code,
                                         "grant_type": "authorization_code"}, timeout=8)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            raise StoreError(502, "暂时无法连接微信登录服务") from None
        openid = payload.get("openid") if isinstance(payload, dict) else None
        if not isinstance(openid, str) or not 1 <= len(openid) <= 128:
            raise StoreError(401, "微信登录未成功，请重试")
        return openid

    return create_app(create_engine(url, pool_pre_ping=True), resolve, allowed_origins=configured_origins())
