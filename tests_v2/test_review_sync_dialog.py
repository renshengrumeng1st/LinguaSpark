from threading import Event
from uuid import uuid4

from learning_assistant.core.settings import SecretStore
from learning_assistant.services.review_sync import ReviewSyncClient, SyncError
from learning_assistant.storage.learning_repository import LearningRepository
from learning_assistant.ui.review_sync_dialog import ReviewSyncDialog


def test_unpaired_sync_dialog_runs_without_network(qtbot, tmp_path):
    repository = LearningRepository(tmp_path / "learning.sqlite3")
    secrets = SecretStore(tmp_path / "credentials.json")
    dialog = ReviewSyncDialog(ReviewSyncClient(repository.sync, secrets))
    qtbot.addWidget(dialog)
    try:
        dialog.show()
        dialog.sync_now()
        assert dialog.generate.isEnabled()
        assert not dialog.finish.isEnabled()
        assert not dialog.sync_button.isEnabled()
        assert dialog.job is None
        assert repository.sync.config() is None
    finally:
        dialog.shutdown()


def test_pair_dialog_detects_phone_confirmation_but_waits_for_desktop_click(qtbot, tmp_path, monkeypatch):
    repository = LearningRepository(tmp_path / "learning.sqlite3")
    client = ReviewSyncClient(repository.sync, SecretStore(tmp_path / "credentials.json"))
    phone_claimed = Event()
    pending_status_requested = Event()
    finishes = []
    profile = str(uuid4())

    def post(origin, path, *, payload=None, token=None):
        if path == "/v1/pairs":
            return {"code": "abcdef012345", "secret": "desktop-pair-secret", "expires_in": 300}
        if path == "/v1/pairs/status":
            if not phone_claimed.is_set():
                pending_status_requested.set()
                return {"claimed": False, "verification_code": None}
            return {"claimed": True, "verification_code": "035218", "mode": "bind", "replaces_desktop": False}
        if path == "/v1/pairs/finish":
            finishes.append((payload["verification_code"], token))
            return {"profile_id": profile}
        if path == "/v1/sync":
            return {"receipts": [], "changes": [], "cursor": 0, "more": False}
        raise AssertionError(path)

    monkeypatch.setattr(client, "_post", post)
    dialog = ReviewSyncDialog(client)
    qtbot.addWidget(dialog)
    try:
        dialog.show()
        dialog.origin.setText("https://sync.example/linguaspark")
        dialog.generate.click()
        qtbot.waitUntil(lambda: dialog.code.text() == "abcdef012345")
        assert not dialog.qr.pixmap().isNull()
        qtbot.waitUntil(pending_status_requested.is_set, timeout=4000)
        assert not dialog.finish.isEnabled()
        phone_claimed.set()
        qtbot.waitUntil(lambda: dialog.verification_display.text() == "035218", timeout=4000)
        assert dialog.finish.isEnabled()
        assert finishes == []
        assert repository.sync.config()["profile_id"] is None

        dialog.finish.click()
        qtbot.waitUntil(lambda: dialog.code.text() == "" and dialog.job is None)
        assert repository.sync.config()["profile_id"] == profile
        assert finishes == [("035218", "desktop-pair-secret")]
    finally:
        dialog.shutdown()


def test_automatic_status_check_clears_expired_pairing(qtbot, tmp_path, monkeypatch):
    repository = LearningRepository(tmp_path / "learning.sqlite3")
    client = ReviewSyncClient(repository.sync, SecretStore(tmp_path / "credentials.json"))

    def post(origin, path, *, payload=None, token=None):
        if path == "/v1/pairs":
            return {"code": "abcdef012345", "secret": "desktop-pair-secret", "expires_in": 300}
        if path == "/v1/pairs/status":
            raise SyncError("配对码已过期，请重新生成。", 410)
        raise AssertionError(path)

    monkeypatch.setattr(client, "_post", post)
    dialog = ReviewSyncDialog(client)
    qtbot.addWidget(dialog)
    try:
        dialog.show()
        dialog.origin.setText("https://sync.example")
        dialog.generate.click()
        qtbot.waitUntil(lambda: dialog.code.text() == "abcdef012345")
        qtbot.waitUntil(lambda: dialog.code.text() == "", timeout=4000)
        assert not dialog.qr.isVisible()
        assert not dialog.finish.isEnabled()
        assert dialog.generate.isEnabled()
        assert "过期" in dialog.status.text()
    finally:
        dialog.shutdown()
