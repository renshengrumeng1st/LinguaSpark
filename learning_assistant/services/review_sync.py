"""HTTP client for the optional desktop-to-WeChat review service."""

import re
from urllib.parse import urlsplit

import requests


DEVICE_SECRET_KEY = "review_sync_desktop"


class SyncError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def sync_origin(value: str) -> str:
    value = value.strip().rstrip("/")
    try:
        url = urlsplit(value)
        url.port
    except ValueError:
        raise ValueError("请输入有效的同步服务地址。") from None
    loopback = url.hostname in {"localhost", "127.0.0.1", "::1"}
    valid_path = not url.path or re.fullmatch(r"(?:/[a-zA-Z0-9_-]+)+", url.path)
    if (not url.hostname or url.username or url.password or not valid_path or url.query or url.fragment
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
            ("/v1/sync", 401): "桌面同步凭证已失效，请重新绑定。",
        }
        if response.status_code != 200:
            message = errors.get((path, response.status_code), "同步服务暂时无法完成请求。")
            if path == "/v1/pairs/finish" and response.status_code == 409:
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

    def make_pair(self, origin: str) -> dict:
        origin = sync_origin(origin)
        config = self.store.config()
        if config and config["origin"] and config["origin"] != origin:
            raise ValueError("当前词库已经关联到另一个同步服务地址。")
        return self._post(origin, "/v1/pairs", payload={"installation_id": self.store.installation_id()})

    def finish_pair(self, origin: str, secret: str) -> None:
        origin = sync_origin(origin)
        result = self._post(origin, "/v1/pairs/finish", token=secret)
        self.store.activate(result["profile_id"], origin)
        self.secrets.set(DEVICE_SECRET_KEY, secret)

    def sync_once(self) -> tuple[bool, bool]:
        config = self.store.config()
        token = self.secrets.get(DEVICE_SECRET_KEY)
        if not config or not config["origin"] or not token:
            return False, False
        operations = self.store.pending()
        result = self._post(config["origin"], "/v1/sync",
                            payload={"cursor": config["cursor"], "operations": operations}, token=token)
        changed = self.store.accept(result)
        return changed, result["more"] or bool(self.store.pending(1))
