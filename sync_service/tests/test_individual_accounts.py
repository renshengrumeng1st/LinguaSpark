from concurrent.futures import ThreadPoolExecutor
import os
from threading import Event
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select

from sync_service.account_admin import provision_account
from sync_service.app import create_app
from sync_service.store import ReviewStore, StoreError, accounts, metadata, sessions


@pytest.fixture
def engine(tmp_path):
    url = os.getenv("LINGUASPARK_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'accounts.sqlite3'}")
    db = create_engine(url)
    metadata.create_all(db)
    try:
        yield db
    finally:
        db.dispose()


def provision(engine, action, name):
    with engine.begin() as db:
        return provision_account(db, action, name)


def auth(api, key):
    value = api.post("/v1/login", json={"code": key}).raise_for_status().json()["token"]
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


def test_invited_users_have_independent_review_decks(engine):
    alice_key = provision(engine, "create", f"alice-{uuid4().hex}")
    bob_key = provision(engine, "create", f"bob-{uuid4().hex}")
    with TestClient(create_app(engine, now=lambda: 1000)) as api:
        assert api.post("/v1/login", json={"code": "arbitrary-user-supplied-key"}).status_code == 401
        alice, bob = auth(api, alice_key), auth(api, bob_key)
        alice_pc = attach_word(api, alice, "apple")
        bob_pc = attach_word(api, bob, "pear")
        assert alice_pc != bob_pc
        assert api.get("/v1/due", headers=alice).json()["cards"][0]["front"] == "apple"
        assert api.get("/v1/due", headers=bob).json()["cards"][0]["front"] == "pear"


def test_sessions_can_only_be_revoked_by_their_owner(engine):
    alice_key = provision(engine, "create", f"alice-{uuid4().hex}")
    bob_key = provision(engine, "create", f"bob-{uuid4().hex}")
    with TestClient(create_app(engine, now=lambda: 1000)) as api:
        alice, alice_other, bob = auth(api, alice_key), auth(api, alice_key), auth(api, bob_key)
        active = api.get("/v1/sessions", headers=alice).raise_for_status().json()["sessions"]
        alice_second_id = next(item["id"] for item in active if not item["current"])
        assert len(active) == 2 and sum(item["current"] for item in active) == 1
        assert all(item["created_at"] == 1000 and item["expires_at"] == 1000 + 30 * 86400 for item in active)
        bob_id = api.get("/v1/sessions", headers=bob).raise_for_status().json()["sessions"][0]["id"]
        assert api.delete(f"/v1/sessions/{bob_id}", headers=alice).status_code == 204
        assert api.get("/v1/due", headers=bob).status_code == 200
        assert api.delete(f"/v1/sessions/{alice_second_id}", headers=alice).status_code == 204
        assert api.get("/v1/due", headers=alice_other).status_code == 401
        assert api.get("/v1/due", headers=alice).status_code == 200
        assert api.post("/v1/logout", headers=alice).status_code == 204
        assert api.post("/v1/logout", headers=alice).status_code == 204
        assert api.get("/v1/due", headers=alice).status_code == 401


def test_rotation_and_revocation_remove_old_web_sessions_but_preserve_desktop(engine):
    name = f"owner-{uuid4().hex}"
    first_key = provision(engine, "create", name)
    with TestClient(create_app(engine, now=lambda: 1000)) as api:
        first = auth(api, first_key)
        desktop = attach_word(api, first, "first")
        replacement_key = provision(engine, "rotate", name)
        assert api.post("/v1/login", json={"code": first_key}).status_code == 401
        assert api.get("/v1/due", headers=first).status_code == 401
        replacement = auth(api, replacement_key)
        assert api.get("/v1/due", headers=replacement).json()["cards"][0]["front"] == "first"
        provision(engine, "revoke", name)
        assert api.get("/v1/due", headers=replacement).status_code == 401
        assert api.post("/v1/login", json={"code": replacement_key}).status_code == 401
        assert api.post("/v1/sync", headers=desktop, json={"cursor": 0, "operations": []}).status_code == 200


def test_revoked_session_cannot_finish_its_pending_pair(engine):
    name = f"owner-{uuid4().hex}"
    key = provision(engine, "create", name)
    with TestClient(create_app(engine, now=lambda: 1000)) as api:
        active = auth(api, key)
        other = auth(api, key)
        pair = api.post("/v1/pairs", json={"installation_id": str(uuid4())}).raise_for_status().json()
        claim = api.post("/v1/pairs/claim", json={"code": pair["code"]}, headers=other).raise_for_status().json()
        listed = api.get("/v1/sessions", headers=active).raise_for_status().json()["sessions"]
        other_id = next(item["id"] for item in listed if not item["current"])
        assert api.delete(f"/v1/sessions/{other_id}", headers=active).status_code == 204

        preview = api.post("/v1/pairs/finish", json={"verification_code": claim["verification_code"]},
                           headers={"Authorization": f"Bearer {pair['secret']}"})
        assert preview.status_code == 410
        assert api.get("/v1/due", headers=active).status_code == 200


def test_rotation_invalidates_pair_claim_waiting_for_the_account_lock(engine, monkeypatch):
    name = f"owner-{uuid4().hex}"
    key = provision(engine, "create", name)
    waiting_for_lock = Event()
    continue_claim = Event()
    original_lock = ReviewStore.lock_account

    with TestClient(create_app(engine, now=lambda: 1000)) as api, ThreadPoolExecutor(max_workers=1) as pool:
        active = auth(api, key)
        pair = api.post("/v1/pairs", json={"installation_id": str(uuid4())}).raise_for_status().json()

        def deferred_lock(store, account):
            if store.now == 1000:
                waiting_for_lock.set()
                if not continue_claim.wait(12):
                    raise RuntimeError("The concurrent test could not rotate the key")
            return original_lock(store, account)

        monkeypatch.setattr(ReviewStore, "lock_account", deferred_lock)
        request = pool.submit(api.post, "/v1/pairs/claim", json={"code": pair["code"]}, headers=active)
        try:
            assert waiting_for_lock.wait(10)
            provision(engine, "rotate", name)
        finally:
            continue_claim.set()
        assert request.result(timeout=10).status_code == 401
        desktop = {"Authorization": f"Bearer {pair['secret']}"}
        status = api.post("/v1/pairs/status", headers=desktop).raise_for_status().json()
        assert status["claimed"] is False


def test_adopting_the_old_preview_account_keeps_profile_and_disables_shared_sessions(engine):
    with engine.begin() as db:
        old_token = ReviewStore(db, 1000).login("browser-preview")
        profile = db.scalar(select(accounts.c.id).where(accounts.c.openid == "browser-preview"))
    old_phone = {"Authorization": f"Bearer {old_token}"}
    with TestClient(create_app(engine, now=lambda: 1000)) as api:
        desktop = attach_word(api, old_phone, "preview")
        new_key = provision(engine, "adopt-preview", f"adopted-{uuid4().hex}")
        assert api.get("/v1/due", headers=old_phone).status_code == 401
        assert api.get("/v1/due", headers=auth(api, new_key)).json()["cards"][0]["front"] == "preview"
        assert api.post("/v1/sync", headers=desktop, json={"cursor": 0, "operations": []}).status_code == 200
        with engine.begin() as db:
            assert db.scalar(select(sessions.c.account_id).where(sessions.c.account_id == profile)) == profile
        with pytest.raises(StoreError):
            provision(engine, "adopt-preview", f"conflict-{uuid4().hex}")


def test_wechat_login_still_uses_the_resolved_identity(engine):
    first, second = str(uuid4()), str(uuid4())
    subjects = {"one": first, "one-again": first, "different": second}
    with TestClient(create_app(engine, subjects.__getitem__, now=lambda: 1000)) as api:
        first_session, another_session, other_user = (auth(api, code) for code in ("one", "one-again", "different"))
        attach_word(api, first_session, "remember")
        assert api.get("/v1/due", headers=another_session).json()["cards"][0]["front"] == "remember"
        assert api.get("/v1/due", headers=other_user).json()["cards"] == []
