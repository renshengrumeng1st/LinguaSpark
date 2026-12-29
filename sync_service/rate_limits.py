"""Database-backed request limits for login and pairing."""

from hashlib import sha256

from fastapi import HTTPException, Request
from sqlalchemy import BigInteger, Column, Integer, String, Table
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from sync_service.store import metadata


WINDOW_SECONDS = 60
ATTEMPTS_PER_WINDOW = {
    "login": 20,
    "pair_create": 30,
    "pair_claim": 60,
    # A waiting desktop can poll every 1.5 seconds. Allow several behind a shared address.
    "pair_status": 600,
    "pair_finish": 40,
    "address_proof": 40,
}

rate_limit_buckets = Table(
    "review_rate_limit_buckets", metadata,
    Column("bucket_key", String(64), primary_key=True),
    Column("expires_at", BigInteger, primary_key=True, index=True),
    Column("request_count", Integer, nullable=False),
)


def enforce_rate_limit(engine, request: Request, group: str, timestamp: int) -> None:
    allowance = ATTEMPTS_PER_WINDOW[group]
    # Uvicorn resolves the peer after applying its trusted-proxy settings.
    peer = request.client.host if request.client else "unknown"
    key = sha256(f"{group}\0{peer}".encode("utf-8")).hexdigest()
    expires_at = (timestamp // WINDOW_SECONDS + 1) * WINDOW_SECONDS

    # Commit independently so a failed authentication or pairing still consumes an attempt.
    with engine.begin() as db:
        db.execute(rate_limit_buckets.delete().where(rate_limit_buckets.c.expires_at <= timestamp))
        insert = sqlite_insert if db.dialect.name == "sqlite" else pg_insert
        consume = insert(rate_limit_buckets).values(
            bucket_key=key, expires_at=expires_at, request_count=1,
        ).on_conflict_do_update(
            index_elements=[rate_limit_buckets.c.bucket_key, rate_limit_buckets.c.expires_at],
            set_={"request_count": rate_limit_buckets.c.request_count + 1},
            where=rate_limit_buckets.c.request_count < allowance,
        ).returning(rate_limit_buckets.c.request_count)
        accepted = db.scalar(consume)

    if accepted is None:
        raise HTTPException(
            429, "请求过于频繁，请稍后重试。",
            headers={"Retry-After": str(expires_at - timestamp)},
        )
