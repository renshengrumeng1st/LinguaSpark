"""Tray sync dialog and single background worker."""

from concurrent.futures import ThreadPoolExecutor
import logging
import re

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication, QDialog, QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QPushButton, QVBoxLayout, QWidget,
)
from qrcode import QRCode

from learning_assistant.services.review_sync import DEVICE_SECRET_KEY, SyncError, pair_qr_url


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
        self.resize(540, 265)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="review-sync")
        self.job = None
        self.pair_secret = None
        self.requires_pairing = False

        self.poll = QTimer(self)
        self.poll.setInterval(100)
        self.poll.timeout.connect(self._finish_job)
        self.timer = QTimer(self)
        self.timer.setInterval(30_000)
        self.timer.timeout.connect(self.sync_now)
        self.pair_expiry = QTimer(self, singleShot=True)
        self.pair_expiry.timeout.connect(self._expire_pair)

        config = client.store.config()
        origin = config["origin"] if config else None
        self.origin = QLineEdit(origin or "")
        self.origin.setPlaceholderText("https://review.example.com")
        self.origin.setReadOnly(bool(origin))
        self.change_address = QPushButton("更换地址")
        self.change_address.clicked.connect(self._change_origin)
        self.code = QLineEdit()
        self.code.setReadOnly(True)
        self.code.setPlaceholderText("也可以在手机上手动输入")
        self.qr = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        self.qr.setAccessibleName("手机复习配对二维码")
        self.qr.hide()
        self.verification_display = QLabel()
        self.verification_display.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.verification = QLineEdit()
        self.verification.setPlaceholderText("输入手机上显示的 6 位数字")
        self.verification.setMaxLength(6)
        self.verification.textChanged.connect(self._refresh_buttons)
        self.verification_panel = QWidget()
        verify_form = QFormLayout(self.verification_panel)
        verify_form.setContentsMargins(0, 0, 0, 0)
        verify_form.addRow("电脑核对码", self.verification_display)
        verify_form.addRow("手机核对码", self.verification)
        self.verification_panel.hide()

        self.status = QLabel("生成配对码后，用手机扫码或手动输入。")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.generate = QPushButton("生成配对码")
        self.restore = QPushButton("恢复云端词库")
        self.copy_code = QPushButton("复制配对码")
        self.inspect = QPushButton("查看核对码")
        self.finish = QPushButton("完成绑定")
        self.sync_button = QPushButton("立即同步")
        self.generate.clicked.connect(lambda: self._generate(restore=False))
        self.restore.clicked.connect(lambda: self._generate(restore=True))
        self.copy_code.clicked.connect(lambda: QApplication.clipboard().setText(self.code.text()))
        self.inspect.clicked.connect(self._inspect_pair)
        self.finish.clicked.connect(self._finish_pair)
        self.sync_button.clicked.connect(self.sync_now)

        address = QHBoxLayout()
        address.addWidget(self.origin, 1)
        address.addWidget(self.change_address)
        form = QFormLayout()
        form.addRow("同步服务地址", address)
        form.addRow("配对码", self.code)
        actions = QHBoxLayout()
        for button in (self.generate, self.restore, self.copy_code, self.sync_button):
            actions.addWidget(button)
        confirmation = QHBoxLayout()
        confirmation.addWidget(self.inspect)
        confirmation.addWidget(self.finish)
        confirmation.addStretch()
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addLayout(actions)
        layout.addWidget(self.qr)
        layout.addWidget(self.verification_panel)
        layout.addLayout(confirmation)
        layout.addWidget(self.status)
        layout.addStretch()
        self._refresh_buttons()
        self.timer.start()
        QTimer.singleShot(1500, self, self.sync_now)

    def _refresh_buttons(self):
        idle = self.job is None
        paired = bool(self.client.secrets.get(DEVICE_SECRET_KEY))
        self.generate.setEnabled(idle)
        self.restore.setEnabled(idle and self.client.store.can_restore())
        self.change_address.setEnabled(idle and paired and not self.pair_secret)
        self.inspect.setEnabled(idle and self.pair_secret is not None)
        self.finish.setEnabled(idle and self.pair_secret is not None and bool(self.verification_display.text())
                               and bool(re.fullmatch(r"[0-9]{6}", self.verification.text())))
        self.copy_code.setEnabled(bool(self.code.text()))
        self.sync_button.setEnabled(idle and paired and not self.requires_pairing)

    def _start(self, label, task, finished):
        if self.job is not None:
            return
        self.job = self.executor.submit(task)
        self.on_success = finished
        if label:
            self.status.setText(label)
        self._refresh_buttons()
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
            self.status.setText(str(exc))
        except Exception:
            logger.exception("Review sync failed")
            self.status.setText("同步暂未完成，请稍后重试。")
        self._refresh_buttons()

    def _clear_pair(self):
        self.pair_expiry.stop()
        self.pair_secret = None
        self.code.clear()
        self.qr.clear()
        self.qr.hide()
        self.verification.clear()
        self.verification_display.clear()
        self.verification_panel.hide()

    def _expire_pair(self):
        self._clear_pair()
        self.status.setText("配对码已过期，请重新生成。")
        self._refresh_buttons()

    def _generate(self, *, restore: bool):
        origin = self.origin.text()
        self._clear_pair()

        def show_code(pair):
            self.pair_origin, self.pair_restore = origin, restore
            self.pair_secret = pair["secret"]
            self.code.setText(pair["code"])
            self.qr.setPixmap(qr_pixmap(pair_qr_url(origin, pair["code"])))
            self.qr.show()
            self.pair_expiry.start(int(pair["expires_in"]) * 1000)
            self.status.setText("在微信小程序内扫码，或用手机相机打开网页验证页。也可手动输入配对码。"
                                "手机确认后，点「查看核对码」。")

        self._start("正在生成配对码…", lambda: self.client.make_pair(origin, restore=restore), show_code)

    def _inspect_pair(self):
        origin, secret = self.pair_origin, self.pair_secret

        def inspected(result):
            if self.pair_secret != secret:
                return
            if not result["claimed"]:
                self.status.setText("等待手机确认配对。")
                return
            code = result["verification_code"]
            if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
                raise ValueError("同步服务未返回有效核对码。")
            self.verification_display.setText(code)
            self.verification_panel.show()
            self.verification.setFocus()
            hint = "请核对两端的数字，在此输入手机显示的数字。"
            if result["replaces_desktop"]:
                hint += "完成后旧电脑的同步凭证将失效。"
            self.status.setText(hint)

        self._start("正在检查手机确认状态…", lambda: self.client.pair_status(origin, secret), inspected)

    def _finish_pair(self):
        origin, secret, restore = self.pair_origin, self.pair_secret, self.pair_restore
        entered = self.verification.text()
        if entered != self.verification_display.text():
            self.status.setText("两端核对码不一致，请核对手机上显示的数字。")
            return

        def paired(_result):
            self.requires_pairing = False
            self.origin.setText(self.client.store.config()["origin"])
            self.origin.setReadOnly(True)
            self._clear_pair()
            self.sync_now()

        self._start("正在确认配对…",
                    lambda: self.client.finish_pair(origin, secret, entered, restore=restore), paired)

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
                self.status.setText("复习进度已同步。")

        config = self.client.store.config()
        label = "正在恢复云端词库…" if config and config["restoring"] else "正在同步复习进度…"
        self._start(None if self.pair_secret else label, self.client.sync_once, synced)

    def shutdown(self):
        self.timer.stop()
        self.poll.stop()
        self.pair_expiry.stop()
        self.executor.shutdown(wait=False, cancel_futures=True)
