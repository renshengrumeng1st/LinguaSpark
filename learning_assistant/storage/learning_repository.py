"""SQLite persistence for cache, history, favorites, and timings."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from learning_assistant.core.paths import app_data_dir
from learning_assistant.domain.models import LearningItem, ReviewRating
from learning_assistant.domain.pdf_models import PdfAnnotation, PdfTextSelection
from learning_assistant.domain.review import ReviewSchedule, advance_review
from learning_assistant.storage.review_sync import ReviewSyncStore, write_transaction


PDF_ANNOTATION_COLORS = ("yellow", "green", "pink")
_REVIEWABLE = """(
    NOT EXISTS (SELECT 1 FROM review_sync_config WHERE restoring = 1)
    OR EXISTS (SELECT 1 FROM review_sync_cards WHERE review_sync_cards.item_key = learning_items.item_key)
)"""


class LearningRepository:
    def __init__(self, database_path: str | Path | None = None):
        self.path = Path(database_path) if database_path else app_data_dir() / "learning.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._initialize()
        self.sync = ReviewSyncStore(self)
        self.sync.initialize()

    def _connection(self) -> sqlite3.Connection:
        connection = getattr(self._local, "connection", None)
        if connection is None:
            connection = sqlite3.connect(self.path, timeout=5)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute("PRAGMA foreign_keys=ON")
            self._local.connection = connection
        return connection

    def _initialize(self) -> None:
        db = self._connection()
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS ai_cache (
                cache_key TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS query_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_text TEXT NOT NULL,
                query_kind TEXT NOT NULL,
                result_json TEXT NOT NULL,
                source_language TEXT NOT NULL,
                target_language TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS favorites (
                item_key TEXT PRIMARY KEY,
                source_text TEXT NOT NULL,
                query_kind TEXT NOT NULL,
                payload TEXT NOT NULL,
                context TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS request_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider_id TEXT NOT NULL,
                query_kind TEXT NOT NULL,
                first_byte_ms INTEGER,
                total_ms INTEGER NOT NULL,
                success INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS learning_items (
                item_key TEXT PRIMARY KEY,
                source_text TEXT NOT NULL,
                query_kind TEXT NOT NULL,
                payload TEXT NOT NULL,
                context TEXT NOT NULL DEFAULT '',
                source_language TEXT NOT NULL,
                target_language TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                due_at INTEGER NOT NULL,
                interval_days INTEGER NOT NULL DEFAULT 0,
                streak INTEGER NOT NULL DEFAULT 0,
                lapses INTEGER NOT NULL DEFAULT 0,
                last_reviewed_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS review_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_key TEXT NOT NULL REFERENCES learning_items(item_key) ON DELETE CASCADE,
                rating TEXT NOT NULL,
                reviewed_at INTEGER NOT NULL,
                previous_due_at INTEGER NOT NULL,
                next_due_at INTEGER NOT NULL,
                interval_days INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pdf_annotations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_key TEXT NOT NULL,
                page_index INTEGER NOT NULL,
                start_index INTEGER NOT NULL,
                end_index INTEGER NOT NULL,
                selected_text TEXT NOT NULL,
                color TEXT NOT NULL,
                bounds_json TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                UNIQUE(document_key, page_index, start_index, end_index)
            );
            CREATE INDEX IF NOT EXISTS idx_history_created ON query_history(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_metrics_provider ON request_metrics(provider_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_learning_due ON learning_items(due_at);
            CREATE INDEX IF NOT EXISTS idx_review_item ON review_logs(item_key, reviewed_at DESC);
            CREATE INDEX IF NOT EXISTS idx_pdf_annotations_document
            ON pdf_annotations(document_key, page_index);
            """
        )
        db.commit()

    @staticmethod
    def stable_key(*parts: Any) -> str:
        material = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def get_ai_cache(self, key: str) -> dict[str, Any] | None:
        row = self._connection().execute(
            "SELECT payload FROM ai_cache WHERE cache_key = ?", (key,)
        ).fetchone()
        if not row:
            return None
        try:
            value = json.loads(row["payload"])
            return value if isinstance(value, dict) else None
        except json.JSONDecodeError:
            return None

    def put_ai_cache(self, key: str, payload: dict[str, Any]) -> None:
        self._connection().execute(
            "INSERT OR REPLACE INTO ai_cache(cache_key, payload, created_at) VALUES (?, ?, ?)",
            (key, json.dumps(payload, ensure_ascii=False), int(time.time())),
        )
        self._connection().commit()

    def add_history(
        self,
        source_text: str,
        query_kind: str,
        result: dict[str, Any],
        source_language: str,
        target_language: str,
    ) -> None:
        db = self._connection()
        latest = db.execute("SELECT id, source_text, query_kind, source_language, target_language, result_json FROM query_history ORDER BY id DESC LIMIT 1").fetchone()
        if latest and (latest["source_text"], latest["query_kind"], latest["source_language"], latest["target_language"]) == (source_text[:4000], query_kind, source_language, target_language):
            try:
                previous = json.loads(latest["result_json"])
            except (ValueError, TypeError):
                previous = {}
            if isinstance(previous, dict):
                result = {**previous, **result}
            db.execute("UPDATE query_history SET result_json = ?, created_at = ? WHERE id = ?",
                       (json.dumps(result, ensure_ascii=False), int(time.time()), latest["id"]))
            db.commit()
            return
        self._connection().execute(
            """INSERT INTO query_history(
                source_text, query_kind, result_json, source_language,
                target_language, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)""",
            (
                source_text[:4000], query_kind,
                json.dumps(result, ensure_ascii=False), source_language,
                target_language, int(time.time()),
            ),
        )
        self._connection().commit()

    def saved_items(self, collection: str = "history", search: str = "", kind: str = "",
                    limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        if collection not in ("history", "favorites"):
            raise ValueError("Unknown saved collection")
        if collection == "history":
            table, identifier, payload = "query_history", "id", "result_json"
        else:
            table, identifier, payload = "favorites", "item_key", "payload"
        where, parameters = [], []
        if search.strip():
            where.append(f"(instr(lower(source_text), lower(?)) > 0 OR instr(lower({payload}), lower(?)) > 0)")
            parameters.extend([search.strip(), search.strip()])
        if kind:
            where.append("query_kind = ?")
            parameters.append(kind)
        clause = " WHERE " + " AND ".join(where) if where else ""
        rows = self._connection().execute(
            f"SELECT *, {identifier} AS identifier FROM {table}{clause} ORDER BY created_at DESC, {identifier} DESC LIMIT ? OFFSET ?",
            (*parameters, max(1, min(int(limit), 1000)), max(0, int(offset))),
        ).fetchall()
        items = []
        for row in rows:
            try:
                value = json.loads(row[payload])
            except (ValueError, TypeError):
                value = {}
            items.append({"identifier": row["identifier"], "source_text": row["source_text"],
                          "query_kind": row["query_kind"], "payload": value if isinstance(value, dict) else {},
                          "created_at": row["created_at"], "context": row["context"] if collection == "favorites" else ""})
        return items

    def delete_saved(self, collection: str, identifier: str | int) -> bool:
        if collection not in ("history", "favorites"):
            raise ValueError("Unknown saved collection")
        table, column = ("query_history", "id") if collection == "history" else ("favorites", "item_key")
        cursor = self._connection().execute(f"DELETE FROM {table} WHERE {column} = ?", (identifier,))
        self._connection().commit()
        return bool(cursor.rowcount)

    def delete_history(self, identifiers: list[int]) -> int:
        """Delete exactly these history rows in a single transaction."""
        identifiers = list(dict.fromkeys(int(value) for value in identifiers))
        if not identifiers:
            return 0
        db = self._connection()
        with db:
            cursor = db.executemany("DELETE FROM query_history WHERE id = ?",
                                    ((value,) for value in identifiers))
        return cursor.rowcount

    def toggle_favorite(
        self, source_text: str, query_kind: str, payload: dict[str, Any], context: str = ""
    ) -> bool:
        key = self.stable_key(query_kind, source_text.casefold())
        db = self._connection()
        exists = db.execute("SELECT 1 FROM favorites WHERE item_key = ?", (key,)).fetchone()
        if exists:
            db.execute("DELETE FROM favorites WHERE item_key = ?", (key,))
            db.commit()
            return False
        db.execute(
            "INSERT INTO favorites VALUES (?, ?, ?, ?, ?, ?)",
            (
                key, source_text, query_kind, json.dumps(payload, ensure_ascii=False),
                context[:2000], int(time.time()),
            ),
        )
        db.commit()
        return True

    def is_favorite(self, source_text: str, query_kind: str) -> bool:
        key = self.stable_key(query_kind, source_text.casefold())
        row = self._connection().execute(
            "SELECT 1 FROM favorites WHERE item_key = ?", (key,)
        ).fetchone()
        return bool(row)

    @staticmethod
    def _learning_item(row: sqlite3.Row) -> LearningItem:
        try:
            payload = json.loads(row["payload"])
        except (TypeError, json.JSONDecodeError):
            payload = {}
        return LearningItem(
            item_key=row["item_key"],
            source_text=row["source_text"],
            query_kind=row["query_kind"],
            payload=payload if isinstance(payload, dict) else {},
            context=row["context"],
            source_language=row["source_language"],
            target_language=row["target_language"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            due_at=row["due_at"],
            interval_days=row["interval_days"],
            streak=row["streak"],
            lapses=row["lapses"],
            last_reviewed_at=row["last_reviewed_at"],
        )

    def toggle_learning_item(
        self,
        source_text: str,
        query_kind: str,
        payload: dict[str, Any],
        context: str = "",
        source_language: str = "en",
        target_language: str = "zh-CN",
        now: int | None = None,
    ) -> bool:
        key = self.stable_key(query_kind, source_text.casefold())
        db = self._connection()
        with write_transaction(db):
            if db.execute("SELECT 1 FROM learning_items WHERE item_key = ?", (key,)).fetchone():
                self.sync.record_removal(key)
                db.execute("DELETE FROM learning_items WHERE item_key = ?", (key,))
                return False
            return self._add_learning_item(source_text, query_kind, payload, context,
                                           source_language, target_language, now)

    def is_learning_item(self, source_text: str, query_kind: str) -> bool:
        key = self.stable_key(query_kind, source_text.casefold())
        return bool(self._connection().execute(
            "SELECT 1 FROM learning_items WHERE item_key = ?", (key,)
        ).fetchone())

    def add_learning_item(
        self,
        source_text: str,
        query_kind: str,
        payload: dict[str, Any],
        context: str = "",
        source_language: str = "en",
        target_language: str = "zh-CN",
        now: int | None = None,
    ) -> bool:
        """Idempotent addition: preserve reviews and enrich missing PDF context."""
        with write_transaction(self._connection()):
            return self._add_learning_item(source_text, query_kind, payload, context,
                                           source_language, target_language, now)

    def _add_learning_item(self, source_text, query_kind, payload, context,
                           source_language, target_language, now):
        key = self.stable_key(query_kind, source_text.casefold())
        timestamp = int(time.time()) if now is None else int(now)
        db = self._connection()
        cursor = db.execute(
            """INSERT OR IGNORE INTO learning_items(
                item_key, source_text, query_kind, payload, context,
                source_language, target_language, created_at, updated_at, due_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (key, source_text, query_kind, json.dumps(payload, ensure_ascii=False),
             context[:2000], source_language, target_language, timestamp, timestamp, timestamp),
        )
        created = cursor.rowcount == 1
        changed = created
        if not created and isinstance(payload.get("pdf_source"), dict):
            row = db.execute("SELECT * FROM learning_items WHERE item_key = ?", (key,)).fetchone()
            existing = self._learning_item(row)
            if not isinstance(existing.payload.get("pdf_source"), dict):
                merged = dict(existing.payload)
                merged["pdf_source"] = payload["pdf_source"]
                note = dict(merged.get("ai_note") or {})
                if not note.get("examples"):
                    note["examples"] = payload.get("ai_note", {}).get("examples", [])
                    merged["ai_note"] = note
                db.execute(
                    "UPDATE learning_items SET payload = ?, context = ?, updated_at = ? WHERE item_key = ?",
                    (json.dumps(merged, ensure_ascii=False), existing.context or context[:2000], timestamp, key),
                )
                changed = True
        if changed:
            self._record_sync_card(key)
        return created

    def _record_sync_card(self, key):
        row = self._connection().execute("SELECT * FROM learning_items WHERE item_key = ?", (key,)).fetchone()
        self.sync.record_card(self._learning_item(row))

    def update_learning_payload(
        self, source_text: str, query_kind: str, payload: dict[str, Any]
    ) -> None:
        key = self.stable_key(query_kind, source_text.casefold())
        db = self._connection()
        with write_transaction(db):
            row = db.execute("SELECT * FROM learning_items WHERE item_key = ?", (key,)).fetchone()
            if row is None:
                return
            previous = self._learning_item(row).payload
            if isinstance(previous.get("pdf_source"), dict):
                payload = dict(payload)
                payload.setdefault("pdf_source", previous["pdf_source"])
                note = dict(payload.get("ai_note") or {})
                if not note.get("examples"):
                    note["examples"] = previous.get("ai_note", {}).get("examples", [])
                    payload["ai_note"] = note
            db.execute(
                "UPDATE learning_items SET payload = ?, updated_at = ? WHERE item_key = ?",
                (json.dumps(payload, ensure_ascii=False), int(time.time()), key),
            )
            self._record_sync_card(key)

    def due_learning_items(
        self, limit: int = 50, now: int | None = None
    ) -> list[LearningItem]:
        timestamp = int(time.time()) if now is None else int(now)
        rows = self._connection().execute(
            f"""SELECT * FROM learning_items
                WHERE due_at <= ? AND {_REVIEWABLE} ORDER BY due_at, created_at LIMIT ?""",
            (timestamp, max(1, int(limit))),
        ).fetchall()
        return [self._learning_item(row) for row in rows]

    def due_learning_count(self, now: int | None = None) -> int:
        timestamp = int(time.time()) if now is None else int(now)
        row = self._connection().execute(
            f"SELECT COUNT(*) AS total FROM learning_items WHERE due_at <= ? AND {_REVIEWABLE}", (timestamp,)
        ).fetchone()
        return int(row["total"])

    def review_item(
        self,
        item_key: str,
        rating: ReviewRating | str,
        now: int | None = None,
        *,
        expected: LearningItem | None = None,
    ) -> LearningItem:
        rating = ReviewRating(rating)
        timestamp = int(time.time()) if now is None else int(now)
        db = self._connection()
        with write_transaction(db):
            row = db.execute(f"SELECT * FROM learning_items WHERE item_key = ? AND {_REVIEWABLE}",
                             (item_key,)).fetchone()
            if not row:
                raise KeyError(item_key)
            current = self._learning_item(row)
            previous = ReviewSchedule.from_item(current)
            if expected is not None and (current.due_at > timestamp or current.created_at != expected.created_at
                                         or previous != ReviewSchedule.from_item(expected)):
                raise KeyError(item_key)
            schedule = advance_review(previous, rating, timestamp)
            db.execute(
                """UPDATE learning_items SET due_at = ?, interval_days = ?, streak = ?,
                   lapses = ?, last_reviewed_at = ?, updated_at = ? WHERE item_key = ?""",
                (schedule.due_at, schedule.interval_days, schedule.streak, schedule.lapses,
                 timestamp, timestamp, item_key),
            )
            log = db.execute(
                """INSERT INTO review_logs(
                    item_key, rating, reviewed_at, previous_due_at, next_due_at, interval_days
                ) VALUES (?, ?, ?, ?, ?, ?)""",
                (item_key, rating.value, timestamp, current.due_at, schedule.due_at, schedule.interval_days),
            )
            self.sync.record_review(item_key, rating.value, timestamp, log.lastrowid)
            updated = db.execute("SELECT * FROM learning_items WHERE item_key = ?", (item_key,)).fetchone()
            return self._learning_item(updated)

    def record_metric(
        self,
        provider_id: str,
        query_kind: str,
        first_byte_ms: int | None,
        total_ms: int,
        success: bool,
    ) -> None:
        self._connection().execute(
            "INSERT INTO request_metrics VALUES (NULL, ?, ?, ?, ?, ?, ?)",
            (provider_id, query_kind, first_byte_ms, total_ms, int(success), int(time.time())),
        )
        self._connection().commit()

    @staticmethod
    def _pdf_annotation(row: sqlite3.Row) -> PdfAnnotation:
        try:
            raw_bounds = json.loads(row["bounds_json"])
            bounds = tuple(
                tuple(float(value) for value in bound)
                for bound in raw_bounds
                if isinstance(bound, (list, tuple)) and len(bound) == 4
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            bounds = ()
        return PdfAnnotation(
            id=int(row["id"]),
            document_key=str(row["document_key"]),
            page_index=int(row["page_index"]),
            start_index=int(row["start_index"]),
            end_index=int(row["end_index"]),
            selected_text=str(row["selected_text"]),
            color=str(row["color"]),
            bounds=bounds,
            created_at=int(row["created_at"]),
        )

    def add_pdf_annotation(
        self,
        document_key: str,
        selection: PdfTextSelection,
        color: str,
        now: int | None = None,
    ) -> PdfAnnotation:
        if color not in PDF_ANNOTATION_COLORS:
            allowed = ", ".join(PDF_ANNOTATION_COLORS)
            raise ValueError(f"PDF annotation color must be one of: {allowed}")
        timestamp = int(time.time()) if now is None else int(now)
        db = self._connection()
        db.execute(
            """INSERT INTO pdf_annotations(
                document_key, page_index, start_index, end_index,
                selected_text, color, bounds_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(document_key, page_index, start_index, end_index)
            DO UPDATE SET selected_text = excluded.selected_text,
                          color = excluded.color,
                          bounds_json = excluded.bounds_json,
                          created_at = excluded.created_at""",
            (
                document_key,
                int(selection.page_index),
                int(selection.start_index),
                int(selection.end_index),
                selection.text,
                color,
                json.dumps(selection.bounds, separators=(",", ":")),
                timestamp,
            ),
        )
        db.commit()
        row = db.execute(
            """SELECT * FROM pdf_annotations
               WHERE document_key = ? AND page_index = ?
                 AND start_index = ? AND end_index = ?""",
            (
                document_key,
                int(selection.page_index),
                int(selection.start_index),
                int(selection.end_index),
            ),
        ).fetchone()
        return self._pdf_annotation(row)

    def pdf_annotations(
        self, document_key: str, page_index: int | None = None
    ) -> list[PdfAnnotation]:
        if page_index is None:
            rows = self._connection().execute(
                """SELECT * FROM pdf_annotations WHERE document_key = ?
                   ORDER BY page_index, start_index, id""",
                (document_key,),
            ).fetchall()
        else:
            rows = self._connection().execute(
                """SELECT * FROM pdf_annotations
                   WHERE document_key = ? AND page_index = ?
                   ORDER BY start_index, id""",
                (document_key, int(page_index)),
            ).fetchall()
        return [self._pdf_annotation(row) for row in rows]

    def delete_pdf_annotation(
        self,
        document_key: str,
        page_index: int,
        start_index: int,
        end_index: int,
    ) -> bool:
        cursor = self._connection().execute(
            """DELETE FROM pdf_annotations
               WHERE document_key = ? AND page_index = ?
                 AND start_index = ? AND end_index = ?""",
            (
                document_key,
                int(page_index),
                int(start_index),
                int(end_index),
            ),
        )
        self._connection().commit()
        return cursor.rowcount > 0
