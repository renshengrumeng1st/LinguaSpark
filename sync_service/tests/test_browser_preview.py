from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from learning_assistant.services.review_sync import sync_origin
from learning_assistant.storage.learning_repository import LearningRepository
from sync_service.account_admin import provision_account
from sync_service.browser import create_browser_app
from sync_service.store import metadata


def test_browser_prefixed_route_separates_invited_accounts(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'browser.sqlite3'}")
    metadata.create_all(engine)
    app = FastAPI()
    app.mount("/linguaspark", create_browser_app(engine, now=lambda: 1000))

    with engine.begin() as db:
        access_key = provision_account(db, "create", "test-reader")
        other_key = provision_account(db, "create", "another-reader")
    origin = "https://sync.example/linguaspark"
    assert sync_origin(origin + "/") == origin
    try:
        with TestClient(app, base_url="https://sync.example") as client:
            root = "/linguaspark"
            page = client.get(root + "/")
            assert page.status_code == 200
            assert page.headers["cache-control"] == "no-store"
            assert "review.js" in page.text
            assert client.get(root + "/review.js").status_code == 200
            assert client.get(root + "/v1/due").status_code == 401

            def post(path, data, headers=None):
                return client.post(root + "/v1/" + path, json=data, headers=headers)

            assert post("login", {"code": "invalid"}).status_code == 401
            token = post("login", {"code": access_key}).raise_for_status().json()["token"]
            mobile = {"Authorization": "Bearer " + token}
            other_token = post("login", {"code": other_key}).raise_for_status().json()["token"]
            other = {"Authorization": "Bearer " + other_token}

            repo = LearningRepository(tmp_path / "local.sqlite3")
            repo.add_learning_item("redwood", "word", {"dictionary": {"translations": ["红杉"]}}, now=100)
            pair = post("pairs", {"installation_id": repo.sync.installation_id()}).raise_for_status().json()
            claim = post("pairs/claim", {"code": pair["code"]}, mobile).raise_for_status().json()
            desktop = {"Authorization": "Bearer " + pair["secret"]}
            profile = post("pairs/finish", {"verification_code": claim["verification_code"]},
                           desktop).raise_for_status().json()["profile_id"]
            repo.sync.activate(profile, origin)
            pushed = post("sync", {"operations": repo.sync.pending(), "cursor": 0}, desktop).raise_for_status()
            repo.sync.accept(pushed.json())

            card, = client.get(root + "/v1/due", headers=mobile).raise_for_status().json()["cards"]
            assert (card["front"], card["answer"]) == ("redwood", "• 红杉")
            assert client.get(root + "/v1/due", headers=other).raise_for_status().json()["total"] == 0
            wrong_user = post("reviews", {
                "instance_id": card["instance_id"], "round_id": card["round_id"], "rating": "again",
            }, other).raise_for_status().json()
            assert not wrong_user["applied"]
            response = post("reviews", {
                "instance_id": card["instance_id"], "round_id": card["round_id"], "rating": "again",
            }, mobile)
            assert response.raise_for_status().json()["applied"]
            pulled = post("sync", {"operations": [], "cursor": repo.sync.cursor()}, desktop).raise_for_status()
            assert repo.sync.accept(pulled.json())
            assert repo.due_learning_count(now=1599) == 0
            assert repo.due_learning_count(now=1600) == 1

            session, = client.get(root + "/v1/sessions", headers=mobile).raise_for_status().json()["sessions"]
            assert session["current"] is True
            assert client.delete(root + "/v1/sessions/" + session["id"], headers=other).status_code == 204
            assert client.get(root + "/v1/due", headers=mobile).status_code == 200
            assert client.post(root + "/v1/logout", headers=mobile).status_code == 204
            assert client.get(root + "/v1/due", headers=mobile).status_code == 401
            assert client.get(root + "/v1/due", headers=other).status_code == 200
    finally:
        engine.dispose()
