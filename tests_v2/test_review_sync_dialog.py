from threading import Event
from uuid import uuid4

import pytest
import requests

from learning_assistant.core.settings import SecretStore
from learning_assistant.services.review_sync import DEVICE_SECRET_KEY, ReviewSyncClient, SyncError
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
        assert not any(w.isVisible() for w in (
            dialog.copy_code, dialog.code, dialog.finish, dialog.change_address, dialog.sync_button,
        ))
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

    def post(origin, path, *, payload=None, token=None, web_link=False):
        if path == "/v1/pairs":
            assert web_link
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
        dialog.origin.setText("https://sync.example/linguaspark-mini")
        dialog.generate.click()
        qtbot.waitUntil(lambda: dialog.code.text() == "abcdef012345")
        assert not dialog.qr.pixmap().isNull()
        assert dialog.code.isVisible() and dialog.copy_code.isVisible()
        assert not dialog.origin.isVisible() and not dialog.generate.isVisible()
        assert not dialog.finish.isVisible()
        qtbot.waitUntil(pending_status_requested.is_set, timeout=4000)
        assert not dialog.finish.isEnabled()
        phone_claimed.set()
        qtbot.waitUntil(lambda: dialog.verification_display.text() == "035218", timeout=4000)
        assert dialog.finish.isEnabled()
        assert dialog.finish.isVisible()
        assert not any(w.isVisible() for w in (dialog.qr, dialog.code, dialog.copy_code))
        assert finishes == []
        assert repository.sync.config()["profile_id"] is None

        dialog.finish.click()
        qtbot.waitUntil(lambda: dialog.code.text() == "" and dialog.job is None)
        assert repository.sync.config()["profile_id"] == profile
        assert finishes == [("035218", "desktop-pair-secret")]
        assert dialog.sync_button.isVisible() and dialog.change_address.isVisible()
        assert dialog.origin.isReadOnly()
        assert not dialog.finish.isVisible()
    finally:
        dialog.shutdown()


def test_automatic_status_check_clears_expired_pairing(qtbot, tmp_path, monkeypatch):
    repository = LearningRepository(tmp_path / "learning.sqlite3")
    client = ReviewSyncClient(repository.sync, SecretStore(tmp_path / "credentials.json"))

    def post(origin, path, *, payload=None, token=None, web_link=False):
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
        assert dialog.origin.isVisible() and not dialog.origin.isReadOnly()
        assert "过期" in dialog.status.text()
    finally:
        dialog.shutdown()


def test_offer_web_path_without_silently_changing_the_service(qtbot, tmp_path, monkeypatch):
    repo = LearningRepository(tmp_path / "learning.sqlite3")
    repo.add_learning_item("coffee", "word", {}, now=100)
    client = ReviewSyncClient(repo.sync, SecretStore(tmp_path / "credentials.json"))
    calls = []

    def post(origin, path, *, payload=None, token=None, web_link=False):
        calls.append((origin, path))
        if path == "/v1/desktop/web-cancel":
            return {"claimed": False}
        if origin.endswith("/linguaspark"):
            return {"mode": "web", "ticket": "c" * 43, "secret": "desktop-secret", "expires_in": 120}
        return {"code": "abcdef012345", "secret": "pair-secret", "expires_in": 300}

    monkeypatch.setattr(client, "_post", post)
    dialog = ReviewSyncDialog(client)
    qtbot.addWidget(dialog)
    try:
        dialog.show()
        assert not dialog.restore.isVisible()
        dialog.generate.click()
        assert dialog.job is None and dialog.status.text()
        dialog.origin.setText("https://192.0.2.1:8443/")
        assert dialog.web_path.isVisible() and not dialog.status.text()
        dialog.web_path.click()
        assert dialog.origin.text() == "https://192.0.2.1:8443/linguaspark"
        assert not dialog.web_path.isVisible() and not calls
        dialog.generate.click()
        qtbot.waitUntil(lambda: dialog.qr.isVisible())
        assert calls == [("https://192.0.2.1:8443/linguaspark", "/v1/pairs")]
        dialog.cancel_pair.click()
        qtbot.waitUntil(lambda: dialog.job is None)
        assert calls[-1][1] == "/v1/desktop/web-cancel"
        assert not dialog.code.text() and dialog.pair_secret is None
        assert not dialog.pair_status_timer.isActive() and not dialog.pair_expiry.isActive()
        dialog.origin.setText("https://sync.example/private")
        assert not dialog.web_path.isVisible()
        dialog.origin.setText("https://sync.example")
        dialog.generate.click()
        qtbot.waitUntil(lambda: dialog.qr.isVisible())
        assert calls[-1] == ("https://sync.example", "/v1/pairs")
    finally:
        dialog.shutdown()


@pytest.mark.parametrize("status", [200, 302, 404, 405])
def test_pairing_at_the_wrong_path_explains_how_to_fix_it(monkeypatch, status):
    response = requests.Response()
    response.status_code = status
    response._content = b"<html>unrelated home page</html>"
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: response)
    with pytest.raises(SyncError, match="完整.*地址"):
        ReviewSyncClient._post("https://sync.example", "/v1/pairs")


def test_restore_warns_about_replacement_and_mismatch_can_be_cancelled(qtbot, tmp_path, monkeypatch):
    repo = LearningRepository(tmp_path / "learning.sqlite3")
    client = ReviewSyncClient(repo.sync, SecretStore(tmp_path / "credentials.json"))
    calls = []

    def post(origin, path, *, payload=None, token=None, web_link=False):
        calls.append(path)
        if path == "/v1/pairs":
            assert not web_link
            assert payload["mode"] == "restore"
            return {"code": "abcdef012345", "secret": "pair-secret", "expires_in": 300}
        assert path == "/v1/pairs/status"
        return {"claimed": True, "verification_code": "035218", "replaces_desktop": True}

    monkeypatch.setattr(client, "_post", post)
    dialog = ReviewSyncDialog(client)
    qtbot.addWidget(dialog)
    try:
        dialog.show()
        dialog.origin.setText("https://sync.example/linguaspark-mini/")
        dialog.restore.click()
        qtbot.waitUntil(lambda: dialog.qr.isVisible())
        assert "小程序" in dialog.guide.text()
        dialog._inspect_pair()
        qtbot.waitUntil(lambda: dialog.finish.isVisible())
        assert "旧电脑" in dialog.guide.text() and "恢复" in dialog.guide.text()
        dialog.cancel_pair.click()
        assert not dialog.verification_display.text() and not dialog.finish.isVisible()
        assert dialog.origin.isVisible() and dialog.restore.isVisible()
        assert calls == ["/v1/pairs", "/v1/pairs/status"]
        assert not repo.sync.config()["profile_id"]
    finally:
        dialog.shutdown()


def test_web_address_never_displays_old_bind_code_or_recovery(qtbot, tmp_path, monkeypatch):
    repo = LearningRepository(tmp_path / "learning.sqlite3")
    client = ReviewSyncClient(repo.sync, SecretStore(tmp_path / "credentials.json"))

    def old_server(origin, endpoint, *, payload, token, web_link):
        assert web_link and endpoint == "/v1/pairs"
        return {"code": "abcdef012345", "secret": "old-secret", "expires_in": 300}

    monkeypatch.setattr(client, "_post", old_server)
    dialog = ReviewSyncDialog(client)
    qtbot.addWidget(dialog)
    try:
        dialog.show()
        dialog.origin.setText("https://sync.example/linguaspark-mini")
        assert dialog.restore.isVisible()
        dialog.origin.setText("https://sync.example/linguaspark/")
        assert not dialog.restore.isVisible()
        dialog.generate.click()
        qtbot.waitUntil(lambda: dialog.job is None)
        assert not dialog.qr.isVisible() and not dialog.finish.isVisible()
        assert "未返回网页授权码" in dialog.status.text()
        assert not client.pending_web_link()
    finally:
        dialog.shutdown()


def test_first_web_scan_recovers_after_closing_before_poll(qtbot, tmp_path, monkeypatch):
    repo = LearningRepository(tmp_path / "learning.sqlite3")
    path = tmp_path / "credentials.json"
    client = ReviewSyncClient(repo.sync, SecretStore(path))
    url = "https://sync.example/linguaspark"
    profile = str(uuid4())

    def post(origin, endpoint, *, payload=None, token=None, web_link=False):
        assert origin == url
        if endpoint == "/v1/pairs":
            assert web_link and token is None
            return {"mode": "web", "ticket": "a" * 43, "secret": "first-desktop", "expires_in": 120}
        assert token == "first-desktop"
        if endpoint == "/v1/desktop/web-status":
            return {"claimed": True, "profile_id": profile}
        assert endpoint == "/v1/sync"
        return {"receipts": [], "changes": [], "cursor": 0, "more": False}

    monkeypatch.setattr(client, "_post", post)
    dialog = ReviewSyncDialog(client)
    qtbot.addWidget(dialog)
    try:
        dialog.show()
        dialog.origin.setText(url)
        dialog.generate.click()
        qtbot.waitUntil(dialog.qr.isVisible)
        assert not any(w.isVisible() for w in (dialog.code, dialog.finish, dialog.copy_code))
        assert "0 张待复习" in dialog.guide.text()
        assert client.pending_web_link() == [url, "first-desktop"]
        assert not client.secrets.get(DEVICE_SECRET_KEY)
    finally:
        dialog.shutdown()
        dialog.close()

    reopened = ReviewSyncClient(repo.sync, SecretStore(path))
    monkeypatch.setattr(reopened, "_post", post)
    dialog = ReviewSyncDialog(reopened)
    qtbot.addWidget(dialog)
    try:
        dialog.show()
        dialog._inspect_pair()
        qtbot.waitUntil(lambda: dialog.job is None and dialog.revoke.isVisible())
        assert repo.sync.config()["profile_id"] == profile
        assert reopened.secrets.get(DEVICE_SECRET_KEY) == "first-desktop"
        assert not reopened.pending_web_link()
    finally:
        dialog.shutdown()


def test_bound_desktop_can_revoke_even_if_it_missed_scan(qtbot, tmp_path, monkeypatch):
    repo = LearningRepository(tmp_path / "learning.sqlite3")
    path = tmp_path / "credentials.json"
    client = ReviewSyncClient(repo.sync, SecretStore(path))
    url = "https://sync.example/linguaspark"
    profile = str(uuid4())
    repo.sync.activate(profile, url)
    client.secrets.set(DEVICE_SECRET_KEY, "original-desktop")

    def post(origin, endpoint, *, payload=None, token=None, web_link=False):
        if endpoint == "/v1/pairs":
            assert web_link and token == "original-desktop"
            return {"mode": "web", "ticket": "b" * 43, "secret": "short-lived", "expires_in": 120}
        if endpoint == "/v1/desktop/web-status":
            assert token == "short-lived"
            raise SyncError("offline")
        assert endpoint == "/v1/desktop/web-revoke" and token == "original-desktop"
        return {"revoked": True}

    monkeypatch.setattr(client, "_post", post)
    dialog = ReviewSyncDialog(client)
    qtbot.addWidget(dialog)
    try:
        dialog.show()
        dialog.generate.click()
        qtbot.waitUntil(dialog.qr.isVisible)
        dialog._expire_pair()
        qtbot.waitUntil(lambda: dialog.job is None and dialog.revoke.isVisible())
        assert dialog.change_address.isVisible() and "未能确认" in dialog.status.text()
    finally:
        dialog.shutdown()
        dialog.close()

    reopened = ReviewSyncClient(repo.sync, SecretStore(path))
    monkeypatch.setattr(reopened, "_post", post)
    dialog = ReviewSyncDialog(reopened)
    qtbot.addWidget(dialog)
    try:
        dialog.show()
        assert dialog.revoke.isVisible() and not reopened.pending_web_link()
        reopened.revoke_web_access()
        assert reopened.secrets.get(DEVICE_SECRET_KEY) == "original-desktop"
        assert repo.sync.config()["profile_id"] == profile
    finally:
        dialog.shutdown()


def test_revoked_wechat_desktop_can_reauthorize_without_stale_token(qtbot, tmp_path, monkeypatch):
    repo = LearningRepository(tmp_path / "learning.sqlite3")
    client = ReviewSyncClient(repo.sync, SecretStore(tmp_path / "credentials.json"))
    repo.sync.activate(str(uuid4()), "https://sync.example/linguaspark-mini")
    client.secrets.set(DEVICE_SECRET_KEY, "revoked-desktop")

    def post(origin, endpoint, *, payload=None, token=None, web_link=False):
        if endpoint == "/v1/sync":
            raise SyncError("重新绑定", 401)
        assert endpoint == "/v1/pairs" and token is None and not web_link
        return {"code": "abcdef012345", "secret": "new-desktop", "expires_in": 300}

    monkeypatch.setattr(client, "_post", post)
    dialog = ReviewSyncDialog(client)
    qtbot.addWidget(dialog)
    try:
        dialog.show()
        dialog.sync_now()
        qtbot.waitUntil(lambda: dialog.requires_pairing)
        dialog.generate.click()
        qtbot.waitUntil(dialog.code.isVisible)
        assert dialog.code.text() == "abcdef012345"
    finally:
        dialog.shutdown()
