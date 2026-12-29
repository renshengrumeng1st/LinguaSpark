from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from learning_assistant.services.review_sync import sync_origin
from learning_assistant.storage.learning_repository import LearningRepository
from sync_service.browser import create_browser_app
from sync_service.store import metadata


def test_browser_prefixed_route_separates_scanned_decks(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'browser.sqlite3'}")
    metadata.create_all(engine)
    app = FastAPI()
    app.mount("/linguaspark", create_browser_app(engine, now=lambda: 1000))

    root = "/linguaspark"
    host = "https://sync.example"
    origin = "https://sync.example/linguaspark"
    assert sync_origin(origin + "/") == origin
    try:
        with (TestClient(app, base_url=host) as client,
              TestClient(app, base_url=host) as mobile,
              TestClient(app, base_url=host) as other):
            page = client.get(root + "/")
            assert page.status_code == 200
            assert page.headers["cache-control"] == "no-store"
            assert "review.js" in page.text
            assert client.get(root + "/review.js").status_code == 200
            assert client.get(root + "/v1/due").status_code == 401

            def connect(phone, installation):
                link = client.post(root + "/v1/pairs", json={"installation_id": installation},
                                   headers={"X-LinguaSpark-Link": "1"}).raise_for_status().json()
                phone.headers["X-LinguaSpark"] = "web"
                grant = phone.post(root + "/v1/web-scan", json={"ticket": link["ticket"]}).raise_for_status()
                phone.headers["X-LinguaSpark-Session"] = grant.json()["session_id"]
                desktop = {"Authorization": "Bearer " + link["secret"]}
                status = client.post(root + "/v1/desktop/web-status", headers=desktop).raise_for_status()
                return desktop, status.json()["profile_id"]

            repo = LearningRepository(tmp_path / "local.sqlite3")
            repo.add_learning_item("redwood", "word", {"dictionary": {"translations": ["红杉"]}}, now=100)
            desktop, profile = connect(mobile, repo.sync.installation_id())
            _, other_profile = connect(other, str(uuid4()))
            assert other_profile != profile
            repo.sync.activate(profile, origin)
            pushed = client.post(root + "/v1/sync", headers=desktop,
                                 json={"operations": repo.sync.pending(), "cursor": 0})
            repo.sync.accept(pushed.raise_for_status().json())

            card, = mobile.get(root + "/v1/due").raise_for_status().json()["cards"]
            assert (card["front"], card["answer"]) == ("redwood", "• 红杉")
            assert other.get(root + "/v1/due").raise_for_status().json()["total"] == 0
            rating = {"instance_id": card["instance_id"], "round_id": card["round_id"], "rating": "again"}
            assert not other.post(root + "/v1/reviews", json=rating).raise_for_status().json()["applied"]
            assert mobile.post(root + "/v1/reviews", json=rating).raise_for_status().json()["applied"]
            pulled = client.post(root + "/v1/sync", headers=desktop,
                                 json={"operations": [], "cursor": repo.sync.cursor()})
            assert repo.sync.accept(pulled.raise_for_status().json())
            assert repo.due_learning_count(now=1599) == 0
            assert repo.due_learning_count(now=1600) == 1

            assert mobile.post(root + "/v1/web-logout").status_code == 204
            assert mobile.get(root + "/v1/due").status_code == 401
            assert other.get(root + "/v1/due").status_code == 200
    finally:
        engine.dispose()
