"""Tray sync dialog and single background worker."""

from concurrent.futures import ThreadPoolExecutor
import logging

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout,
)

from learning_assistant.services.review_sync import DEVICE_SECRET_KEY, SyncError


logger = logging.getLogger(__name__)


class ReviewSyncDialog(QDialog):
    updated = Signal()

    def __init__(self, client):
        super().__init__()
        self.client = client
        self.setWindowTitle("手机复习同步")
        self.resize(460, 240)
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

        config = client.store.config()
        origin = config["origin"] if config else None
        self.origin = QLineEdit(origin or "")
        self.origin.setPlaceholderText("https://review.example.com")
        self.origin.setReadOnly(bool(origin))
        self.code = QLineEdit()
        self.code.setReadOnly(True)
        self.code.setPlaceholderText("生成后在手机小程序中输入")
        self.status = QLabel("在小程序首页输入配对码，然后点击电脑上的「完成绑定」。")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.generate = QPushButton("生成配对码")
        self.copy_code = QPushButton("复制配对码")
        self.finish = QPushButton("完成绑定")
        self.sync_button = QPushButton("立即同步")
        self.generate.clicked.connect(self._generate)
        self.copy_code.clicked.connect(lambda: QApplication.clipboard().setText(self.code.text()))
        self.finish.clicked.connect(self._finish_pair)
        self.sync_button.clicked.connect(self.sync_now)
        form = QFormLayout()
        form.addRow("同步服务地址", self.origin)
        form.addRow("配对码", self.code)
        buttons = QHBoxLayout()
        for button in (self.generate, self.copy_code, self.finish, self.sync_button):
            buttons.addWidget(button)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addLayout(buttons)
        layout.addWidget(self.status)
        layout.addStretch()
        self._refresh_buttons()
        self.timer.start()
        QTimer.singleShot(1500, self, self.sync_now)

    def _refresh_buttons(self):
        idle = self.job is None
        self.generate.setEnabled(idle)
        self.finish.setEnabled(idle and self.pair_secret is not None)
        self.copy_code.setEnabled(bool(self.code.text()))
        self.sync_button.setEnabled(idle and not self.requires_pairing
                                    and bool(self.client.secrets.get(DEVICE_SECRET_KEY)))

    def _start(self, label, task, finished):
        if self.job is not None:
            return
        self.job = self.executor.submit(task)
        self.on_success = finished
        self.status.setText(label)
        self._refresh_buttons()
        self.poll.start()

    def _finish_job(self):
        if not self.job or not self.job.done():
            return
        self.poll.stop()
        job, self.job = self.job, None
        try:
            result = job.result()
            self.on_success(result)
        except (SyncError, ValueError) as exc:
            if isinstance(exc, SyncError) and exc.status == 401:
                self.requires_pairing = True
            if isinstance(exc, SyncError) and exc.status == 410:
                self.pair_secret = None
                self.code.clear()
            self.status.setText(str(exc))
        except Exception:
            logger.exception("Review sync failed")
            self.status.setText("同步暂未完成，请稍后重试。")
        self._refresh_buttons()

    def _generate(self):
        origin = self.origin.text()
        self.code.clear()
        self.pair_secret = None

        def show_code(pair):
            self.pair_origin = origin
            self.pair_secret = pair["secret"]
            self.code.setText(pair["code"])
            self.status.setText("在手机小程序中输入配对码。配对码 5 分钟内有效。")

        self._start("正在生成配对码…", lambda: self.client.make_pair(origin), show_code)

    def _finish_pair(self):
        origin, secret = self.pair_origin, self.pair_secret

        def paired(_result):
            self.requires_pairing = False
            self.origin.setText(self.client.store.config()["origin"])
            self.origin.setReadOnly(True)
            self.code.clear()
            self.pair_secret = None
            self.sync_now()

        self._start("正在确认配对…", lambda: self.client.finish_pair(origin, secret), paired)

    def sync_now(self):
        if self.requires_pairing or not self.client.secrets.get(DEVICE_SECRET_KEY):
            return

        def synced(result):
            changed, more = result
            if changed:
                self.updated.emit()
            if more:
                QTimer.singleShot(0, self, self.sync_now)
            else:
                self.status.setText("复习进度已同步。")

        self._start("正在同步复习进度…", self.client.sync_once, synced)

    def shutdown(self):
        self.timer.stop()
        self.poll.stop()
        self.executor.shutdown(wait=False, cancel_futures=True)
