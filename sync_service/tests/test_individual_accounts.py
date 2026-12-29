from concurrent.futures import ThreadPoolExecutor
import os
from threading import Event
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine

from sync_service.app import create_app
from sync_service.store import ReviewStore, metadata


@pytest.fixture
def engine(tmp_path):
    url = os.getenv("LINGUASPARK_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'accounts.sqlite3'}")
    db = create_engine(url)
    metadata.create_all(db)
    try:
        yield db
    finally:
        db.dispose()


def auth(api, code):
    value = api.post("/v1/login", json={"code": code}).raise_for_status().json()["token"]
    return {"Authorization": f"Bearer {value}"}


def attach_word(api, phone, word):
    pair = api.post("/v1/pairs", json={"installation_id": str(uuid4())}).raise_for_status().json()
    result = api.post("/v1/pairs/claim", json={"code": pair["code"]}, headers=phone).raise_for_status()
    desktop = {"Authorization": f"Bearer {pair['secret']}"}
    api.post(
        "/v1/pairs/finish", json={"verification_code": result.json()["verification_code"]}, headers=desktop,
    ).raise_for_status()
    operation = {
        "kind": "put", "round_id": str(uuid4()), "event_id": str(uuid4()), "instance_id": str(uuid4()),
        "card": {"word": word, "meanings": [], "explanation": "", "sentence": "", "translation": ""},
        "schedule": {"due_at": 900, "interval_days": 0, "streak": 0, "lapses": 0, "last_reviewed_at": None},
    }
    api.post("/v1/sync", json={"cursor": 0, "operations": [operation]}, headers=desktop).raise_for_status()
    return desktop


def test_wechat_users_have_independent_review_decks(engine):
    with TestClient(create_app(engine, lambda code: code, now=lambda: 1000)) as api:
        alice, bob = auth(api, str(uuid4())), auth(api, str(uuid4()))
        alice_pc = attach_word(api, alice, "apple")
        bob_pc = attach_word(api, bob, "pear")
        assert alice_pc != bob_pc
        assert api.get("/v1/due", headers=alice).json()["cards"][0]["front"] == "apple"
        assert api.get("/v1/due", headers=bob).json()["cards"][0]["front"] == "pear"


def test_sessions_can_only_be_revoked_by_their_owner(engine):
    alice_id, bob_id = str(uuid4()), str(uuid4())
    with TestClient(create_app(engine, lambda code: code, now=lambda: 1000)) as api:
        alice, alice_other, bob = auth(api, alice_id), auth(api, alice_id), auth(api, bob_id)
        active = api.get("/v1/sessions", headers=alice).raise_for_status().json()["sessions"]
        alice_second_id = next(item["id"] for item in active if not item["current"])
        assert len(active) == 2 and sum(item["current"] for item in active) == 1
        assert all(item["created_at"] == 1000 and item["expires_at"] == 1000 + 30 * 86400 for item in active)
        bob_session = api.get("/v1/sessions", headers=bob).raise_for_status().json()["sessions"][0]["id"]
        assert api.delete(f"/v1/sessions/{bob_session}", headers=alice).status_code == 204
        assert api.get("/v1/due", headers=bob).status_code == 200
        assert api.delete(f"/v1/sessions/{alice_second_id}", headers=alice).status_code == 204
        assert api.get("/v1/due", headers=alice_other).status_code == 401
        assert api.get("/v1/due", headers=alice).status_code == 200
        assert api.post("/v1/logout", headers=alice).status_code == 204
        assert api.post("/v1/logout", headers=alice).status_code == 204
        assert api.get("/v1/due", headers=alice).status_code == 401


def test_revoked_session_cannot_finish_its_pending_pair(engine):
    user = str(uuid4())
    with TestClient(create_app(engine, lambda code: code, now=lambda: 1000)) as api:
        active = auth(api, user)
        other = auth(api, user)
        pair = api.post("/v1/pairs", json={"installation_id": str(uuid4())}).raise_for_status().json()
        claim = api.post("/v1/pairs/claim", json={"code": pair["code"]}, headers=other).raise_for_status().json()
        listed = api.get("/v1/sessions", headers=active).raise_for_status().json()["sessions"]
        other_id = next(item["id"] for item in listed if not item["current"])
        assert api.delete(f"/v1/sessions/{other_id}", headers=active).status_code == 204

        preview = api.post("/v1/pairs/finish", json={"verification_code": claim["verification_code"]},
                           headers={"Authorization": f"Bearer {pair['secret']}"})
        assert preview.status_code == 410
        assert api.get("/v1/due", headers=active).status_code == 200


def test_logout_invalidates_pair_claim_waiting_for_the_account_lock(engine, monkeypatch):
    waiting_for_lock = Event()
    continue_claim = Event()
    original_lock = ReviewStore.lock_account

    app = create_app(engine, lambda code: code, now=lambda: 1000)
    with TestClient(app) as api, ThreadPoolExecutor(max_workers=1) as pool:
        active = auth(api, str(uuid4()))
        pair = api.post("/v1/pairs", json={"installation_id": str(uuid4())}).raise_for_status().json()

        def deferred_lock(store, account):
            if not waiting_for_lock.is_set():
                waiting_for_lock.set()
                if not continue_claim.wait(12):
                    raise RuntimeError("The concurrent test could not log out")
            return original_lock(store, account)

        monkeypatch.setattr(ReviewStore, "lock_account", deferred_lock)
        request = pool.submit(api.post, "/v1/pairs/claim", json={"code": pair["code"]}, headers=active)
        try:
            assert waiting_for_lock.wait(10)
            assert api.post("/v1/logout", headers=active).status_code == 204
        finally:
            continue_claim.set()
        assert request.result(timeout=10).status_code == 401
        desktop = {"Authorization": f"Bearer {pair['secret']}"}
        status = api.post("/v1/pairs/status", headers=desktop).raise_for_status().json()
        assert status["claimed"] is False


def test_wechat_login_still_uses_the_resolved_identity(engine):
    first, second = str(uuid4()), str(uuid4())
    subjects = {"one": first, "one-again": first, "different": second}
    with TestClient(create_app(engine, subjects.__getitem__, now=lambda: 1000)) as api:
        first_session, another_session, other_user = (auth(api, code) for code in ("one", "one-again", "different"))
        attach_word(api, first_session, "remember")
        assert api.get("/v1/due", headers=another_session).json()["cards"][0]["front"] == "remember"
        assert api.get("/v1/due", headers=other_user).json()["cards"] == []
