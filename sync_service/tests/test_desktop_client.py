import os
import socket
from threading import Event, Thread

import httpx
from sqlalchemy import create_engine
import uvicorn

from learning_assistant.core.settings import SecretStore
from learning_assistant.services.review_sync import ReviewSyncClient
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

    app = create_app(engine, lambda _code: tmp_path.name + os.urandom(8).hex(), now=lambda: 2000)
    server = Server(uvicorn.Config(app, log_level="warning"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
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
                phone.post("/v1/pairs/claim", json={"code": pair["code"]}).raise_for_status()
                desktop.finish_pair(origin, pair["secret"])
                desktop.sync_once()
                assert not local.sync.pending()
                card, = phone.get("/v1/due").raise_for_status().json()["cards"]
                result = phone.post("/v1/reviews", json={
                    "instance_id": card["instance_id"], "round_id": card["round_id"], "rating": "hard",
                }).raise_for_status().json()
                assert result["applied"]

            reopened = LearningRepository(local.path)
            restored = ReviewSyncClient(reopened.sync, SecretStore(secrets.path))
            assert restored.sync_once() == (True, False)
            assert not reopened.due_learning_items(now=2000)
            item, = reopened.due_learning_items(now=88400)
            assert item.due_at == 88400
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            engine.dispose()
