import os
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from learning_assistant.storage.learning_repository import LearningRepository
from sync_service.app import create_app
from sync_service.store import metadata


def test_http_pair_sync_and_duplicate_reviews(tmp_path):
    url = os.getenv("LINGUASPARK_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'cloud.sqlite3'}")
    engine = create_engine(url)
    metadata.create_all(engine)
    instant = [1000]
    app = create_app(engine, lambda code: code, now=lambda: instant[0])
    with TestClient(app) as client:
        phone = login(client)
        other = login(client)
        local = LearningRepository(tmp_path / "learning.sqlite3")
        local.add_learning_item("cell", "word", {"dictionary": {"translations": ["细胞"]}}, now=100)
        install_id = local.sync.installation_id()
        pair = client.post("/v1/pairs", json={"installation_id": install_id}).json()
        abandoned = client.post("/v1/pairs", json={"installation_id": str(uuid4())}).json()
        assert client.post("/v1/pairs/claim", headers=phone, json={"code": abandoned["code"]}).status_code == 200
        claim = client.post("/v1/pairs/claim", headers=phone, json={"code": pair["code"]}).raise_for_status().json()
        assert client.post("/v1/pairs/claim", headers=phone, json={"code": pair["code"]}).json() == claim
        assert client.post("/v1/pairs/claim", headers=other, json={"code": pair["code"]}).status_code == 409
        desktop = {"Authorization": f"Bearer {pair['secret']}"}
        profile = client.post("/v1/pairs/finish", headers=desktop,
                              json={"verification_code": claim["verification_code"]}).json()["profile_id"]
        local.sync.activate(profile, "https://sync.example")
        operations = local.sync.pending()

        first = client.post("/v1/sync", headers=desktop, json={"operations": operations, "cursor": 0})
        assert first.status_code == 200, first.text
        local.sync.accept(first.json())
        assert local.sync.pending() == []
        assert client.get("/v1/due", headers=other).json()["cards"] == []
        card, = client.get("/v1/due", headers=phone).json()["cards"]
        assert card["answer"] == "• 细胞"
        item, = local.due_learning_items(now=1000)
        local.review_item(item.item_key, "good", now=1000)
        review = {
            "instance_id": card["instance_id"],
            "round_id": card["round_id"], "rating": "again",
        }
        first_review = client.post("/v1/reviews", headers=phone, json=review)
        assert first_review.status_code == 200, first_review.text
        assert first_review.json()["state"]["schedule"]["due_at"] == 1600
        assert client.post("/v1/reviews", headers=phone, json=review).json() == first_review.json()
        assert client.get("/v1/due", headers=phone).json()["cards"] == []

        result = client.post("/v1/sync", headers=desktop, json={
            "operations": local.sync.pending(), "cursor": local.sync.cursor(),
        }).json()
        local.sync.accept(result)
        corrected, = local.due_learning_items(now=1600)
        assert corrected.streak == 0
        assert corrected.lapses == 1
        assert corrected.due_at == 1600
        instant[0] = 1600
        assert len(client.get("/v1/due", headers=phone).json()["cards"]) == 1
        assert client.delete("/v1/desktop", headers=phone).status_code == 204
        assert client.post("/v1/sync", headers=desktop, json={"operations": [], "cursor": 0}).status_code == 401


def login(client):
    token = client.post("/v1/login", json={"code": str(uuid4())}).json()["token"]
    return {"Authorization": f"Bearer {token}"}
