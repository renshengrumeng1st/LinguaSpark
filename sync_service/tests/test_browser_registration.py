"""The browser grants do not grant desktop or account-management privileges."""

from concurrent.futures import ThreadPoolExecutor
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, func, select

from sync_service.app import create_app
from sync_service.browser import COOKIE, create_browser_app
from sync_service.store import ReviewStore, accounts, metadata, pairs, token_hash


@pytest.fixture
def engine(tmp_path):
    database = create_engine(f"sqlite:///{tmp_path / 'links.sqlite3'}")
    metadata.create_all(database)
    try:
        yield database
    finally:
        database.dispose()


@pytest.fixture
def app(engine):
    return create_browser_app(engine)


def browser(app):
    return TestClient(app, base_url="https://review.example", headers={"X-LinguaSpark": "web"})


def auth(value):
    return {"Authorization": "Bearer " + value}


def create_link(pc, installation, token=None):
    return pc.post("/v1/pairs", headers={
        "X-LinguaSpark-Link": "1", **(auth(token) if token else {}),
    }, json={"installation_id": installation})


def scan(phone, link):
    return phone.post("/v1/web-scan", json={"ticket": link["ticket"]})


def enter(phone, link):
    response = scan(phone, link).raise_for_status()
    cookie = response.headers["set-cookie"].lower()
    for flag in ("httponly", "secure", "samesite=strict", "max-age="):
        assert flag in cookie
    assert response.headers["cache-control"] == "no-store"
    assert list(response.json()) == ["session_id"]
    phone.headers["X-LinguaSpark-Session"] = response.json()["session_id"]


def test_scan_sync_rate_rescan_and_revoke(app, engine):
    installation = str(uuid4())
    with TestClient(app) as pc, browser(app) as phone, browser(app) as visitor:
        link = create_link(pc, installation).raise_for_status().json()
        assert link["mode"] == "web" and link["expires_in"] == 120
        desktop = auth(link["secret"])
        assert not pc.post("/v1/desktop/web-status", headers=desktop).json()["claimed"]
        enter(phone, link)
        assert scan(visitor, link).status_code == 410
        assert create_link(pc, installation).status_code == 409
        assert create_link(pc, installation, "wrong-" * 6).status_code == 401
        assert pc.post("/v1/desktop/web-status", headers=desktop).json()["claimed"]
        operation = {
            "kind": "put", "instance_id": str(uuid4()), "round_id": str(uuid4()), "event_id": str(uuid4()),
            "card": {"word": "redwood", "meanings": [], "explanation": "", "sentence": "", "translation": ""},
            "schedule": {"due_at": 1000, "interval_days": 0, "streak": 0, "lapses": 0, "last_reviewed_at": None},
        }
        pc.post("/v1/sync", headers=desktop, json={"operations": [operation], "cursor": 0}).raise_for_status()
        del phone.headers["X-LinguaSpark-Session"]
        assert phone.get("/v1/due").status_code == 401
        sid = phone.get("/v1/web-session").json()["session_id"]
        phone.headers["X-LinguaSpark-Session"] = sid
        assert phone.get("/v1/due").json()["cards"][0]["front"] == "redwood"
        other = create_link(pc, installation, link["secret"]).raise_for_status().json()
        enter(visitor, other)
        assert visitor.get("/v1/due").json()["total"] == 1
        assert visitor.post("/v1/reviews", json={
            "instance_id": operation["instance_id"], "round_id": operation["round_id"], "rating": "good",
        }).json()["applied"]
        assert phone.get("/v1/due").json()["total"] == 0
        outstanding = create_link(pc, installation, link["secret"]).raise_for_status().json()
        pc.post("/v1/desktop/web-revoke", headers=desktop).raise_for_status()
        assert scan(visitor, outstanding).status_code == 410
        assert phone.get("/v1/due").status_code == visitor.get("/v1/due").status_code == 401
        assert pc.post("/v1/sync", headers=desktop, json={"operations": [], "cursor": 0}).status_code == 200
        with engine.connect() as db:
            assert db.scalar(select(func.count()).select_from(accounts)) == 1


def test_expiry_cancel_and_late_desktop_reconnect(engine):
    now = 1000
    app = create_browser_app(engine, now=lambda: now)
    with TestClient(app) as pc, browser(app) as phone:
        installation = str(uuid4())
        expired = create_link(pc, installation).json()
        now += expired["expires_in"]
        assert scan(phone, expired).status_code == 410
        unused = create_link(pc, installation).json()
        result = pc.post("/v1/desktop/web-cancel", headers=auth(unused["secret"])).raise_for_status()
        assert not result.json()["claimed"]
        assert scan(phone, unused).status_code == 410
        active = create_link(pc, installation).json()
        enter(phone, active)
        now += 200
        assert pc.post("/v1/desktop/web-status", headers=auth(active["secret"])).json()["claimed"]
        assert scan(phone, active).status_code == 410
        assert phone.get("/v1/due").status_code == 200


def test_cookie_limited_to_reviews_and_logout(app):
    with TestClient(app) as pc, browser(app) as phone:
        link = create_link(pc, str(uuid4())).json()
        assert scan(pc, link).status_code == 403
        assert phone.post("/v1/web-scan", json={"ticket": link["ticket"]},
                          headers={"Origin": "https://unrelated.example"}).status_code == 403
        enter(phone, link)
        cookie = phone.cookies[COOKIE]
        assert phone.get("/v1/due", headers=auth(cookie)).status_code == 401
        assert phone.post("/v1/sync", headers=auth(cookie), json={"operations": [], "cursor": 0}).status_code == 401
        assert phone.post("/v1/desktop/web-revoke", headers=auth(cookie)).status_code == 401
        assert phone.get("/v1/due", headers={"X-LinguaSpark-Session": str(uuid4())}).status_code == 401
        assert phone.get("/v1/due", headers={"X-LinguaSpark": ""}).status_code == 403
        assert phone.post("/v1/web-logout").status_code == 204
        assert COOKIE not in phone.cookies
        assert phone.get("/v1/due").status_code == 401


def test_only_one_browser_can_redeem_a_ticket(app):
    with TestClient(app) as pc:
        link = create_link(pc, str(uuid4())).json()

    def try_scan(_):
        with browser(app) as phone:
            return scan(phone, link).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(try_scan, range(2))) == [200, 410]


def test_web_has_no_account_login_or_manual_pairing(app, engine):
    with TestClient(app) as pc:
        for path in ("login", "logout", "pairs/inspect", "pairs/claim", "pairs/status",
                     "pairs/finish", "desktop/restore"):
            assert pc.post("/v1/" + path, json={}).status_code in (404, 405), path
        assert pc.get("/v1/sessions").status_code in (404, 405)
        assert pc.delete("/v1/sessions/" + str(uuid4())).status_code in (404, 405)
        assert pc.delete("/v1/desktop").status_code in (404, 405)
        body = {"installation_id": str(uuid4())}
        outdated = pc.post("/v1/pairs", json=body)
        assert outdated.status_code == 400 and "升级" in outdated.json()["detail"]
        for headers in ({}, {"X-LinguaSpark-Link": "1"}):
            restore = pc.post("/v1/pairs", json=dict(body, mode="restore"), headers=headers)
            assert restore.status_code == 400 and "不支持换机" in restore.json()["detail"]
    with engine.connect() as db:
        assert db.scalar(select(func.count()).select_from(pairs)) == 0


def test_old_desktop_keeps_deck_but_legacy_bearer_no_longer_grants_access(app, engine):
    profile, installation, secret = str(uuid4()), str(uuid4()), str(uuid4())
    with engine.begin() as db:
        db.execute(accounts.insert().values(
            id=profile, openid="browser-preview", installation_id=installation,
            desktop_token_hash=token_hash(secret), sequence=0,
        ))
        old_session = ReviewStore(db, int(time.time())).login("browser-preview")
    with TestClient(app) as pc, browser(app) as phone:
        operation = {
            "kind": "put", "instance_id": str(uuid4()), "round_id": str(uuid4()), "event_id": str(uuid4()),
            "card": {"word": "preview", "meanings": [], "explanation": "", "sentence": "", "translation": ""},
            "schedule": {"due_at": 1000, "interval_days": 0, "streak": 0, "lapses": 0, "last_reviewed_at": None},
        }
        pc.post("/v1/sync", headers=auth(secret), json={"operations": [operation], "cursor": 0}).raise_for_status()
        assert phone.get("/v1/due", headers=auth(old_session)).status_code == 401
        assert phone.post("/v1/reviews", headers=auth(old_session), json={
            "instance_id": operation["instance_id"], "round_id": operation["round_id"], "rating": "good",
        }).status_code == 401
        assert create_link(pc, installation).status_code == 409
        link = create_link(pc, installation, secret).raise_for_status().json()
        enter(phone, link)
        status = pc.post("/v1/desktop/web-status", headers=auth(link["secret"])).raise_for_status().json()
        assert status["profile_id"] == profile
        assert phone.get("/v1/due").json()["cards"][0]["front"] == "preview"
        pc.post("/v1/desktop/web-revoke", headers=auth(secret)).raise_for_status()
        assert phone.get("/v1/due").status_code == 401
        enter(phone, create_link(pc, installation, secret).raise_for_status().json())
        assert phone.get("/v1/due").json()["cards"][0]["front"] == "preview"


def test_wechat_pairing_is_not_a_scan_grant(app, engine):
    with TestClient(create_app(engine, lambda _: "wechat-test")) as mini:
        pair = create_link(mini, str(uuid4())).raise_for_status().json()
        assert "ticket" not in pair
        assert mini.get("/v1/web-session").status_code == 404
    with browser(app) as phone:
        assert scan(phone, {"ticket": pair["code"]}).status_code == 422
