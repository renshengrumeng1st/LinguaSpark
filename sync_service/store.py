"""Transactional persistence for one desktop and its linked WeChat account."""

from hashlib import sha256
import hmac
import json
import secrets
from uuid import uuid4

from sqlalchemy import (
    BigInteger, Boolean, Column, ForeignKey, Index, JSON, MetaData, String, Table,
    func, select, update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from learning_assistant.domain.models import ReviewRating
from learning_assistant.domain.review import ReviewSchedule, advance_review
from learning_assistant.domain.review_cards import card_content


metadata = MetaData()
accounts = Table(
    "review_accounts", metadata,
    Column("id", String(36), primary_key=True),
    Column("openid", String(128), nullable=False, unique=True),
    Column("installation_id", String(36), unique=True),
    Column("desktop_token_hash", String(64), unique=True),
    Column("sequence", BigInteger, nullable=False),
)
sessions = Table(
    "review_phone_sessions", metadata,
    Column("token_hash", String(64), primary_key=True),
    Column("account_id", ForeignKey("review_accounts.id"), nullable=False),
    Column("expires_at", BigInteger, nullable=False, index=True),
)
pairs = Table(
    "review_pairs", metadata,
    Column("code_hash", String(64), primary_key=True),
    Column("secret_hash", String(64), nullable=False, unique=True),
    Column("installation_id", String(36), nullable=False),
    Column("account_id", ForeignKey("review_accounts.id")),
    Column("expires_at", BigInteger, nullable=False, index=True),
    Column("finished", Boolean, nullable=False),
    Column("mode", String(8), server_default="bind", nullable=False),
    Column("verification_code", String(6)),
    Column("previous_installation_id", String(36)),
    Column("previous_desktop_token_hash", String(64)),
)
cards = Table(
    "review_cards", metadata,
    Column("account_id", ForeignKey("review_accounts.id"), primary_key=True),
    Column("instance_id", String(36), primary_key=True),
    Column("version", BigInteger, nullable=False),
    Column("round_id", String(36)),
    Column("content", JSON),
    Column("schedule", JSON),
    Column("due_at", BigInteger),
    Column("removed", Boolean, nullable=False),
)
Index("idx_review_cards_due", cards.c.account_id, cards.c.removed, cards.c.due_at, cards.c.instance_id)
Index("idx_review_cards_version", cards.c.account_id, cards.c.version)
events = Table(
    "review_events", metadata,
    Column("account_id", ForeignKey("review_accounts.id"), primary_key=True),
    Column("event_id", String(36), primary_key=True),
    Column("instance_id", String(36), nullable=False),
    Column("fingerprint", String(64), nullable=False),
    Column("result", JSON, nullable=False),
)


class StoreError(Exception):
    def __init__(self, status: int, detail: str):
        self.status, self.detail = status, detail


def token_hash(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


class ReviewStore:
    def __init__(self, db, now: int):
        self.db, self.now = db, now

    def login(self, openid: str) -> str:
        insert = sqlite_insert if self.db.dialect.name == "sqlite" else pg_insert
        self.db.execute(insert(accounts).values(id=str(uuid4()), openid=openid, sequence=0)
                        .on_conflict_do_nothing(index_elements=[accounts.c.openid]))
        account = self.db.scalar(select(accounts.c.id).where(accounts.c.openid == openid))
        token = secrets.token_urlsafe(32)
        self.db.execute(sessions.delete().where(sessions.c.expires_at <= self.now))
        self.db.execute(sessions.insert().values(token_hash=token_hash(token), account_id=account,
                                                expires_at=self.now + 30 * 86400))
        return token

    def phone(self, token: str) -> str:
        account = self.db.scalar(select(sessions.c.account_id).where(
            sessions.c.token_hash == token_hash(token), sessions.c.expires_at > self.now,
        ))
        if account is None:
            raise StoreError(401, "微信登录已失效，请重新登录")
        return account

    def lock_account(self, account: str):
        # Serialize changes and cursor reads per account. UPDATE also locks SQLite in integration tests.
        return self.db.execute(update(accounts).where(accounts.c.id == account)
                               .values(sequence=accounts.c.sequence).returning(accounts)).mappings().one()

    def desktop(self, token: str) -> str:
        digest = token_hash(token)
        account = self.db.scalar(select(accounts.c.id).where(accounts.c.desktop_token_hash == digest))
        if account is None or self.lock_account(account)["desktop_token_hash"] != digest:
            raise StoreError(401, "桌面端需要重新绑定")
        return account

    def start_pair(self, installation: str, mode: str) -> dict:
        code, secret = secrets.token_hex(6), secrets.token_urlsafe(32)
        self.db.execute(pairs.delete().where(pairs.c.expires_at <= self.now))
        self.db.execute(pairs.insert().values(
            code_hash=token_hash(code), secret_hash=token_hash(secret), mode=mode,
            installation_id=installation, expires_at=self.now + 300, finished=False,
        ))
        return {"code": code, "secret": secret, "expires_in": 300}

    def _active_pair(self, match):
        return self.db.execute(select(pairs).where(match, pairs.c.expires_at > self.now)).mappings().first()

    def _phone_pair(self, match, account):
        pair = self._active_pair(match)
        if not pair or pair["account_id"] not in (None, account):
            raise StoreError(409, "配对码已使用或过期")
        return pair

    @staticmethod
    def _pair_details(pair, previous_installation: str | None) -> dict:
        return {
            "mode": pair["mode"],
            "replaces_desktop": previous_installation not in (None, pair["installation_id"]),
        }

    def _pair_proposal(self, account: str, current, pair) -> dict:
        if pair["account_id"] == account:
            return self._pair_details(pair, pair["previous_installation_id"])
        details = self._pair_details(pair, current["installation_id"])
        if details["replaces_desktop"] and pair["mode"] != "restore":
            raise StoreError(409, "此账户已有电脑绑定，请在新电脑上选择恢复云端词库")
        owner = self.db.scalar(select(accounts.c.id).where(accounts.c.installation_id == pair["installation_id"]))
        if owner not in (None, account):
            raise StoreError(409, "此桌面词库已经关联到另一个账户")
        return details

    def inspect_pair(self, account: str, code: str) -> dict:
        pair = self._phone_pair(pairs.c.code_hash == token_hash(code.lower()), account)
        current = self.db.execute(select(accounts).where(accounts.c.id == account)).mappings().one()
        return self._pair_proposal(account, current, pair)

    def claim(self, account: str, code: str, confirm_replace: bool) -> dict:
        current = self.lock_account(account)
        match = pairs.c.code_hash == token_hash(code.lower())
        pair = self._phone_pair(match, account)
        details = self._pair_proposal(account, current, pair)
        if pair["account_id"] == account:
            return dict(details, verification_code=pair["verification_code"])
        if details["replaces_desktop"] and not confirm_replace:
            raise StoreError(409, "请在手机端确认替换旧电脑")
        verification = f"{secrets.randbelow(1_000_000):06d}"
        claimed = self.db.execute(update(pairs).where(match, pairs.c.account_id.is_(None)).values(
            account_id=account, verification_code=verification,
            previous_installation_id=current["installation_id"],
            previous_desktop_token_hash=current["desktop_token_hash"],
        )).rowcount
        if not claimed:
            raise StoreError(409, "配对码已使用或过期")
        return dict(details, verification_code=verification)

    def _desktop_pair(self, match):
        pair = self._active_pair(match)
        if not pair:
            raise StoreError(410, "配对码已过期")
        return pair

    def pair_status(self, secret: str) -> dict:
        pair = self._desktop_pair(pairs.c.secret_hash == token_hash(secret))
        details = self._pair_details(pair, pair["previous_installation_id"])
        return dict(details, claimed=pair["account_id"] is not None, verification_code=pair["verification_code"])

    def finish_pair(self, secret: str, verification_code: str, expected_profile_id: str | None) -> str:
        digest = token_hash(secret)
        match = pairs.c.secret_hash == digest
        pair = self._desktop_pair(match)
        if not pair["account_id"]:
            raise StoreError(409, "请先在手机上确认配对")
        account = pair["account_id"]
        if expected_profile_id is not None and account != expected_profile_id:
            raise StoreError(409, "手机账号与本机已绑定的账号不一致")
        current = self.lock_account(account)
        pair = self._desktop_pair(match)
        if not secrets.compare_digest(pair["verification_code"] or "", verification_code):
            raise StoreError(409, "核对码不一致，请按手机上显示的内容重新输入")
        if pair["finished"]:
            if current["desktop_token_hash"] != digest:
                raise StoreError(410, "桌面凭证已撤销")
            return account
        if (current["installation_id"], current["desktop_token_hash"]) != (
                pair["previous_installation_id"], pair["previous_desktop_token_hash"]):
            raise StoreError(409, "电脑绑定已发生变化，请重新生成配对码")
        self.db.execute(update(accounts).where(accounts.c.id == account)
                        .values(desktop_token_hash=digest, installation_id=pair["installation_id"]))
        self.db.execute(update(pairs).where(match).values(finished=True))
        return account

    def revoke_desktop(self, account: str):
        current = self.lock_account(account)
        self.db.execute(update(accounts).where(accounts.c.id == account).values(desktop_token_hash=None))
        self.db.execute(pairs.delete().where(
            (pairs.c.account_id == account) | (pairs.c.installation_id == current["installation_id"])
        ))

    def address_proof(self, profile: str, installation: str, origin: str, nonce: str) -> str:
        digest = self.db.scalar(select(accounts.c.desktop_token_hash).where(
            accounts.c.id == profile, accounts.c.installation_id == installation,
        ))
        if not digest:
            raise StoreError(404, "新地址无法确认当前绑定")
        message = json.dumps(["linguaspark-origin-v1", profile, installation, origin, nonce],
                             ensure_ascii=True, separators=(",", ":")).encode("ascii")
        return hmac.digest(bytes.fromhex(digest), message, "sha256").hex()

    def restore(self, account: str, after: str | None) -> dict:
        page_size = 30
        query = select(cards).where(cards.c.account_id == account, cards.c.removed.is_(False))
        if after is not None:
            query = query.where(cards.c.instance_id > after)
        rows = self.db.execute(query.order_by(cards.c.instance_id).limit(page_size + 1)).mappings().all()
        page = rows[:page_size]
        return {
            "cards": [{"state": self._state(row), "content": row["content"]} for row in page],
            "next_after": page[-1]["instance_id"] if len(rows) > page_size else None,
        }

    def _condition(self, account: str, instance: str):
        return (cards.c.account_id == account) & (cards.c.instance_id == instance)

    @staticmethod
    def _state(card):
        if card is None:
            return None
        return {name: card[name] for name in ("instance_id", "version", "round_id", "schedule", "removed")}

    def _find(self, account: str, instance: str):
        return self.db.execute(select(cards).where(self._condition(account, instance))).mappings().first()

    def _write(self, account: str, instance: str, current, **fields):
        version = self.db.scalar(
            update(accounts).where(accounts.c.id == account).values(sequence=accounts.c.sequence + 1)
            .returning(accounts.c.sequence)
        )
        if current is None:
            statement = cards.insert().values(account_id=account, instance_id=instance)
        else:
            statement = update(cards).where(self._condition(account, instance))
        return self.db.execute(statement.values(version=version, **fields)
                               .returning(cards)).mappings().one()

    def apply(self, account: str, event: dict) -> dict:
        instance, event_id = event["instance_id"], event["event_id"]
        fingerprint = token_hash(json.dumps(event, sort_keys=True, ensure_ascii=False))
        prior = self.db.execute(select(events.c.fingerprint, events.c.result).where(
            events.c.account_id == account, events.c.event_id == event_id,
        )).mappings().first()
        if prior:
            if prior["fingerprint"] != fingerprint:
                raise StoreError(409, "该操作编号已被使用")
            return prior["result"]

        current = self._find(account, instance)
        kind = event["kind"]
        applied = False
        if kind == "put" and current is None:
            schedule = event["schedule"]
            current = self._write(account, instance, current, content=event["card"], removed=False,
                                  schedule=schedule, due_at=schedule["due_at"], round_id=event["round_id"])
            applied = True
        elif kind == "put" and not current["removed"]:
            current = self._write(account, instance, current, content=event["card"])
            applied = True
        elif kind == "remove" and (current is None or not current["removed"]):
            current = self._write(account, instance, current, removed=True, content=None, schedule=None,
                                  due_at=None, round_id=None)
            applied = True
        elif kind == "review" and current and not current["removed"]:
            # Online ratings use the server clock; offline ratings keep the original time up to server now.
            timestamp = min(event.get("reviewed_at", self.now), self.now)
            if current["round_id"] == event["round_id"] and current["due_at"] <= timestamp:
                schedule = advance_review(ReviewSchedule(**current["schedule"]),
                                          ReviewRating(event["rating"]), timestamp).to_dict()
                current = self._write(account, instance, current, round_id=event_id,
                                      schedule=schedule, due_at=schedule["due_at"])
                applied = True

        # Retain retry identity without copying old card text into the event ledger.
        result = dict(event_id=event_id, applied=applied, state=self._state(current))
        self.db.execute(events.insert().values(account_id=account, event_id=event_id, instance_id=instance,
                                               fingerprint=fingerprint, result=result))
        return result

    def exchange(self, account: str, operations: list[dict], cursor: int) -> dict:
        receipts = [self.apply(account, event) for event in operations]
        for event, receipt in zip(operations, receipts, strict=True):
            receipt["state"] = self._state(self._find(account, event["instance_id"]))
        rows = self.db.execute(select(cards).where(
            cards.c.account_id == account, cards.c.version > cursor,
        ).order_by(cards.c.version).limit(101)).mappings().all()
        page = rows[:100]
        return dict(receipts=receipts, changes=[{"state": self._state(card)} for card in page],
                    cursor=page[-1]["version"] if page else cursor, more=len(rows) > 100)

    def due(self, account: str) -> dict:
        due = (cards.c.account_id == account) & (cards.c.removed.is_(False)) & (cards.c.due_at <= self.now)
        row = self.db.execute(select(cards, func.count().over().label("total")).where(due)
                              .order_by(cards.c.due_at, cards.c.instance_id).limit(1)).mappings().first()
        if row is None:
            return {"cards": [], "total": 0}
        front, answer, cloze = card_content(row["content"], row["schedule"]["streak"])
        card = dict(instance_id=row["instance_id"], round_id=row["round_id"],
                    front=front, answer=answer, cloze=cloze)
        return {"cards": [card], "total": row["total"]}
