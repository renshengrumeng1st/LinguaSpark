from hashlib import sha256
import hmac
import json
from uuid import uuid4

import pytest

from learning_assistant.core.settings import SecretStore
from learning_assistant.services.review_sync import DEVICE_SECRET_KEY, ReviewSyncClient, SyncError, pair_qr_url, web_qr_url
from learning_assistant.storage.learning_repository import LearningRepository


def test_address_move_verifies_service_before_updating_local_binding(tmp_path, monkeypatch):
    repo = LearningRepository(tmp_path / "learning.sqlite3")
    secrets = SecretStore(tmp_path / "credentials.json")
    desktop = ReviewSyncClient(repo.sync, secrets)
    profile = str(uuid4())
    old = "https://192.0.2.1/linguaspark"
    new = "https://sync.example/linguaspark"
    repo.add_learning_item("seed", "word", {}, now=100)
    repo.sync.activate(profile, old)
    repo.sync.accept({"receipts": [], "changes": [], "cursor": 23})
    pending = repo.sync.pending()
    secrets.set(DEVICE_SECRET_KEY, "existing-desktop-token")
    captured = []

    def post(origin, path, *, payload=None, token=None):
        assert (origin, path, token) == (new, "/v1/desktop/address-proof", None)
        assert payload["origin"] == new
        assert payload["profile_id"] == profile
        assert payload["installation_id"] == repo.sync.installation_id()
        captured.append(payload["nonce"])
        message = json.dumps(
            ["linguaspark-origin-v1", profile, payload["installation_id"], new, payload["nonce"]],
            separators=(",", ":"),
        ).encode("ascii")
        if len(captured) == 1:
            return {"proof": "0" * 64}
        return {"proof": hmac.new(sha256(b"existing-desktop-token").digest(), message, "sha256").hexdigest()}

    monkeypatch.setattr(desktop, "_post", post)
    with pytest.raises(SyncError):
        desktop.change_origin(new)
    assert repo.sync.config()["origin"] == old
    desktop.change_origin(new)
    assert repo.sync.config()["origin"] == new
    assert repo.sync.cursor() == 23
    assert repo.sync.pending() == pending
    assert len(set(captured)) == 2
    assert secrets.get(DEVICE_SECRET_KEY) == "existing-desktop-token"


def test_cloud_restore_resumes_after_reopen_without_uploading_restored_cards(tmp_path):
    path = tmp_path / "learning.sqlite3"
    repo = LearningRepository(path)
    profile = str(uuid4())
    repo.sync.activate(profile, "https://sync.example", restore=True)

    instance = str(uuid4())
    recovered = {
        "state": {
            "instance_id": instance, "version": 32, "round_id": instance, "removed": False,
            "schedule": {"due_at": 7500, "interval_days": 0, "streak": 0, "lapses": 2, "last_reviewed_at": 6900},
        },
        "content": {"word": "seed", "meanings": ["种子"], "explanation": "", "sentence": "", "translation": ""},
    }
    assert repo.sync.accept_restore_page({"cards": [recovered], "next_after": instance}, expected_after=None)
    assert repo.sync.pending() == []

    reopened = LearningRepository(path)
    assert reopened.sync.config()["restore_after"] == instance
    assert reopened.sync.config()["restoring"]
    assert not reopened.sync.accept_restore_page({"cards": [recovered], "next_after": instance}, expected_after=None)
    reopened.add_learning_item("new", "word", {}, now=7000)
    assert reopened.sync.pending() == []
    reopened.sync.accept_restore_page({"cards": [], "next_after": None}, expected_after=instance)
    assert not reopened.sync.config()["restoring"]
    new, = reopened.sync.pending()
    assert new["card"]["word"] == "new"
    item = next(item for item in reopened.due_learning_items(now=7500) if item.source_text == "seed")
    assert item.payload["dictionary"]["translations"] == ["种子"]
    assert (item.due_at, item.last_reviewed_at, item.lapses) == (7500, 6900, 2)


def test_reauthorized_recovery_restarts_scan_and_clears_stale_tombstones(tmp_path):
    repo = LearningRepository(tmp_path / "learning.sqlite3")
    profile, instance = str(uuid4()), str(uuid4())
    origin = "https://sync.example"
    repo.sync.activate(profile, origin, restore=True)
    state = {
        "instance_id": instance, "version": 7, "round_id": instance, "removed": False,
        "schedule": {"due_at": 100, "interval_days": 0, "streak": 0, "lapses": 0, "last_reviewed_at": None},
    }
    card = {"state": state, "content": {
        "word": "seed", "meanings": [], "explanation": "", "sentence": "", "translation": "",
    }}
    repo.sync.accept_restore_page({"cards": [card], "next_after": instance}, expected_after=None)
    assert repo.due_learning_count(now=100) == 1
    # A new credential might follow a different desktop that changed this cloud deck.
    repo.sync.activate(profile, origin, restore=True)
    assert repo.sync.config()["restore_after"] is None
    repo.sync.accept_restore_page({"cards": [], "next_after": None}, expected_after=None)
    reshaped = dict(state, version=8, removed=True, round_id=None, schedule=None)
    assert repo.sync.accept({"receipts": [], "changes": [{"state": reshaped}], "cursor": 8})
    assert repo.due_learning_count(now=100) == 0


def test_local_word_added_during_recovery_is_staged_until_its_cloud_card_arrives(tmp_path):
    repo = LearningRepository(tmp_path / "learning.sqlite3")
    repo.sync.activate(str(uuid4()), "https://sync.example", restore=True)
    repo.add_learning_item("seed", "word", {"dictionary": {"translations": ["本机释义"]}}, now=100)
    key = repo.stable_key("word", "seed")
    assert repo.due_learning_count(now=100) == 0
    with pytest.raises(KeyError):
        repo.review_item(key, "again", now=100)
    instance = str(uuid4())
    card = {
        "state": {"instance_id": instance, "version": 3, "round_id": instance, "removed": False,
                  "schedule": {"due_at": 200, "interval_days": 0, "streak": 0, "lapses": 0,
                               "last_reviewed_at": None}},
        "content": {"word": "seed", "meanings": ["云端释义"], "explanation": "", "sentence": "", "translation": ""},
    }
    assert repo.sync.accept_restore_page({"cards": [card], "next_after": None}, expected_after=None)
    saved, = repo.due_learning_items(now=200)
    assert (saved.due_at, saved.payload["dictionary"]["translations"]) == (200, ["本机释义"])
    operation, = repo.sync.pending()
    assert (operation["instance_id"], operation["card"]["meanings"]) == (instance, ["本机释义"])


def test_restore_entry_refuses_existing_unsynced_vocabulary(tmp_path):
    repo = LearningRepository(tmp_path / "learning.sqlite3")
    repo.add_learning_item("local", "word", {}, now=100)
    desktop = ReviewSyncClient(repo.sync, SecretStore(tmp_path / "credentials.json"))
    with pytest.raises(ValueError, match="空白"):
        desktop.make_pair("https://sync.example", restore=True)


def test_pair_qr_contains_only_origin_and_short_code():
    assert pair_qr_url("https://sync.example/linguaspark/", "AbCDef012345") == (
        "https://sync.example/linguaspark/#pair=abcdef012345"
    )
    with pytest.raises(ValueError):
        pair_qr_url("https://sync.example/linguaspark", "desktop-token-must-not-appear")


def test_web_qr_has_public_marker_but_only_fragment_carries_ticket():
    ticket = "n" * 43
    url = web_qr_url("https://sync.example/linguaspark/", ticket)
    assert url.split("#") == ["https://sync.example/linguaspark/?open=scan", "scan=" + ticket]
    with pytest.raises(ValueError):
        web_qr_url("https://sync.example/linguaspark", "abcdef012345")
