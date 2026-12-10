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
                cursor INTEGER NOT NULL DEFAULT 0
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

    def config(self):
        return self.db.execute("SELECT * FROM review_sync_config WHERE singleton = 1").fetchone()

    def installation_id(self):
        with write_transaction(self.db):
            self.db.execute(
                "INSERT OR IGNORE INTO review_sync_config(singleton, installation_id) VALUES (1, ?)",
                (str(uuid4()),),
            )
            return self.config()["installation_id"]

    def activate(self, profile_id: str, origin: str):
        self.installation_id()
        with write_transaction(self.db):
            config = self.config()
            if config["profile_id"]:
                if (config["profile_id"], config["origin"]) != (profile_id, origin):
                    raise ValueError("当前词库已经绑定到另一个同步账户或服务地址。")
                return
            self.db.execute(
                "UPDATE review_sync_config SET profile_id = ?, origin = ? WHERE singleton = 1",
                (profile_id, origin),
            )
            for row in self.db.execute("SELECT * FROM learning_items"):
                self.record_card(self.repository._learning_item(row))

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

    def _apply_state(self, state: dict) -> bool:
        instance_id = state["instance_id"]
        if state["removed"] or self.db.execute(
            "SELECT 1 FROM review_sync_outbox WHERE instance_id = ?", (instance_id,)
        ).fetchone():
            return False
        card = self.db.execute(
            "SELECT * FROM review_sync_cards WHERE instance_id = ?", (instance_id,)
        ).fetchone()
        if card is None or card["cloud_version"] >= state["version"]:
            return False
        item_key = card["item_key"]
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
