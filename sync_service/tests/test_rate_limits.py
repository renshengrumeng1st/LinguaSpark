from concurrent.futures import ThreadPoolExecutor
import os

from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select

from sync_service.app import create_app
from sync_service.rate_limits import enforce_rate_limit, rate_limit_buckets
from sync_service.store import StoreError, metadata


@pytest.fixture
def engines(tmp_path):
    url = os.getenv("LINGUASPARK_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'limits.sqlite3'}")
    first, second = create_engine(url), create_engine(url)
    metadata.create_all(first)
    try:
        yield first, second
    finally:
        first.dispose()
        second.dispose()


def request_from(host, *, port=10000, forwarded_for="203.0.113.30"):
    return Request({
        "type": "http",
        "client": (host, port),
        "headers": [(b"x-forwarded-for", forwarded_for.encode("ascii"))],
    })


def test_limit_uses_actual_source_and_resets_at_window_boundary(engines):
    first, _ = engines
    host = "198.51.100.40"
    for attempt in range(20):
        request = request_from(host, port=10000 + attempt, forwarded_for=f"203.0.113.{attempt + 30}")
        enforce_rate_limit(first, request, "login", 63)

    with pytest.raises(HTTPException) as rejected:
        enforce_rate_limit(first, request_from(host, forwarded_for="203.0.113.99"), "login", 63)
    assert rejected.value.status_code == 429
    assert rejected.value.headers == {"Retry-After": "57"}

    enforce_rate_limit(first, request_from("198.51.100.41"), "login", 63)
    enforce_rate_limit(first, request_from(host), "pair_create", 63)
    enforce_rate_limit(first, request_from(host), "login", 120)

    with first.connect() as db:
        assert db.execute(
            select(rate_limit_buckets).where(rate_limit_buckets.c.expires_at == 120),
        ).first() is None


def test_concurrent_attempts_share_the_same_database_allowance(engines):
    first, second = engines

    def try_login(attempt):
        try:
            enforce_rate_limit((first, second)[attempt % 2], request_from("198.51.100.42"), "login", 183)
            return 200
        except HTTPException as error:
            return error.status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(try_login, range(36)))

    assert statuses.count(200) == 20
    assert statuses.count(429) == 16


def test_two_desktops_can_check_pairing_status_at_the_normal_polling_rate(engines):
    first, _ = engines
    for attempt in range(80):
        enforce_rate_limit(first, request_from("198.51.100.43", port=10000 + attempt % 2),
                           "pair_status", 240 + attempt // 2 * 3 // 2)

def test_failed_login_still_consumes_allowance_through_the_api(engines):
    first, _ = engines
    clock = [304]

    def reject_code(_code):
        raise StoreError(401, "The test identity was not accepted")

    with TestClient(create_app(first, reject_code, now=lambda: clock[0]),
                    client=("198.51.100.44", 10000)) as api:
        for _ in range(20):
            assert api.post("/v1/login", json={"code": "test-rejected-code"}).status_code == 401
        limited = api.post("/v1/login", json={"code": "test-rejected-code"})
        assert limited.status_code == 429
        assert limited.headers["retry-after"] == "56"
        clock[0] = 360
        assert api.post("/v1/login", json={"code": "test-rejected-code"}).status_code == 401
