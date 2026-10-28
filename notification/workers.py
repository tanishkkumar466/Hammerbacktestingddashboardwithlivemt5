"""Background notification workers — keep network off the GUI thread."""

from __future__ import annotations

from PySide6.QtCore import QThread, Signal

from . import telegram as telegram_notify
from . import email as email_notify


class TradeEmailWorker(QThread):
    """Send a captured trade report without blocking charts or the live engines."""

    def __init__(self, config, details: str, *, note="", summary="", app_version="", parent=None):
        super().__init__(parent)
        self._config = config
        self._details = details
        self._note = note
        self._summary = summary
        self._version = app_version
        self.result = (False, "Report was not sent.")

    def run(self):
        try:
            self.result = email_notify.send_trade_report(
                self._config, self._details, note=self._note, summary=self._summary,
                app_version=self._version,
            )
        except Exception:
            self.result = (False, "Report could not be sent. Check the SMTP configuration.")


class TelegramTestWorker(QThread):
    """POST a test message without blocking the dashboard."""

    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(self, bot_token: str, chat_id: str, text: str, parent=None):
        super().__init__(parent)
        self._token = bot_token
        self._chat_id = chat_id
        self._text = text

    def run(self):
        try:
            ok, detail = telegram_notify.send_message(
                self._token,
                self._chat_id,
                self._text,
                max_retries=telegram_notify.DEFAULT_MAX_RETRIES,
            )
            if ok:
                self.finished_ok.emit(detail or "sent")
            else:
                self.failed.emit(detail or "unknown error")
        except Exception as e:  # noqa: BLE001
            self.failed.emit(str(e))
