"""Manage individually invited browser accounts from the server command line."""

import argparse
import os
import re
import secrets
import sys
from uuid import uuid4

from sqlalchemy import create_engine, select, update
from sqlalchemy.exc import IntegrityError

from sync_service.store import ReviewStore, StoreError, accounts, pairs, sessions, token_hash, web_members


ACTIONS = ("create", "rotate", "revoke", "adopt-preview")


def provision_account(db, action: str, name: str) -> str | None:
    if action not in ACTIONS:
        raise ValueError("未知的管理操作")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", name):
        raise ValueError("账号名仅限 1–64 位英文字母、数字、点、下划线或连字符")

    name = name.lower()
    member = web_members.c.name == name
    account = db.scalar(select(web_members.c.account_id).where(member))
    key = None if action == "revoke" else "lsw_" + secrets.token_urlsafe(32)
    digest = token_hash(key) if key else None

    if action in ("rotate", "revoke"):
        if account is None:
            raise StoreError(404, "网页账号不存在")
        ReviewStore(db, 0).lock_account(account)
        db.execute(update(web_members).where(member).values(login_key_hash=digest))
        _invalidate_web_access(db, account)
        return key

    if account is not None:
        raise StoreError(409, "该网页账号已存在")
    if action == "create":
        account = str(uuid4())
        db.execute(accounts.insert().values(id=account, openid="web:" + account, sequence=0))
    else:
        account = db.scalar(select(accounts.c.id).where(accounts.c.openid == "browser-preview"))
        if account is None:
            raise StoreError(404, "未找到可迁移的旧预览账号")
        old = ReviewStore(db, 0).lock_account(account)
        if old["openid"] != "browser-preview":
            raise StoreError(409, "旧预览账号已经迁移")
        _invalidate_web_access(db, account)
        db.execute(update(accounts).where(accounts.c.id == account).values(openid="web:" + account))
    db.execute(web_members.insert().values(name=name, account_id=account, login_key_hash=digest))
    return key


def _invalidate_web_access(db, account: str) -> None:
    db.execute(sessions.delete().where(sessions.c.account_id == account))
    # Claims made by now-revoked users should not finish a later device replacement.
    db.execute(pairs.delete().where(pairs.c.account_id == account))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="管理 LinguaSpark 网页账号")
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("name", help="管理员用来识别此账号的名称")
    args = parser.parse_args(argv)
    url = os.environ.get("LINGUASPARK_DATABASE_URL")
    if not url:
        print("请设置 LINGUASPARK_DATABASE_URL", file=sys.stderr)
        return 1

    engine = create_engine(url)
    try:
        with engine.begin() as db:
            issued = provision_account(db, args.action, args.name)
    except (StoreError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except IntegrityError:
        print("账号已存在或发生并发变更，请核对账号名后重试", file=sys.stderr)
        return 1
    finally:
        engine.dispose()

    if issued is not None:
        print(issued)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
