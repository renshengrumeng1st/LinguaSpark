from uuid import uuid4

from learning_assistant.domain.models import LearningItem
from learning_assistant.domain.review_cards import card_content, card_fields
from learning_assistant.storage.learning_repository import LearningRepository


def test_first_pairing_preserves_schedule_and_strips_pdf_payload(tmp_path):
    repo = LearningRepository(tmp_path / "learning.sqlite3")
    repo.add_learning_item("cell", "word", {
        "dictionary": {"translations": ["细胞"]},
        "pdf_source": {"path": "private.pdf", "selected_text": "confidential"},
        "ai_note": {"examples": [{"sentence": "confidential"}]},
    }, now=100)
    item, = repo.due_learning_items(now=100)
    repo.review_item(item.item_key, "good", now=100)

    profile = str(uuid4())
    repo.sync.activate(profile, "https://sync.example")
    repo.sync.activate(profile, "https://sync.example")
    event, = repo.sync.pending()
    assert event["schedule"]["due_at"] == 259300
    assert event["schedule"]["streak"] == 1
    assert event["card"]["meanings"] == ["细胞"]
    assert "private.pdf" not in str(event)
    assert "confidential" not in str(event)


def test_reopen_keeps_offline_operations_and_readd_has_new_identity(tmp_path):
    path = tmp_path / "learning.sqlite3"
    repo = LearningRepository(path)
    repo.sync.activate(str(uuid4()), "https://sync.example")
    repo.toggle_learning_item("cell", "word", {}, now=100)
    item, = repo.due_learning_items(now=100)
    repo.review_item(item.item_key, "good", now=100)
    repo.toggle_learning_item("cell", "word", {}, now=101)
    repo.toggle_learning_item("cell", "word", {}, now=102)

    events = LearningRepository(path).sync.pending()
    put, review, remove, readd = events
    assert [op["kind"] for op in events] == ["put", "review", "remove", "put"]
    assert put["instance_id"] == review["instance_id"] == remove["instance_id"]
    assert readd["instance_id"] != put["instance_id"]
    assert put["round_id"] == review["round_id"]
    assert readd["schedule"]["due_at"] == 102


def test_mobile_cloze_only_uses_notes_with_word_only_provenance():
    payload = {"ai_note": {"examples": [{"sentence": "The cell divided.", "translation": "细胞分裂了。"}]}}
    item = LearningItem("key", "cell", "word", payload, streak=1)
    assert card_content(card_fields(item, include_pdf=False), item.streak)[2] is False
    item.payload["ai_note_scope"] = "word_only"
    front, answer, cloze = card_content(card_fields(item, include_pdf=False), item.streak)
    assert (front, answer, cloze) == ("The ____ divided.", "cell\n\n细胞分裂了。", True)
    item.context = "The cell divided."
    assert "divided" not in str(card_fields(item, include_pdf=False))
