"""Persistent desktop sync state. All local operations share the learning transaction."""

from contextlib import contextmanager
import json
from uuid import uuid4

from learning_assistant.domain.review import ReviewSchedule
from learning_assistant.domain.review_cards import card_fields


@contextmanager
def write_transaction(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        yield


class ReviewSyncStore:
    def __init__(self, repository):
        self.repository = repository

    @property
    def db(self):
        return self.repository._connection()

    def initialize(self):
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS review_sync_config (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                installation_id TEXT NOT NULL,
                profile_id TEXT,
                origin TEXT,
                cursor INTEGER NOT NULL DEFAULT 0,
                restoring INTEGER NOT NULL DEFAULT 0,
                restore_after TEXT
            );
            CREATE TABLE IF NOT EXISTS review_sync_cards (
                item_key TEXT PRIMARY KEY REFERENCES learning_items(item_key) ON DELETE CASCADE,
                instance_id TEXT NOT NULL UNIQUE,
                round_id TEXT NOT NULL,
                cloud_version INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS review_sync_outbox (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                instance_id TEXT NOT NULL,
                payload TEXT NOT NULL,
                local_log_id INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_review_sync_pending_card
                ON review_sync_outbox(instance_id);
        """)
        # Existing desktop databases predate paginated cloud recovery.
        with write_transaction(self.db):
            columns = {column["name"] for column in self.db.execute("PRAGMA table_info(review_sync_config)")}
            if "restoring" not in columns:
                self.db.execute("ALTER TABLE review_sync_config ADD COLUMN restoring INTEGER NOT NULL DEFAULT 0")
            if "restore_after" not in columns:
                self.db.execute("ALTER TABLE review_sync_config ADD COLUMN restore_after TEXT")

    def config(self):
        return self.db.execute("SELECT * FROM review_sync_config WHERE singleton = 1").fetchone()

    def installation_id(self):
        with write_transaction(self.db):
            self.db.execute(
                "INSERT OR IGNORE INTO review_sync_config(singleton, installation_id) VALUES (1, ?)",
                (str(uuid4()),),
            )
            return self.config()["installation_id"]

    def activate(self, profile_id: str, origin: str, *, restore: bool = False):
        self.installation_id()
        with write_transaction(self.db):
            config = self.config()
            if config["profile_id"]:
                if (config["profile_id"], config["origin"]) != (profile_id, origin):
                    raise ValueError("当前词库已经绑定到另一个同步账户或服务地址。")
                if config["restoring"]:
                    # A replacement may have changed earlier pages since this computer last held the credential.
                    self.db.execute("UPDATE review_sync_config SET restore_after = NULL WHERE singleton = 1")
                return
            self.db.execute(
                "UPDATE review_sync_config SET profile_id = ?, origin = ?, restoring = ? WHERE singleton = 1",
                (profile_id, origin, restore),
            )
            if not restore:
                self._queue_unlinked_cards()

    def change_origin(self, expected, origin: str) -> None:
        with write_transaction(self.db):
            result = self.db.execute(
                """UPDATE review_sync_config SET origin = ? WHERE singleton = 1 AND profile_id = ?
                   AND installation_id = ? AND origin = ?""",
                (origin, expected["profile_id"], expected["installation_id"], expected["origin"]),
            )
            if result.rowcount != 1:
                raise ValueError("绑定已变更，请重新验证服务地址。")

    def can_restore(self) -> bool:
        config = self.config()
        if config and config["profile_id"]:
            return bool(config["restoring"])
        return self.db.execute("SELECT 1 FROM learning_items LIMIT 1").fetchone() is None

    def check_restore_available(self) -> None:
        if not self.can_restore():
            raise ValueError("请使用空白桌面词库恢复云端内容。")

    def _queue_unlinked_cards(self):
        for row in self.db.execute("""
            SELECT learning_items.* FROM learning_items
            LEFT JOIN review_sync_cards USING (item_key) WHERE review_sync_cards.item_key IS NULL
        """).fetchall():
            self.record_card(self.repository._learning_item(row))

    def accept_restore_page(self, page: dict, *, expected_after: str | None) -> bool:
        """Persist a recovery page and its continuation together so a restart can resume."""
        with write_transaction(self.db):
            config = self.config()
            if not config["restoring"] or config["restore_after"] != expected_after:
                return False
            next_after = page["next_after"]
            cards = page["cards"]
            if next_after is not None and (
                not cards or next_after == expected_after or next_after != cards[-1]["state"]["instance_id"]
            ):
                raise ValueError("云端恢复页无法继续，请重试。")
            changed = False
            for card in cards:
                changed |= self._restore_card(card["state"], card["content"])
            self.db.execute(
                "UPDATE review_sync_config SET restoring = ?, restore_after = ? WHERE singleton = 1",
                (next_after is not None, next_after),
            )
            if next_after is None:
                self._queue_unlinked_cards()
            return changed

    def _restore_card(self, state: dict, content: dict) -> bool:
        instance = state["instance_id"]
        if self.db.execute("SELECT 1 FROM review_sync_cards WHERE instance_id = ?", (instance,)).fetchone():
            return self._apply_state(state)
        if self._has_pending(instance):
            # This card was intentionally removed locally while recovery was in progress.
            return False
        word = content["word"]
        key = self.repository.stable_key("word", word.casefold())
        if self._card(key):
            # Old cloud cards contain truncated display text. Preserve distinct instances with equal text.
            key = self.repository.stable_key("restored-review", instance)
        note = {"plain_explanation": content["explanation"]}
        if content["sentence"]:
            note["examples"] = [{"sentence": content["sentence"], "translation": content["translation"]}]
        payload = {"dictionary": {"translations": content["meanings"]},
                   "ai_note": note, "ai_note_scope": "word_only"}
        schedule = ReviewSchedule(**state["schedule"])
        staged = self.db.execute("SELECT * FROM learning_items WHERE item_key = ?", (key,)).fetchone()
        if staged is None:
            timestamp = schedule.last_reviewed_at if schedule.last_reviewed_at is not None else schedule.due_at
            self.db.execute(
                """INSERT INTO learning_items(
                    item_key, source_text, query_kind, payload, source_language, target_language,
                    created_at, updated_at, due_at
                ) VALUES (?, ?, 'word', ?, 'en', 'zh-CN', ?, ?, ?)""",
                (key, word, json.dumps(payload, ensure_ascii=False), timestamp, timestamp, schedule.due_at),
            )
        else:
            local = self.repository._learning_item(staged)
            merged = dict(local.payload)
            if not card_fields(local, include_pdf=True)["meanings"]:
                merged["dictionary"] = payload["dictionary"]
            if "ai_note" not in merged:
                merged["ai_note"] = note
                merged["ai_note_scope"] = "word_only"
            self.db.execute("UPDATE learning_items SET payload = ? WHERE item_key = ?",
                            (json.dumps(merged, ensure_ascii=False), key))
        self.db.execute(
            "INSERT INTO review_sync_cards(item_key, instance_id, round_id) VALUES (?, ?, ?)",
            (key, instance, state["round_id"]),
        )
        applied = self._apply_state(state)
        if staged is not None:
            self.repository._record_sync_card(key)
        return applied

    def cursor(self):
        config = self.config()
        return config["cursor"] if config else 0

    def pending(self, limit: int = 50):
        rows = self.db.execute("SELECT payload FROM review_sync_outbox ORDER BY sequence LIMIT ?", (limit,))
        operations = []
        estimated_size = 256
        for row in rows:
            operation = json.loads(row["payload"])
            estimated_size += len(json.dumps(operation, ensure_ascii=True)) + 2
            if operations and estimated_size > 512 * 1024:
                break
            operations.append(operation)
        return operations

    def _card(self, item_key: str):
        return self.db.execute(
            "SELECT * FROM review_sync_cards WHERE item_key = ?", (item_key,)
        ).fetchone()

    def _queue(self, kind: str, instance_id: str, *, local_log_id=None, **fields):
        event_id = str(uuid4())
        event = dict(kind=kind, event_id=event_id, instance_id=instance_id, **fields)
        self.db.execute(
            """INSERT INTO review_sync_outbox(event_id, instance_id, payload, local_log_id)
               VALUES (?, ?, ?, ?)""",
            (event_id, instance_id, json.dumps(event, ensure_ascii=False), local_log_id),
        )
        return event_id

    def record_card(self, item):
        config = self.config()
        if not config or not config["profile_id"]:
            return
        card = self._card(item.item_key)
        if card is None:
            if config["restoring"]:
                return
            instance_id = round_id = str(uuid4())
            self.db.execute("INSERT INTO review_sync_cards(item_key, instance_id, round_id) VALUES (?, ?, ?)",
                            (item.item_key, instance_id, round_id))
        else:
            instance_id, round_id = card["instance_id"], card["round_id"]
        fields = card_fields(item, include_pdf=False)
        fields["word"] = fields["word"][:512]
        fields["meanings"] = [value[:2000] for value in fields["meanings"]]
        for field in ("explanation", "sentence", "translation"):
            fields[field] = fields[field][:4000]
        self._queue("put", instance_id, round_id=round_id, card=fields,
                    schedule=ReviewSchedule.from_item(item).to_dict())

    def record_removal(self, item_key: str):
        card = self._card(item_key)
        if card:
            self._queue("remove", card["instance_id"])

    def record_review(self, item_key: str, rating: str, at: int, log_id: int):
        card = self._card(item_key)
        if card:
            event_id = self._queue("review", card["instance_id"], round_id=card["round_id"],
                                   rating=rating, reviewed_at=at, local_log_id=log_id)
            self.db.execute("UPDATE review_sync_cards SET round_id = ? WHERE item_key = ?", (event_id, item_key))

    def accept(self, result: dict) -> bool:
        """Commit acknowledgements, corrections and the pull cursor together."""
        with write_transaction(self.db):
            cursor = self.cursor()
            if result["cursor"] < cursor:
                raise ValueError("同步游标已过期")
            changed = False
            for receipt in result["receipts"]:
                event_id = receipt["event_id"]
                row = self.db.execute(
                    "SELECT local_log_id FROM review_sync_outbox WHERE event_id = ?", (event_id,)
                ).fetchone()
                if row and row["local_log_id"] and not receipt["applied"]:
                    self.db.execute("DELETE FROM review_logs WHERE id = ?", (row["local_log_id"],))
                self.db.execute("DELETE FROM review_sync_outbox WHERE event_id = ?", (event_id,))
            for change in result["changes"]:
                changed |= self._apply_state(change["state"])
            # Receipts also carry current state for conflicts and for changes past this page.
            for receipt in result["receipts"]:
                if receipt["state"]:
                    changed |= self._apply_state(receipt["state"])
            self.db.execute("UPDATE review_sync_config SET cursor = ? WHERE singleton = 1", (result["cursor"],))
            return changed

    def _has_pending(self, instance_id: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM review_sync_outbox WHERE instance_id = ?", (instance_id,)
        ).fetchone() is not None

    def _apply_state(self, state: dict) -> bool:
        instance_id = state["instance_id"]
        if self._has_pending(instance_id):
            return False
        card = self.db.execute(
            "SELECT * FROM review_sync_cards WHERE instance_id = ?", (instance_id,)
        ).fetchone()
        if card is None or card["cloud_version"] >= state["version"]:
            return False
        item_key = card["item_key"]
        if state["removed"]:
            self.db.execute("DELETE FROM learning_items WHERE item_key = ?", (item_key,))
            return True
        schedule = ReviewSchedule(**state["schedule"])
        self.db.execute(
            """UPDATE learning_items SET due_at = ?, interval_days = ?, streak = ?, lapses = ?,
               last_reviewed_at = ? WHERE item_key = ?""",
            (schedule.due_at, schedule.interval_days, schedule.streak, schedule.lapses,
             schedule.last_reviewed_at, item_key),
        )
        self.db.execute("UPDATE review_sync_cards SET round_id = ?, cloud_version = ? WHERE item_key = ?",
                        (state["round_id"], state["version"], item_key))
        return True
