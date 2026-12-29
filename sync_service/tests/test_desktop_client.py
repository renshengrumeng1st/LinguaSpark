import os
import socket
from threading import Event, Thread

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy import create_engine
import uvicorn

from learning_assistant.core.settings import SecretStore
from learning_assistant.services.review_sync import DEVICE_SECRET_KEY, ReviewSyncClient, SyncError
from learning_assistant.storage.learning_repository import LearningRepository
from sync_service.app import create_app
from sync_service.store import metadata


def test_desktop_client_pair_and_restore_progress_over_http(tmp_path):
    url = os.getenv("LINGUASPARK_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'server.sqlite3'}")
    engine = create_engine(url)
    metadata.create_all(engine)
    ready = Event()

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            ready.set()

    app = FastAPI()
    server = Server(uvicorn.Config(app, log_level="warning"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}/old"
        new_origin = origin.removesuffix("/old") + "/new"
        service = create_app(engine, lambda _code: tmp_path.name + os.urandom(8).hex(),
                             now=lambda: 2000, allowed_origins=(new_origin,))
        app.mount("/old", service)
        app.mount("/new", service)
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            assert ready.wait(10)
            local = LearningRepository(tmp_path / "learning.sqlite3")
            secrets = SecretStore(tmp_path / "credentials.json")
            local.add_learning_item("coffee", "word", {}, now=100)
            desktop = ReviewSyncClient(local.sync, secrets)
            pair = desktop.make_pair(origin)

            with httpx.Client(base_url=origin, timeout=8, trust_env=False) as phone:
                token = phone.post("/v1/login", json={"code": "fake-wechat-code"}).raise_for_status().json()["token"]
                phone.headers["Authorization"] = f"Bearer {token}"
                claim = phone.post("/v1/pairs/claim", json={"code": pair["code"]}).raise_for_status().json()
                assert desktop.pair_status(origin, pair["secret"])["verification_code"] == claim["verification_code"]
                desktop.finish_pair(origin, pair["secret"], claim["verification_code"])
                desktop.sync_once()
                assert not local.sync.pending()
                card, = phone.get("/v1/due").raise_for_status().json()["cards"]
                result = phone.post("/v1/reviews", json={
                    "instance_id": card["instance_id"], "round_id": card["round_id"], "rating": "hard",
                }).raise_for_status().json()
                assert result["applied"]

            reopened = LearningRepository(local.path)
            restored = ReviewSyncClient(reopened.sync, SecretStore(secrets.path))
            credential = restored.secrets.get(DEVICE_SECRET_KEY)
            restored.change_origin(new_origin)
            assert reopened.sync.config()["origin"] == new_origin
            assert restored.secrets.get(DEVICE_SECRET_KEY) == credential
            assert restored.sync_once() == (True, False)
            assert not reopened.due_learning_items(now=2000)
            item, = reopened.due_learning_items(now=88400)
            assert item.due_at == 88400

            replacement = LearningRepository(tmp_path / "replacement.sqlite3")
            new_client = ReviewSyncClient(replacement.sync, SecretStore(tmp_path / "replacement-secrets.json"))
            ticket = new_client.make_pair(new_origin, restore=True)
            with httpx.Client(base_url=new_origin, timeout=8, trust_env=False, headers={
                "Authorization": f"Bearer {token}",
            }) as phone:
                inspect = phone.post("/v1/pairs/inspect", json={"code": ticket["code"]}).raise_for_status()
                assert inspect.json() == {"mode": "restore", "replaces_desktop": True}
                claim = phone.post("/v1/pairs/claim", json={
                    "code": ticket["code"], "confirm_replace": True,
                }).raise_for_status().json()
            assert restored.sync_once() == (False, False)
            new_client.finish_pair(new_origin, ticket["secret"], claim["verification_code"], restore=True)
            with pytest.raises(SyncError) as rejected:
                restored.sync_once()
            assert rejected.value.status == 401
            assert new_client.sync_once() == (True, True)
            assert new_client.sync_once() == (False, False)
            recovered, = replacement.due_learning_items(now=88400)
            assert recovered.source_text == "coffee"
            assert recovered.due_at == 88400
            assert replacement.sync.pending() == []
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            engine.dispose()
