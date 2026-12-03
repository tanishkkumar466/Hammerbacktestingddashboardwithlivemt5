"""Login screen in the app's own look: a full Hammer window at startup, and a lock screen over
the dashboard when the license is refused while it runs."""

from __future__ import annotations

import os
import sys
import threading
from typing import Callable, List, Optional

from PySide6.QtCore import QEvent, QEventLoop, QObject, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from auth.client import HEARTBEAT_SECONDS, OFFLINE_RETRY_SECONDS, AuthError, License, LicenseClient

APP_TITLE = "Hammer \u00b7 XAUUSD Backtest & Live"

_SCREEN_STYLE = """
QWidget#loginScreen { background-color: #F3F5F7; }
QFrame#loginCard { background-color: #FFFFFF; border: 1px solid #DDE1E6; border-radius: 12px; }
QFrame#loginCard QStackedWidget, QFrame#loginCard QStackedWidget > QWidget { background-color: #FFFFFF; }
QLabel#loginTitle { font-size: 22px; font-weight: 700; color: #188038; }
QLabel#loginBrand { font-size: 16px; font-weight: 700; color: #202124; }
QLabel#loginField { font-weight: 600; color: #3C4043; }
"""


def _asset(name: str) -> str:
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def _app_version() -> str:
    try:
        from version import __version__

        return __version__
    except Exception:
        return ""


class _Relay(QObject):
    done = Signal(object, object)


_RELAYS: set = set()


def _in_background(fn: Callable, on_done: Callable) -> None:
    """Run fn() off the GUI thread; on_done(result, error) back on the GUI thread."""
    relay = _Relay()
    _RELAYS.add(relay)

    def finish(result, error):
        _RELAYS.discard(relay)
        on_done(result, error)

    relay.done.connect(finish, Qt.QueuedConnection)

    def work():
        try:
            relay.done.emit(fn(), None)
        except Exception as exc:
            relay.done.emit(None, exc)

    threading.Thread(target=work, daemon=True).start()


def _password_edit(placeholder: str) -> QLineEdit:
    edit = QLineEdit()
    edit.setPlaceholderText(placeholder)
    edit.setEchoMode(QLineEdit.Password)
    return edit


class LoginScreen(QWidget):
    """Full-page login: top bar, centred card (log in / set new password / opening), this computer's ID."""

    logged_in = Signal(object)
    exit_requested = Signal()

    def __init__(self, client: LicenseClient, message: str = "", exit_label: str = "Exit", parent=None):
        super().__init__(parent)
        self.client = client
        self._pending_user = ""
        self._pending_password = ""
        self.setObjectName("loginScreen")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(_SCREEN_STYLE)

        top = QFrame()
        top.setObjectName("topBar")
        top_row = QHBoxLayout(top)
        top_row.setContentsMargins(18, 10, 18, 10)
        logo = QLabel()
        pix = QPixmap(_asset("logo.ico"))
        if not pix.isNull():
            logo.setPixmap(pix.scaled(26, 26, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            top_row.addWidget(logo)
        brand = QLabel(APP_TITLE)
        brand.setObjectName("loginBrand")
        top_row.addWidget(brand)
        top_row.addStretch(1)
        version = QLabel(f"v{_app_version()}" if _app_version() else "")
        version.setObjectName("sectionHint")
        top_row.addWidget(version)

        card = QFrame()
        card.setObjectName("loginCard")
        card.setFixedWidth(420)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(32, 28, 32, 28)
        self.pages = QStackedWidget()
        card_layout.addWidget(self.pages)
        self.pages.addWidget(self._build_login_page(exit_label))
        self.pages.addWidget(self._build_change_page())
        self.pages.addWidget(self._build_opening_page())


        middle = QHBoxLayout()
        middle.addStretch(1)
        middle.addWidget(card)
        middle.addStretch(1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 16)
        layout.addWidget(top)
        layout.addStretch(1)
        layout.addLayout(middle)
        layout.addStretch(2)

        if message:
            self._say(self.login_msg, message, error=True)
        QTimer.singleShot(0, self, self.user_edit.setFocus)

    # --- pages --------------------------------------------------------------
    def _field(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setObjectName("loginField")
        return label

    def _message_label(self) -> QLabel:
        label = QLabel("")
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        return label

    def _buttons(self, secondary: QPushButton, primary: QPushButton) -> QHBoxLayout:
        secondary.setObjectName("secondaryButton")
        primary.setDefault(True)
        row = QHBoxLayout()
        row.addWidget(secondary)
        row.addStretch(1)
        row.addWidget(primary)
        return row

    def _build_login_page(self, exit_label: str) -> QWidget:
        page = QWidget()
        col = QVBoxLayout(page)
        col.setContentsMargins(0, 0, 0, 0)
        title = QLabel("Log in to Hammer")
        title.setObjectName("loginTitle")
        hint = QLabel("Use the username and password your admin gave you.")
        hint.setObjectName("sectionHint")
        hint.setWordWrap(True)
        self.user_edit = QLineEdit()
        self.user_edit.setPlaceholderText("username")
        self.pass_edit = _password_edit("password")
        self.key_label = self._field("License key")
        self.key_edit = QLineEdit()
        self.key_edit.setPlaceholderText("paste the license key your admin gave you")
        self.key_label.hide()
        self.key_edit.hide()
        self.login_msg = self._message_label()
        self.login_btn = QPushButton("Log in")
        self.exit_btn = QPushButton(exit_label)
        self.login_btn.clicked.connect(self._login)
        self.exit_btn.clicked.connect(self.exit_requested.emit)
        self.user_edit.returnPressed.connect(self.pass_edit.setFocus)
        self.pass_edit.returnPressed.connect(self._login)
        self.key_edit.returnPressed.connect(self._login)
        for w in (title, hint):
            col.addWidget(w)
        col.addSpacing(14)
        col.addWidget(self._field("Username"))
        col.addWidget(self.user_edit)
        col.addSpacing(6)
        col.addWidget(self._field("Password"))
        col.addWidget(self.pass_edit)
        col.addSpacing(6)
        col.addWidget(self.key_label)
        col.addWidget(self.key_edit)
        col.addWidget(self.login_msg)
        col.addSpacing(8)
        col.addLayout(self._buttons(self.exit_btn, self.login_btn))
        return page

    def _build_change_page(self) -> QWidget:
        page = QWidget()
        col = QVBoxLayout(page)
        col.setContentsMargins(0, 0, 0, 0)
        title = QLabel("Set a new password")
        title.setObjectName("loginTitle")
        hint = QLabel("First login: choose your own password (at least 8 characters).")
        hint.setObjectName("sectionHint")
        hint.setWordWrap(True)
        self.new_edit = _password_edit("new password")
        self.repeat_edit = _password_edit("repeat new password")
        self.change_msg = self._message_label()
        self.save_btn = QPushButton("Save and log in")
        back = QPushButton("Back")
        self.save_btn.clicked.connect(self._save_password)
        back.clicked.connect(lambda: self.pages.setCurrentIndex(0))
        self.new_edit.returnPressed.connect(self.repeat_edit.setFocus)
        self.repeat_edit.returnPressed.connect(self._save_password)
        for w in (title, hint):
            col.addWidget(w)
        col.addSpacing(14)
        col.addWidget(self._field("New password"))
        col.addWidget(self.new_edit)
        col.addSpacing(6)
        col.addWidget(self._field("Repeat new password"))
        col.addWidget(self.repeat_edit)
        col.addWidget(self.change_msg)
        col.addSpacing(8)
        col.addLayout(self._buttons(back, self.save_btn))
        return page

    def _build_opening_page(self) -> QWidget:
        page = QWidget()
        col = QVBoxLayout(page)
        title = QLabel("Opening Hammer\u2026")
        title.setObjectName("loginTitle")
        title.setAlignment(Qt.AlignCenter)
        self.opening_hint = QLabel("")
        self.opening_hint.setObjectName("sectionHint")
        self.opening_hint.setAlignment(Qt.AlignCenter)
        col.addStretch(1)
        col.addWidget(title)
        col.addWidget(self.opening_hint)
        col.addStretch(1)
        return page

    def show_opening(self, username: str) -> None:
        self.opening_hint.setText(f"Logged in as {username}")
        self.pages.setCurrentIndex(2)

    # --- behaviour ----------------------------------------------------------
    def _say(self, label: QLabel, text: str, error: bool) -> None:
        label.setStyleSheet(f"color: {'#C5221F' if error else '#5F6368'};")
        label.setText(text)

    def _set_busy(self, busy: bool) -> None:
        for w in (self.user_edit, self.pass_edit, self.key_edit, self.login_btn, self.new_edit, self.repeat_edit,
                  self.save_btn):
            w.setEnabled(not busy)

    def _login(self) -> None:
        username, password = self.user_edit.text().strip(), self.pass_edit.text()
        key = self.key_edit.text().strip()
        if not username or not password:
            self._say(self.login_msg, "Enter your username and password.", error=True)
            return
        self._set_busy(True)
        self._say(self.login_msg, "Checking\u2026", error=False)
        _in_background(lambda: self.client.login(username, password, key),
                       lambda lic, err: self._login_done(username, password, lic, err))

    def _login_done(self, username: str, password: str, lic, err) -> None:
        self._set_busy(False)
        if err is None:
            self.login_msg.setText("")
            self.logged_in.emit(lic)
            return
        if isinstance(err, AuthError) and err.code == "must_change_password":
            self._pending_user, self._pending_password = username, password
            self.change_msg.setText("")
            self.pages.setCurrentIndex(1)
            self.new_edit.setFocus()
            return
        self.pages.setCurrentIndex(0)
        text = str(err) if isinstance(err, AuthError) else f"Login failed: {err}"
        self._say(self.login_msg, text, error=True)
        if isinstance(err, AuthError) and err.code in ("first_login_needs_server", "bad_license_key"):
            self.key_label.show()
            self.key_edit.show()
            self.key_edit.selectAll()
            self.key_edit.setFocus()
            return
        self.pass_edit.selectAll()
        self.pass_edit.setFocus()

    def _save_password(self) -> None:
        new, repeat = self.new_edit.text(), self.repeat_edit.text()
        if len(new) < 8:
            self._say(self.change_msg, "Use at least 8 characters.", error=True)
            return
        if new != repeat:
            self._say(self.change_msg, "The two passwords differ.", error=True)
            return
        username, old = self._pending_user, self._pending_password
        self._set_busy(True)
        self._say(self.change_msg, "Saving\u2026", error=False)

        def work():
            self.client.change_password(username, old, new)
            return self.client.login(username, new)

        def done(lic, err):
            if isinstance(err, AuthError) and err.code == "weak_password":
                self._set_busy(False)
                self._say(self.change_msg, str(err), error=True)
                return
            self.new_edit.clear()
            self.repeat_edit.clear()
            self._login_done(username, new, lic, err)

        _in_background(work, done)


class LoginWindow(QMainWindow):
    """A full Hammer window (same title, size and place as the dashboard) showing the login.

    Used at startup, and as the lock screen in place of the dashboard when the license is refused.
    """

    closed_without_login = Signal()

    def __init__(self, client: LicenseClient, message: str = "", exit_label: str = "Exit"):
        super().__init__()
        self.license: Optional[License] = None
        self.confirm_close: Optional[Callable[[], bool]] = None
        self._loop: Optional[QEventLoop] = None
        self._handing_over = False
        self.setWindowTitle(f"{APP_TITLE}  v{_app_version()}" if _app_version() else APP_TITLE)
        icon = QIcon(_asset("logo.ico"))
        if not icon.isNull():
            self.setWindowIcon(icon)
        self.screen_widget = LoginScreen(client, message, exit_label)
        self.screen_widget.logged_in.connect(self._on_logged_in)
        self.screen_widget.exit_requested.connect(self.close)
        self.setCentralWidget(self.screen_widget)
        geometry = QSettings("HammerDashboard", "BacktestDashboard").value("window/geometry")
        if geometry is None or not self.restoreGeometry(geometry):
            self.resize(1280, 820)

    def run(self) -> Optional[License]:
        self._loop = QEventLoop()
        self.show()
        self.raise_()
        self.activateWindow()
        self._loop.exec()
        return self.license

    def _on_logged_in(self, lic: License) -> None:
        self.license = lic
        self.screen_widget.show_opening(lic.username)
        if self._loop is not None:
            self._loop.quit()

    def close_when_dashboard_shows(self) -> None:
        """Keep this window up until the dashboard window appears, so there is no empty gap."""
        self._handing_over = True
        app = QApplication.instance()
        app._hammer_login_window = self  # the app-wide event filter must not outlive this window
        app.installEventFilter(self)

    def eventFilter(self, obj, event):
        if (self._handing_over and event.type() == QEvent.Show and isinstance(obj, QMainWindow)
                and obj is not self):
            self._handing_over = False
            QApplication.instance().removeEventFilter(self)
            QTimer.singleShot(0, self._finish_handover)
        return False

    def _finish_handover(self) -> None:
        self.close()
        app = QApplication.instance()
        if getattr(app, "_hammer_login_window", None) is self:
            app._hammer_login_window = None

    def closeEvent(self, event):
        if self.license is None and self.confirm_close is not None and not self.confirm_close():
            event.ignore()
            return
        super().closeEvent(event)
        if self._loop is not None and self._loop.isRunning():
            self._loop.quit()
        if self.license is None:
            self.closed_without_login.emit()


class LicenseWatch(QObject):
    """Checks in every HEARTBEAT_SECONDS (every OFFLINE_RETRY_SECONDS while the server is off);
    on refusal the dashboard turns into the login screen.

    The dashboard window is hidden; trading authorization is revoked and slot engines stop and a login window
    takes its exact place; after a good login the dashboard comes back as it was.
    """

    def __init__(self, client: LicenseClient, lic: License, interval_ms: int = HEARTBEAT_SECONDS * 1000):
        super().__init__()
        self.client = client
        self.license = lic
        self.lock_window: Optional[LoginWindow] = None
        self._busy = False
        self._access_epoch = 0
        self._hidden: List[QWidget] = []
        self._window: Optional[QMainWindow] = None
        self.timer = QTimer(self)
        self._interval_ms = interval_ms
        self.timer.setInterval(self._next_interval())
        self.timer.timeout.connect(self._tick)
        self.timer.start()

    def _publish_access(self, lic):
        app = QApplication.instance()
        if app is None or getattr(app, "_hammer_license_watch", None) is not self:
            return
        from auth.access import set_session_token
        set_session_token(lic.token if lic is not None else "")
        if app is not None:
            for window in app.topLevelWidgets():
                apply = getattr(window, "_apply_access_policy", None)
                if callable(apply):
                    apply()

    def _tick(self) -> None:
        if self._busy or self.lock_window is not None:
            return
        self._busy = True
        epoch, lic = self._access_epoch, self.license
        def complete(fresh, err):
            if epoch == self._access_epoch:
                self._tick_done(fresh, err)
        _in_background(lambda: self.client.heartbeat(lic), complete)

    def _next_interval(self) -> int:
        if self.license.offline:
            return min(self._interval_ms, OFFLINE_RETRY_SECONDS * 1000)
        return self._interval_ms

    def _tick_done(self, lic, err) -> None:
        self._busy = False
        if err is None:
            self.license = lic
            self._publish_access(lic)
            self.timer.setInterval(self._next_interval())
        elif isinstance(err, AuthError):
            self.lock(str(err))

    def logout(self, parent: Optional[QWidget] = None) -> bool:
        """Help → Log out: end this login, revoke Live access and show the login screen."""
        if self.lock_window is not None:
            return False
        answer = QMessageBox.question(
            parent, "Log out",
            f"Log out {self.license.username}?\n\nHammer shows the login screen and stops strategy engines. Broker-held SL/TP orders stay in place; "
            "positions are not automatically closed.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return False
        lic = self.license
        _in_background(lambda: self.client.logout(lic), lambda _result, _error: None)
        self.lock("You logged out.")
        return True

    def lock(self, reason: str) -> None:
        self._access_epoch += 1
        self._busy = False
        self._publish_access(None)
        windows = [w for w in QApplication.topLevelWidgets()
                   if isinstance(w, QMainWindow) and not isinstance(w, LoginWindow) and w.isVisible()]
        if not windows:
            QApplication.quit()
            return
        window = self._window = windows[0]
        self.timer.stop()
        for w in QApplication.topLevelWidgets():
            if w is window or not w.isVisible():
                continue
            if isinstance(w, QDialog):
                w.reject()
            else:
                w.hide()
                self._hidden.append(w)
        if "log in again" not in reason.lower():
            reason += "\nLog in again to keep using Hammer."
        lock = self.lock_window = LoginWindow(self.client, reason, exit_label="Exit Hammer")
        lock.setGeometry(window.geometry())
        lock.screen_widget.logged_in.connect(self._unlock)
        lock.confirm_close = self._confirm_exit
        lock.closed_without_login.connect(self._exit)
        maximized = window.isMaximized()
        window.hide()
        if maximized:
            lock.showMaximized()
        else:
            lock.show()
        lock.raise_()
        lock.activateWindow()

    def _restore_windows(self) -> None:
        if self._window is not None:
            self._window.show()
        for w in self._hidden:
            try:
                w.show()
            except RuntimeError:
                pass
        self._hidden.clear()

    def _unlock(self, lic: License) -> None:
        self._access_epoch += 1
        self._busy = False
        self.license = lic
        self._publish_access(lic)
        lock, self.lock_window = self.lock_window, None
        self._restore_windows()
        if self._window is not None:
            self._window.raise_()
            self._window.activateWindow()
        if lock is not None:
            lock.closed_without_login.disconnect(self._exit)
            lock.close()
            lock.deleteLater()
        self.timer.start(self._next_interval())

    def _confirm_exit(self) -> bool:
        """Same "Are you sure you want to exit Hammer?" as closing the dashboard."""
        ask = getattr(self._window, "_confirm_exit", None)
        if callable(ask):
            return bool(ask())
        answer = QMessageBox.question(self.lock_window, "Exit Hammer", "Are you sure you want to exit Hammer?",
                                      QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        return answer == QMessageBox.Yes

    def _exit(self) -> None:
        self.lock_window = None
        window = self._window
        if window is not None:
            window._skip_exit_confirm = True
            window.close()
        QApplication.quit()


def run_login_gate(app: QApplication, stylesheet: str = "") -> Optional[LoginWindow]:
    """Show the login in a full Hammer window and keep the license checked while Hammer runs.

    Returns the login window (call close_when_dashboard_shows() before opening the dashboard),
    or None when Hammer must not start.
    """
    if stylesheet:
        app.setStyleSheet(stylesheet)
    try:
        client = LicenseClient(app_version=_app_version())
        if not client.public_key:
            raise AuthError("not_configured")
    except AuthError as exc:
        QMessageBox.critical(None, "Hammer", str(exc))
        return None
    window = LoginWindow(client)
    lic = None
    cached = client.cached_license()
    if cached is not None:
        try:
            lic = client.heartbeat(cached)
        except AuthError as exc:
            window.screen_widget._say(window.screen_widget.login_msg, str(exc), error=True)
    if lic is None:
        lic = window.run()
        if lic is None:
            return None
    else:
        window.screen_widget.show_opening(lic.username)
        window.show()
    app._hammer_license_watch = LicenseWatch(client, lic)
    app._hammer_license_watch._publish_access(lic)
    return window
