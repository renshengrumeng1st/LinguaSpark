"""HTTP client for the optional desktop-to-WeChat review service."""

from hashlib import sha256
import hmac
import json
import re
import secrets
from urllib.parse import urlsplit

import requests


DEVICE_SECRET_KEY = "review_sync_desktop"


class SyncError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def pair_qr_url(origin: str, code: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{12}", code):
        raise ValueError("无法识别配对码。")
    return f"{sync_origin(origin)}/#pair={code.lower()}"


def sync_origin(value: str) -> str:
    value = value.strip().rstrip("/")
    try:
        url = urlsplit(value)
        url.port
    except ValueError:
        raise ValueError("请输入有效的同步服务地址。") from None
    loopback = url.hostname in {"localhost", "127.0.0.1", "::1"}
    valid_path = not url.path or re.fullmatch(r"(?:/[a-zA-Z0-9_-]+)+", url.path)
    if (not url.hostname or url.username is not None or url.password is not None
            or not valid_path or url.query or url.fragment
            or (url.scheme != "https" and not (loopback and url.scheme == "http"))):
        raise ValueError("请输入 HTTPS 同步服务地址。开发时可使用本机 HTTP 地址。")
    return value


class ReviewSyncClient:
    def __init__(self, store, secrets):
        self.store = store
        self.secrets = secrets

    @staticmethod
    def _post(origin: str, path: str, *, payload=None, token=None) -> dict:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            response = requests.post(origin + path, json=payload, headers=headers, timeout=(4, 8),
                                     allow_redirects=False)
        except requests.RequestException:
            raise SyncError("暂时无法连接同步服务，联网后会重试。") from None
        errors = {
            ("/v1/pairs/finish", 410): "配对码已过期，请重新生成。",
            ("/v1/pairs/status", 410): "配对码已过期，请重新生成。",
            ("/v1/sync", 401): "桌面同步凭证已失效，请重新绑定。",
        }
        if response.status_code != 200:
            message = errors.get((path, response.status_code), "同步服务暂时无法完成请求。")
            if path in ("/v1/pairs/finish", "/v1/pairs/status") and response.status_code in (409, 410, 422):
                try:
                    detail = response.json().get("detail")
                except (ValueError, AttributeError):
                    detail = None
                if isinstance(detail, str) and detail:
                    message = detail
            raise SyncError(message, response.status_code)
        try:
            result = response.json()
            if isinstance(result, dict):
                return result
        except ValueError:
            pass
        raise SyncError("同步服务返回了无法读取的结果。")

    def make_pair(self, origin: str, *, restore: bool = False) -> dict:
        origin = sync_origin(origin)
        config = self.store.config()
        if config and config["origin"] and config["origin"] != origin:
            raise ValueError("请先使用「更换地址」验证新的同步服务地址。")
        if restore:
            self.store.check_restore_available()
        return self._post(origin, "/v1/pairs", payload={
            "installation_id": self.store.installation_id(), "mode": "restore" if restore else "bind",
        })

    def pair_status(self, origin: str, secret: str) -> dict:
        return self._post(sync_origin(origin), "/v1/pairs/status", token=secret)

    def finish_pair(self, origin: str, secret: str, verification_code: str, *, restore: bool = False) -> None:
        origin = sync_origin(origin)
        if not re.fullmatch(r"[0-9]{6}", verification_code):
            raise ValueError("请输入手机上显示的 6 位核对码。")
        config = self.store.config()
        if config and config["origin"] and config["origin"] != origin:
            raise ValueError("同步服务地址已变更，请重新生成配对码。")
        if restore:
            self.store.check_restore_available()
        result = self._post(origin, "/v1/pairs/finish", token=secret, payload={
            "verification_code": verification_code, "expected_profile_id": config["profile_id"] if config else None,
        })
        self.store.activate(result["profile_id"], origin, restore=restore)
        self.secrets.set(DEVICE_SECRET_KEY, secret)

    def change_origin(self, origin: str) -> None:
        origin = sync_origin(origin)
        config = self.store.config()
        token = self.secrets.get(DEVICE_SECRET_KEY)
        if not config or not config["profile_id"] or not token:
            raise ValueError("请先绑定电脑，再更换服务地址。")
        if config["origin"] == origin:
            return
        nonce = secrets.token_hex(32)
        profile, installation = config["profile_id"], config["installation_id"]
        msg = json.dumps(["linguaspark-origin-v1", profile, installation, origin, nonce],
                         ensure_ascii=True, separators=(",", ":")).encode("ascii")
        expected = hmac.new(sha256(token.encode("utf-8")).digest(), msg, "sha256").hexdigest()
        try:
            result = self._post(origin, "/v1/desktop/address-proof", payload={
                "profile_id": profile, "installation_id": installation, "origin": origin, "nonce": nonce,
            })
        except SyncError as exc:
            raise SyncError("新地址验证失败，请检查 HTTPS、地址迁移配置和当前绑定。") from exc
        proof = result.get("proof")
        if not isinstance(proof, str) or not proof.isascii() or not hmac.compare_digest(proof, expected):
            raise SyncError("新地址无法证明它是当前已绑定的同步服务。")
        self.store.change_origin(config, origin)

    def sync_once(self) -> tuple[bool, bool]:
        config = self.store.config()
        token = self.secrets.get(DEVICE_SECRET_KEY)
        if not config or not config["origin"] or not token:
            return False, False
        if config["restoring"]:
            after = config["restore_after"]
            page = self._post(config["origin"], "/v1/desktop/restore", payload={"after": after}, token=token)
            return self.store.accept_restore_page(page, expected_after=after), True
        operations = self.store.pending()
        result = self._post(config["origin"], "/v1/sync",
                            payload={"cursor": config["cursor"], "operations": operations}, token=token)
        changed = self.store.accept(result)
        return changed, result["more"] or bool(self.store.pending(1))
