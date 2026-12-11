from concurrent.futures import ThreadPoolExecutor
import os
from threading import Barrier
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from learning_assistant.storage.learning_repository import LearningRepository
from sync_service.app import create_app
from sync_service.store import metadata


def test_concurrent_phone_desktop_updates_only_one_round(tmp_path):
    url = os.getenv("LINGUASPARK_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'parallel.sqlite3'}")
    engine = create_engine(url)
    metadata.create_all(engine)
    try:
        with TestClient(create_app(engine, lambda code: code, now=lambda: 1000)) as client:
            phone_token = client.post("/v1/login", json={"code": str(uuid4())}).json()["token"]
            phone = {"Authorization": "Bearer " + phone_token}
            local = LearningRepository(tmp_path / "learning.sqlite3")
            local.add_learning_item("book", "word", {}, now=100)
            pair = client.post("/v1/pairs", json={"installation_id": local.sync.installation_id()}).json()
            claim = client.post("/v1/pairs/claim", json={"code": pair["code"]}, headers=phone).raise_for_status().json()
            desktop = {"Authorization": "Bearer " + pair["secret"]}
            profile = client.post("/v1/pairs/finish", headers=desktop,
                                  json={"verification_code": claim["verification_code"]}).json()["profile_id"]
            local.sync.activate(profile, "https://sync.example")
            bootstrap = client.post("/v1/sync", json={"cursor": 0, "operations": local.sync.pending()}, headers=desktop)
            local.sync.accept(bootstrap.json())
            current, = local.due_learning_items(now=1000)
            local.review_item(current.item_key, "good", now=1000)
            operation, = local.sync.pending()

            barrier = Barrier(2)

            def send(path, headers, payload):
                barrier.wait(timeout=5)
                response = client.post(path, json=payload, headers=headers)
                assert response.status_code == 200, response.text
                return response.json()

            with ThreadPoolExecutor(max_workers=2) as pool:
                left = pool.submit(send, "/v1/sync", desktop, {
                    "cursor": local.sync.cursor(), "operations": [operation],
                })
                right = pool.submit(send, "/v1/reviews", phone, {
                    "instance_id": operation["instance_id"], "round_id": operation["round_id"], "rating": "again",
                })
                desktop_result, phone_result = left.result(), right.result()

            receipt, = desktop_result["receipts"]
            assert (receipt["applied"] + phone_result["applied"]) == 1
            retry = client.post("/v1/sync", json={
                "cursor": local.sync.cursor(), "operations": [operation],
            }, headers=desktop).json()
            assert retry["receipts"][0]["applied"] == receipt["applied"]
            local.sync.accept(retry)
            item, = local.due_learning_items(now=1000 + 3 * 86400)
            assert (item.due_at, item.streak, item.lapses) == (
                (1000 + 3 * 86400, 1, 0) if receipt["applied"] else (1600, 0, 1)
            )

            local.toggle_learning_item("book", "word", {}, now=1000)
            local.toggle_learning_item("book", "word", {}, now=1000)
            client.post("/v1/sync", json={
                "cursor": local.sync.cursor(), "operations": local.sync.pending(),
            }, headers=desktop).raise_for_status()
            response = client.post("/v1/reviews", headers=phone, json={
                "instance_id": operation["instance_id"], "round_id": operation["round_id"], "rating": "hard",
            }).json()
            assert not response["applied"]
            card, = client.get("/v1/due", headers=phone).json()["cards"]
            assert card["instance_id"] != operation["instance_id"]
    finally:
        engine.dispose()
