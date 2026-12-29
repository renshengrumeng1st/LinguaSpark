"""Tray sync dialog and single background worker."""

from concurrent.futures import ThreadPoolExecutor
import logging
import re
from urllib.parse import urlsplit

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication, QDialog, QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QMessageBox, QPushButton, QVBoxLayout,
)
from qrcode import QRCode

from learning_assistant.services.review_sync import (
    DEVICE_SECRET_KEY, WEB_ACTIVE_KEY, SyncError, pair_qr_url, sync_origin, web_qr_url,
)


logger = logging.getLogger(__name__)


def qr_pixmap(url: str) -> QPixmap:
    code = QRCode(box_size=1, border=4)
    code.add_data(url)
    code.make(fit=True)
    matrix = code.get_matrix()
    size = len(matrix)
    image = QImage(size, size, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.white)
    for y, row in enumerate(matrix):
        for x, dark in enumerate(row):
            if dark:
                image.setPixelColor(x, y, Qt.GlobalColor.black)
    side = size * max(2, 210 // size)
    return QPixmap.fromImage(image).scaled(side, side)


class ReviewSyncDialog(QDialog):
    updated = Signal()

    def __init__(self, client):
        super().__init__()
        self.client = client
        self.setWindowTitle("手机复习同步")
        self.resize(480, 210)
        self.setMinimumWidth(420)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="review-sync")
        self.job = None
        self.pair_secret = None
        self.web_link = False
        self.requires_pairing = False
        self.web_expired = False

        self.poll = QTimer(self)
        self.poll.setInterval(100)
        self.poll.timeout.connect(self._finish_job)
        self.timer = QTimer(self)
        self.timer.setInterval(30_000)
        self.timer.timeout.connect(self.sync_now)
        self.pair_expiry = QTimer(self, singleShot=True)
        self.pair_expiry.timeout.connect(self._expire_pair)
        self.pair_status_timer = QTimer(self, interval=1500)
        self.pair_status_timer.timeout.connect(self._inspect_pair)

        config = client.store.config()
        origin = config["origin"] if config else None
        self.title = QLabel(objectName="title")
        self.step = QLabel(objectName="badge")
        self.guide = QLabel()
        self.guide.setWordWrap(True)
        self.origin = QLineEdit(origin or "")
        self.origin.setAccessibleName("同步服务地址")
        self.origin.setPlaceholderText("粘贴完整地址，例如 https://你的域名/linguaspark")
        self.origin.setReadOnly(bool(origin))
        self.web_path = QPushButton("补全网页地址")
        self.web_path.setToolTip("在当前地址后加上 /linguaspark")
        self.web_path.clicked.connect(self._add_web_path)
        self.change_address = QPushButton("更换地址")
        self.change_address.clicked.connect(self._change_origin)
        self.code = QLineEdit()
        self.code.setReadOnly(True)
        self.code.setAccessibleName("12 位配对码")
        self.code.setAlignment(Qt.AlignCenter)
        self.qr = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        self.qr.setAccessibleName("手机复习配对二维码")
        self.expires = QLabel(objectName="muted")
        self.verification_display = QLabel(objectName="word", alignment=Qt.AlignCenter)
        self.verification_display.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status = QLabel(objectName="formStatus")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.hide()
        self.generate = QPushButton("生成配对二维码")
        self.restore = QPushButton("恢复小程序词库")
        self.copy_code = QPushButton("复制配对码")
        self.cancel_pair = QPushButton()
        self.finish = QPushButton("数字一致，完成绑定")
        self.sync_button = QPushButton("立即同步")
        self.revoke = QPushButton("撤销手机访问", objectName="danger")
        self.revoke.clicked.connect(self._revoke_web)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        for button in (self.finish, self.sync_button):
            button.setObjectName("primary")
        for button in (self.restore, self.cancel_pair):
            button.setObjectName("ghost")
        self.generate.clicked.connect(lambda: self._generate(restore=False))
        self.restore.clicked.connect(lambda: self._generate(restore=True))
        self.copy_code.clicked.connect(lambda: QApplication.clipboard().setText(self.code.text()))
        self.cancel_pair.clicked.connect(self._cancel_pair)
        self.finish.clicked.connect(self._finish_pair)
        self.sync_button.clicked.connect(self.sync_now)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(14)
        header = QHBoxLayout()
        header.addWidget(self.title, 1)
        header.addWidget(self.step)
        layout.addLayout(header)
        layout.addWidget(self.guide)
        address = QHBoxLayout()
        address.addWidget(self.origin, 1)
        address.addWidget(self.web_path)
        address.addWidget(self.change_address)
        layout.addLayout(address)

        self.scan_panel = QFrame(objectName="card")
        scan = QHBoxLayout(self.scan_panel)
        scan.setContentsMargins(14, 14, 14, 14)
        scan.setSpacing(16)
        scan.addWidget(self.qr)
        manual = QVBoxLayout()
        manual.addStretch()
        self.expires.setAlignment(Qt.AlignCenter)
        manual.addWidget(self.expires)
        manual.addSpacing(6)
        self.manual_hint = QLabel("或在手机输入配对码", alignment=Qt.AlignCenter)
        self.manual_hint.setWordWrap(True)
        manual.addWidget(self.manual_hint)
        manual.addWidget(self.code)
        manual.addWidget(self.copy_code)
        manual.addStretch()
        scan.addLayout(manual, 1)
        layout.addWidget(self.scan_panel)
        layout.addWidget(self.verification_display)
        layout.addWidget(self.status)
        actions = QHBoxLayout()
        actions.addWidget(self.restore)
        actions.addWidget(self.cancel_pair)
        actions.addWidget(self.revoke)
        actions.addStretch()
        for button in (self.generate, self.finish, self.sync_button):
            actions.addWidget(button)
        layout.addLayout(actions)
        self.origin.textChanged.connect(self._address_edited)
        pending = self.client.pending_web_link()
        if pending:
            self.pair_origin, self.pair_secret = pending
            self.origin.setText(self.pair_origin)
            self.web_link = True
            self.guide.setText("正在检查上次扫码结果，也可以取消后重新生成二维码。")
            self.pair_status_timer.start()
        self._refresh_ui()
        self.timer.start()
        QTimer.singleShot(1500, self, self.sync_now)

    def _set_status(self, text="", *, error=False):
        if self.status.text() == text and not error:
            return
        self.status.setText(text)
        self.status.setVisible(bool(text))
        self.status.setProperty("state", "error" if error else "")
        self.status.style().polish(self.status)

    def _address_edited(self):
        self._set_status()
        self._refresh_ui()

    def _web_address(self):
        return self.origin.text().strip().rstrip("/").endswith("/linguaspark")

    def _fit_height(self):
        self.layout().activate()
        self.resize(self.width(), self.layout().totalHeightForWidth(self.width()))

    def _update_path_option(self):
        # A self-hosted service can legitimately live at the root.
        try:
            root = not urlsplit(sync_origin(self.origin.text())).path
        except ValueError:
            root = False
        editable = not self.origin.isReadOnly() and not self.pair_secret
        self.web_path.setVisible(root and editable)
        if editable:
            if self._web_address():
                self.guide.setText("点「生成二维码」，用微信扫一扫或手机相机扫码，直接开始复习。")
            elif root:
                self.guide.setText("网页版地址还缺 /linguaspark？点「补全网页地址」即可。")
            else:
                self.guide.setText("填写手机网页首页或小程序「电脑同步」显示的完整地址。")

    def _add_web_path(self):
        self.origin.setText(sync_origin(self.origin.text()) + "/linguaspark")

    def _refresh_ui(self):
        idle = self.job is None
        configured = bool(self.client.secrets.get(DEVICE_SECRET_KEY))
        paired = configured and not self.requires_pairing
        pairing = self.pair_secret is not None
        checking = bool(self.verification_display.text())
        web_active = paired and bool(self.client.secrets.get(WEB_ACTIVE_KEY))
        if self.web_link:
            title, step = ("检查手机授权" if self.qr.pixmap().isNull() else "用微信扫一扫或手机相机扫码"), ""
        elif checking:
            title, step = "核对手机上的 6 位数字", "3 / 3"
        elif pairing:
            title, step = "用手机扫码并确认", "2 / 3"
        elif paired:
            title, step = "词库已连接", ""
            self.guide.setText("电脑会自动同步词卡和复习进度。")
        elif self.origin.isReadOnly() and self._web_address():
            title, step = "检查电脑绑定", ""
            self.guide.setText("请确认当前词库、电脑凭证和服务地址一致。")
        elif self.origin.isReadOnly():
            title, step = "重新配对手机", "1 / 3"
            self.guide.setText("请用原来的手机账号重新配对。")
        else:
            title, step = "填写同步地址", ""
        self.title.setText(title)
        self.step.setText(step)
        self.step.setVisible(bool(step))
        self.origin.setVisible(not pairing)
        self.origin.setEnabled(idle or self.origin.isReadOnly())
        self._update_path_option()
        self.web_path.setEnabled(idle)
        self.scan_panel.setVisible(pairing and not checking and not self.qr.pixmap().isNull())
        self.code.setVisible(not self.web_link)
        self.copy_code.setVisible(not self.web_link)
        self.manual_hint.setText("仅限一次，请勿转发" if self.web_link else "或在手机输入配对码")
        self.verification_display.setVisible(checking)
        self.cancel_pair.setVisible(pairing)
        self.cancel_pair.setText("取消二维码" if self.web_link else ("数字不一致，取消" if checking else "取消配对"))
        self.cancel_pair.setEnabled(idle)
        self.generate.setVisible(not pairing)
        self.generate.setText("生成二维码" if paired or self._web_address() else "生成配对二维码")
        style = "ghost" if paired else "primary"
        if self.generate.objectName() != style:
            self.generate.setObjectName(style)
            self.generate.style().polish(self.generate)
        self.generate.setEnabled(idle)
        self.restore.setVisible(not pairing and not paired and not self._web_address()
                                and bool(self.origin.text().strip()) and self.client.store.can_restore())
        self.restore.setEnabled(idle)
        self.change_address.setVisible(configured and not pairing)
        self.change_address.setEnabled(idle and configured and not pairing)
        self.finish.setVisible(checking)
        self.finish.setEnabled(idle and checking)
        self.sync_button.setVisible(paired and not pairing)
        self.sync_button.setEnabled(idle and paired and not pairing)
        self.revoke.setVisible(web_active and not pairing)
        self.revoke.setEnabled(idle)
        self._fit_height()

    def _start(self, label, task, finished):
        if self.job is not None:
            return
        self.job = self.executor.submit(task)
        self.on_success = finished
        if label:
            self._set_status(label)
        self._refresh_ui()
        self.poll.start()

    def _finish_job(self):
        if not self.job or not self.job.done():
            return
        self.poll.stop()
        job, self.job = self.job, None
        try:
            self.on_success(job.result())
        except (SyncError, ValueError) as exc:
            if isinstance(exc, SyncError) and exc.status == 401:
                self.requires_pairing = True
            if isinstance(exc, SyncError) and exc.status == 410:
                self._clear_pair()
            elif self.web_expired and self.client.secrets.get(DEVICE_SECRET_KEY):
                self._clear_pair()
                self._set_status("二维码已过期，未能确认扫码结果。联网后可撤销手机访问。", error=True)
                self._refresh_ui()
                return
            self._set_status(str(exc), error=True)
        except Exception:
            logger.exception("Review sync failed")
            self._set_status("同步暂未完成，请稍后重试。", error=True)
        self._refresh_ui()

    def _clear_pair(self):
        self.pair_expiry.stop()
        self.pair_status_timer.stop()
        self.pair_secret = None
        self.web_link = False
        self.web_expired = False
        self.code.clear()
        self.qr.clear()
        self.verification_display.clear()

    def _cancel_pair(self):
        if self.web_link:
            self._check_web_link(cancel=True)
            return
        self._clear_pair()
        self._set_status()
        self._refresh_ui()

    def _expire_pair(self):
        if self.web_link:
            self.qr.clear()
            self.web_expired = True
            self._check_web_link()
            return
        self._clear_pair()
        self._set_status("配对码已过期，请重新生成。", error=True)
        self._refresh_ui()

    def _generate(self, *, restore: bool):
        try:
            origin = sync_origin(self.origin.text())
        except ValueError:
            self._set_status("请粘贴完整的同步地址，包含 https:// 和服务路径。", error=True)
            self.origin.setFocus()
            self._refresh_ui()
            return
        self._clear_pair()

        def show_code(pair):
            self.pair_origin, self.pair_restore = origin, restore
            self.web_link = pair.get("mode") == "web"
            url = web_qr_url(origin, pair["ticket"]) if self.web_link else pair_qr_url(origin, pair["code"])
            self.qr.setPixmap(qr_pixmap(url))
            seconds = int(pair["expires_in"])
            self.expires.setText(f"{seconds // 60} 分钟内有效" if seconds % 60 == 0 else f"{seconds} 秒内有效")
            self.pair_secret = pair["secret"]
            self.code.setText(pair.get("code", ""))
            self.pair_expiry.start(seconds * 1000)
            self.pair_status_timer.start()
            if self.web_link:
                due = self.client.store.repository.due_learning_count()
                self.guide.setText(f"本机有 {due} 张待复习。扫码即可查看并评分，无需确认。")
            elif origin.endswith("/linguaspark-mini"):
                self.guide.setText("在小程序「电脑同步」中点「扫描二维码」，再点「确认配对」。")
            else:
                self.guide.setText("用手机相机或小程序「电脑同步」扫码，再点「确认配对」。")
            self._set_status()

        reauthorize = self.requires_pairing
        self._start("正在生成二维码…",
                    lambda: self.client.make_pair(origin, restore=restore, reauthorize=reauthorize), show_code)

    def _inspect_pair(self):
        if self.web_link:
            self._check_web_link()
            return
        if not self.pair_secret or not self.isVisible():
            return
        origin, secret = self.pair_origin, self.pair_secret

        def inspected(result):
            if self.pair_secret != secret:
                return
            self._set_status()
            if not result["claimed"]:
                return
            code = result["verification_code"]
            if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
                raise ValueError("同步服务未返回有效核对码。")
            self.pair_status_timer.stop()
            self.verification_display.setText(code)
            hint = "两端数字完全一致时，才可完成绑定。"
            if self.pair_restore:
                hint += "绑定后会恢复云端词库。"
            if result["replaces_desktop"]:
                hint += "旧电脑将停止同步。"
            self.guide.setText(hint)

        self._start(None, lambda: self.client.pair_status(origin, secret), inspected)

    def _check_web_link(self, *, cancel=False):
        origin, secret = self.pair_origin, self.pair_secret

        def checked(result):
            if result["claimed"]:
                self.requires_pairing = False
                self._clear_pair()
                self.origin.setReadOnly(True)
                self.origin.setText(origin)
                self.sync_now()
            elif cancel:
                self._clear_pair()
                self._set_status("二维码已取消。")
            else:
                self._set_status()

        self._start("正在取消…" if cancel else None,
                    lambda: self.client.web_link_status(origin, secret, cancel=cancel), checked)

    def _revoke_web(self):
        if QMessageBox.question(
            self, "撤销手机访问", "所有已登录的手机网页将退出，未使用的二维码也会失效。词库和复习进度会保留。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) == QMessageBox.Yes:
            self._start("正在撤销…", self.client.revoke_web_access,
                        lambda _: self._set_status("已撤销手机访问。需要时可重新生成二维码。"))

    def _finish_pair(self):
        code = self.verification_display.text()
        if not self.pair_secret or not code:
            return
        origin, secret, restore = self.pair_origin, self.pair_secret, self.pair_restore

        def paired(_result):
            self.requires_pairing = False
            self.origin.setText(self.client.store.config()["origin"])
            self.origin.setReadOnly(True)
            self._clear_pair()
            self.sync_now()

        self._start("正在确认配对…",
                    lambda: self.client.finish_pair(origin, secret, code, restore=restore), paired)

    def _change_origin(self):
        address, accepted = QInputDialog.getText(
            self, "更换同步地址", "新的同步服务地址", text=self.origin.text()
        )
        if not accepted:
            return

        def changed(_result):
            self.origin.setText(self.client.store.config()["origin"])
            self.sync_now()

        self._start("正在验证新地址…", lambda: self.client.change_origin(address), changed)

    def sync_now(self):
        if self.requires_pairing or not self.client.secrets.get(DEVICE_SECRET_KEY):
            return

        def synced(result):
            changed, more = result
            if changed:
                self.updated.emit()
            if more:
                QTimer.singleShot(0, self, self.sync_now)
            elif not self.pair_secret:
                self._set_status("复习进度已同步。")

        config = self.client.store.config()
        label = "正在恢复云端词库…" if config and config["restoring"] else "正在同步复习进度…"
        self._start(None if self.pair_secret else label, self.client.sync_once, synced)

    def shutdown(self):
        self.timer.stop()
        self.poll.stop()
        self.pair_expiry.stop()
        self.pair_status_timer.stop()
        self.executor.shutdown(wait=False, cancel_futures=True)
