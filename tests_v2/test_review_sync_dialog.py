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
