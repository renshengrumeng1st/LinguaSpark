from learning_assistant.core.settings import SecretStore
from learning_assistant.services.review_sync import ReviewSyncClient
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


def test_pair_dialog_requires_matching_phone_code_before_finish(qtbot, tmp_path, monkeypatch):
    repository = LearningRepository(tmp_path / "learning.sqlite3")
    client = ReviewSyncClient(repository.sync, SecretStore(tmp_path / "credentials.json"))
    calls = []

    def post(origin, path, *, payload=None, token=None):
        calls.append((path, payload))
        if path == "/v1/pairs":
            return {"code": "abcdef012345", "secret": "desktop-pair-secret", "expires_in": 300}
        if path == "/v1/pairs/status":
            return {"claimed": True, "verification_code": "350218", "mode": "bind", "replaces_desktop": False}
        raise AssertionError("The desktop must not finish with a mismatched verification code.")

    monkeypatch.setattr(client, "_post", post)
    dialog = ReviewSyncDialog(client)
    qtbot.addWidget(dialog)
    try:
        dialog.show()
        dialog.origin.setText("https://sync.example/linguaspark")
        dialog.generate.click()
        qtbot.waitUntil(lambda: dialog.code.text() == "abcdef012345")
        assert not dialog.qr.pixmap().isNull()
        assert not dialog.finish.isEnabled()
        dialog.inspect.click()
        qtbot.waitUntil(lambda: dialog.verification_display.text() == "350218")
        assert not dialog.finish.isEnabled()
        dialog.verification.setText("000000")
        dialog.finish.click()
        assert "不一致" in dialog.status.text()
        assert [path for path, _ in calls] == ["/v1/pairs", "/v1/pairs/status"]
        assert repository.sync.config()["profile_id"] is None
    finally:
        dialog.shutdown()
