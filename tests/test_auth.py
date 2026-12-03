"""Login + license system (auth/): server rules, machine approval, server-off use, tamper checks.

auth/server/ is gitignored (it stays on the owner's PC), so the server tests skip where it is absent.
"""

from __future__ import annotations

import json
import os
import time

import pytest

from auth import tokens
from auth.client import AuthError, LicenseClient

try:
    from fastapi.testclient import TestClient

    from auth.server import store as st
    from auth.server.app import create_app
except ImportError:
    st = None

PC1 = {"hardware_id": "a" * 32, "machine_id": "MID-1", "hostname": "TRADER-PC", "os_user": "bob",
       "os": "Windows-10", "macs": ["AA:BB:CC:DD:EE:01"], "local_ips": ["192.168.1.20"]}
PC2 = dict(PC1, hardware_id="b" * 32, machine_id="MID-2", hostname="OTHER-PC")


@pytest.fixture
def server(tmp_path):
    if st is None:
        pytest.skip("license server code is local-only (auth/server is gitignored)")
    data = tmp_path / "server"
    data.mkdir()
    priv, pub = tokens.new_keypair()
    (data / "signing_key.b64").write_text(priv)
    (data / "public_key.b64").write_text(pub)
    db = st.Store(str(data / "hammer_auth.db"))
    db.create_user("admin", "admin", role="admin", must_change=True)
    http = TestClient(create_app(str(data)))
    http.public_key = pub
    return http


def client_for(server, tmp_path, device=PC1, **kw):
    kw.setdefault("http", server)
    return LicenseClient(server_url="http://testserver", public_key_b64=server.public_key,
                         cache_path=str(tmp_path / f"cache_{device['hardware_id'][:4]}.json"),
                         device=device, allow_insecure=True, **kw)


def admin_headers(server, password="Str0ng-pass!"):
    r = server.post("/api/admin/login", json={"username": "admin", "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def setup_admin(server):
    r = server.post("/api/change_password", json={"username": "admin", "old_password": "admin",
                                                   "new_password": "Str0ng-pass!"})
    assert r.status_code == 200, r.text
    return admin_headers(server)


def make_user(server, headers, name="bob", **extra):
    r = server.post("/api/admin/users", json={"username": name, **extra}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["password"]


def device_id(server, headers, hostname):
    devices = server.get("/api/admin/overview", headers=headers).json()["devices"]
    return next(d["id"] for d in devices if d["hostname"] == hostname)


def approved_user_client(server, tmp_path, headers, name="bob", device=PC1, **extra):
    """New account; its first computer is approved automatically on first login."""
    password = make_user(server, headers, name, **extra)
    c = client_for(server, tmp_path, device)
    return c, c.login(name, password), password


def test_default_admin_must_change_password_then_logs_in(server, tmp_path):
    c = client_for(server, tmp_path)
    with pytest.raises(AuthError) as exc:
        c.login("admin", "admin")
    assert exc.value.code == "must_change_password"
    with pytest.raises(AuthError) as weak:
        c.change_password("admin", "admin", "admin")
    assert weak.value.code == "weak_password"
    c.change_password("admin", "admin", "Str0ng-pass!")
    lic = c.login("admin", "Str0ng-pass!")
    assert lic.username == "admin" and lic.role == "admin" and lic.hardware_id == PC1["hardware_id"]
    with pytest.raises(AuthError) as old:
        c.login("admin", "admin")
    assert old.value.code == "bad_credentials"


def test_first_computer_is_approved_others_wait_for_admin(server, tmp_path):
    headers = setup_admin(server)
    c, lic, password = approved_user_client(server, tmp_path, headers)
    assert lic.username == "bob"
    other = client_for(server, tmp_path, PC2)
    with pytest.raises(AuthError) as exc:
        other.login("bob", password)
    assert exc.value.code == "device_pending"
    server.post(f"/api/admin/devices/{device_id(server, headers, 'OTHER-PC')}/approve", headers=headers)
    assert other.login("bob", password).username == "bob"
    server.post(f"/api/admin/devices/{device_id(server, headers, 'OTHER-PC')}/block", headers=headers)
    server.delete(f"/api/admin/devices/{device_id(server, headers, 'TRADER-PC')}", headers=headers)
    with pytest.raises(AuthError) as again:
        c.login("bob", password)
    assert again.value.code == "device_pending"
    server.post(f"/api/admin/devices/{device_id(server, headers, 'TRADER-PC')}/approve", headers=headers)
    assert c.login("bob", password).username == "bob"
    data = server.get("/api/admin/overview", headers=headers).json()
    other_pc = next(d for d in data["devices"] if d["hostname"] == "OTHER-PC")
    assert other_pc["macs"] == PC2["macs"] and other_pc["machine_id"] == "MID-2"
    assert ("bob", "TRADER-PC") in [(s["username"], s["hostname"]) for s in data["online"]]


def test_blocking_computer_kicking_session_and_disabling_account_lock_the_app(server, tmp_path):
    headers = setup_admin(server)
    c, lic, _pw = approved_user_client(server, tmp_path, headers)
    assert c.heartbeat(lic).username == "bob"

    sid = server.get("/api/admin/overview", headers=headers).json()["online"][0]["id"]
    server.post(f"/api/admin/sessions/{sid}/revoke", headers=headers)
    with pytest.raises(AuthError) as kicked:
        c.heartbeat(lic)
    assert kicked.value.code == "session_revoked"
    assert c.cached_license() is None

    c2, lic2, _ = approved_user_client(server, tmp_path, headers, name="carol", device=PC2)
    server.post(f"/api/admin/devices/{device_id(server, headers, 'OTHER-PC')}/block", headers=headers)
    with pytest.raises(AuthError) as blocked:
        c2.heartbeat(lic2)
    assert blocked.value.code == "session_revoked"
    with pytest.raises(AuthError) as relogin:
        c2.login("carol", _)
    assert relogin.value.code == "device_blocked"


def test_disabled_and_expired_accounts_are_refused(server, tmp_path):
    headers = setup_admin(server)
    c, lic, password = approved_user_client(server, tmp_path, headers)
    uid = next(u["id"] for u in server.get("/api/admin/overview", headers=headers).json()["users"]
               if u["username"] == "bob")
    server.patch(f"/api/admin/users/{uid}", json={"disabled": True}, headers=headers)
    with pytest.raises(AuthError) as exc:
        c.heartbeat(lic)
    assert exc.value.code == "session_revoked"
    with pytest.raises(AuthError) as exc2:
        c.login("bob", password)
    assert exc2.value.code == "disabled"
    server.patch(f"/api/admin/users/{uid}", json={"disabled": False, "expires_at": "2020-01-01"}, headers=headers)
    with pytest.raises(AuthError) as exc3:
        c.login("bob", password)
    assert exc3.value.code == "license_expired"


class _Down:
    def post(self, *a, **k):
        raise ConnectionError("license server is off")


def test_app_keeps_working_while_server_is_off_and_reports_when_it_is_back(server, tmp_path):
    headers = setup_admin(server)
    c, lic, _pw = approved_user_client(server, tmp_path, headers)
    base = time.time() - 41 * 86400

    for minutes in (0, 1, 2, 60 * 24 * 40, 60 * 24 * 40 + 1):
        off = client_for(server, tmp_path, http=_Down(), clock=lambda m=minutes: base + m * 60)
        still = off.heartbeat(lic)
        assert still.offline and still.username == "bob"
    later = client_for(server, tmp_path, http=_Down(), clock=lambda: base + 40 * 86400 + 120)
    assert later.cached_license() is not None
    with open(c.usage_path, encoding="utf-8") as fh:
        usage = json.load(fh)
    assert len(usage) == 2 and usage[0]["end"] - usage[0]["start"] == 120
    forty_days_on = client_for(server, tmp_path, http=_Down(), clock=lambda: time.time() + 40 * 86400)
    assert forty_days_on.heartbeat(lic).offline
    with open(c.usage_path, "w", encoding="utf-8") as fh:
        json.dump(usage, fh)

    moved = dict(PC1, local_ips=["10.0.0.7"])
    back = client_for(server, tmp_path, device=moved)
    assert not back.heartbeat(lic).offline
    assert not os.path.exists(c.usage_path)
    data = server.get("/api/admin/overview", headers=headers).json()
    offline_rows = [e for e in data["events"] if e["event"] == "used while server was off"]
    assert len(offline_rows) == 2 and all(e["username"] == "bob" and e["hostname"] == "TRADER-PC" for e in offline_rows)
    assert any("(2 min)" in e["detail"] for e in offline_rows)
    assert next(d for d in data["devices"] if d["hostname"] == "TRADER-PC")["local_ips"] == ["10.0.0.7"]
    assert [s["username"] for s in data["online"]] == ["bob"]


class _PageInTheWay:
    """Something between the app and the server (Tailscale relay with the Mac asleep, hotel Wi-Fi, firewall)."""
    def __init__(self, status, body):
        self.status, self.body = status, body

    def post(self, *a, **k):
        body, status = self.body, self.status

        class R:
            status_code = status

            def json(self):
                return json.loads(body)
        return R()


@pytest.mark.parametrize("status,body", [
    (502, "<html>Bad Gateway</html>"),
    (404, "<html>Not Found</html>"),
    (403, "<html>Blocked by firewall</html>"),
    (200, "<html>Hotel Wi-Fi login</html>"),
    (200, "{}"),
    (429, '{"detail": "Too Many Requests"}'),
])
def test_error_pages_from_relay_or_wifi_count_as_server_off_and_keep_the_app_running(server, tmp_path, status, body):
    headers = setup_admin(server)
    c, lic, password = approved_user_client(server, tmp_path, headers)
    off = client_for(server, tmp_path, http=_PageInTheWay(status, body))
    assert off.heartbeat(lic).offline
    assert off.cached_license() is not None
    assert off.login("bob", password).offline


def test_real_refusal_from_server_still_locks_the_app(server, tmp_path):
    headers = setup_admin(server)
    c, lic, password = approved_user_client(server, tmp_path, headers)
    refused = '{"detail": {"code": "session_revoked", "message": "Session ended."}}'
    off = client_for(server, tmp_path, http=_PageInTheWay(401, refused))
    with pytest.raises(AuthError) as exc:
        off.heartbeat(lic)
    assert exc.value.code == "session_revoked"
    assert off.cached_license() is None


def test_server_off_app_stops_after_account_expiry_day(server, tmp_path):
    headers = setup_admin(server)
    expiry = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * 86400))
    c, lic, _pw = approved_user_client(server, tmp_path, headers, expires_at=expiry)
    assert lic.license_expires == expiry
    off = client_for(server, tmp_path, http=_Down(), clock=lambda: time.time() + 2 * 86400)
    assert off.heartbeat(lic).offline
    gone = client_for(server, tmp_path, http=_Down(), clock=lambda: time.time() + 5 * 86400)
    with pytest.raises(AuthError) as exc:
        gone.heartbeat(lic)
    assert exc.value.code == "license_expired"
    assert gone.cached_license() is None


def test_kick_or_block_set_while_app_was_offline_applies_when_server_is_back(server, tmp_path):
    headers = setup_admin(server)
    c, lic, _pw = approved_user_client(server, tmp_path, headers)
    client_for(server, tmp_path, http=_Down()).heartbeat(lic)
    server.post(f"/api/admin/devices/{device_id(server, headers, 'TRADER-PC')}/block", headers=headers)
    with pytest.raises(AuthError):
        c.heartbeat(lic)
    assert c.cached_license() is None
    events = [e["event"] for e in server.get("/api/admin/overview", headers=headers).json()["events"]]
    assert "used while server was off" in events


def test_cached_license_rejects_other_computer_tampering_and_clock_rollback(server, tmp_path):
    headers = setup_admin(server)
    c, lic, _pw = approved_user_client(server, tmp_path, headers)
    assert c.cached_license().username == "bob"

    other = client_for(server, tmp_path, PC2)
    with open(c.cache_path, encoding="utf-8") as fh:
        saved = json.load(fh)
    with open(other.cache_path, "w", encoding="utf-8") as fh:
        json.dump(saved, fh)
    assert other.cached_license() is None

    body, sig = saved["token"].split(".")
    payload = json.loads(tokens._b64d(body))
    payload["exp"] += 365 * 86400
    forged = tokens._b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()) + "." + sig
    with open(c.cache_path, "w", encoding="utf-8") as fh:
        json.dump({"token": forged, "checked_at": time.time()}, fh)
    assert c.cached_license() is None

    with open(c.cache_path, "w", encoding="utf-8") as fh:
        json.dump({"token": saved["token"], "checked_at": time.time() + 3600}, fh)
    assert c.cached_license() is None


def test_wrong_passwords_lock_the_account(server, tmp_path):
    setup_admin(server)
    c = client_for(server, tmp_path)
    for _ in range(st.MAX_FAILED_LOGINS):
        with pytest.raises(AuthError) as exc:
            c.login("admin", "nope-nope")
        assert exc.value.code == "bad_credentials"
    with pytest.raises(AuthError) as locked:
        c.login("admin", "Str0ng-pass!")
    assert locked.value.code == "locked"


def test_admin_api_needs_admin_token(server, tmp_path):
    headers = setup_admin(server)
    assert server.get("/api/admin/overview").status_code == 401
    c, lic, password = approved_user_client(server, tmp_path, headers)
    assert server.get("/api/admin/overview", headers={"Authorization": "Bearer " + lic.token}).status_code == 401
    r = server.post("/api/admin/login", json={"username": "bob", "password": password})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "not_admin"
    me = next(u["id"] for u in server.get("/api/admin/overview", headers=headers).json()["users"]
              if u["username"] == "admin")
    assert server.patch(f"/api/admin/users/{me}", json={"disabled": True}, headers=headers).status_code == 400


def test_password_reset_ends_running_sessions(server, tmp_path):
    headers = setup_admin(server)
    c, lic, old = approved_user_client(server, tmp_path, headers)
    uid = next(u["id"] for u in server.get("/api/admin/overview", headers=headers).json()["users"]
               if u["username"] == "bob")
    new = server.post(f"/api/admin/users/{uid}/reset_password", headers=headers).json()["password"]
    assert new != old and len(new.split("-")) == 3
    with pytest.raises(AuthError) as exc:
        c.heartbeat(lic)
    assert exc.value.code == "session_revoked"
    assert c.login("bob", new).username == "bob"


def test_app_refuses_plain_http_to_remote_server():
    with pytest.raises(AuthError) as exc:
        LicenseClient(server_url="http://licenses.example.com", public_key_b64="x", device=PC1)
    assert exc.value.code == "insecure_url"
    assert LicenseClient(server_url="https://licenses.example.com/", public_key_b64="x", device=PC1).server_url \
        == "https://licenses.example.com"


def test_admin_page_never_injects_client_text_as_html():
    if st is None:
        pytest.skip("license server code is local-only")
    js = open(os.path.join(os.path.dirname(st.__file__), "static", "admin.js"), encoding="utf-8").read()
    assert ".innerHTML" not in js and "insertAdjacentHTML" not in js and "document.write" not in js


def test_device_info_is_stable():
    from auth.device import device_info

    info = device_info()
    assert len(info["hardware_id"]) == 32 and info["hostname"]
    assert device_info() == info


def _qt_app(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _wait(app, predicate, seconds=5.0):
    end = time.time() + seconds
    while not predicate() and time.time() < end:
        app.processEvents()
        time.sleep(0.01)
    return predicate()


def test_login_window_is_a_full_hammer_window_and_logs_in(server, tmp_path, monkeypatch):
    app = _qt_app(monkeypatch)
    from PySide6.QtWidgets import QLabel

    from auth.gate import LoginWindow

    class NoSavedLayout:
        def __init__(self, *a):
            pass

        def value(self, *a, **k):
            return None

    monkeypatch.setattr("auth.gate.QSettings", NoSavedLayout)
    setup = client_for(server, tmp_path)
    setup.change_password("admin", "admin", "Str0ng-pass!")
    win = LoginWindow(client_for(server, tmp_path))
    assert win.windowTitle().startswith("Hammer")
    assert win.width() >= 1000
    texts = [w.text() for w in win.findChildren(QLabel)]
    assert not any("TRADER-PC" in t or PC1["hardware_id"] in t or "MID-1" in t for t in texts)
    got = []
    win.screen_widget.logged_in.connect(got.append)
    win.screen_widget.user_edit.setText("admin")
    win.screen_widget.pass_edit.setText("Str0ng-pass!")
    win.screen_widget.login_btn.click()
    assert _wait(app, lambda: got)
    assert got[0].username == "admin"
    win.deleteLater()
    app.processEvents()


def test_first_login_switches_to_set_new_password_page(server, tmp_path, monkeypatch):
    app = _qt_app(monkeypatch)
    from auth.gate import LoginScreen

    screen = LoginScreen(client_for(server, tmp_path))
    got = []
    screen.logged_in.connect(got.append)
    screen.user_edit.setText("admin")
    screen.pass_edit.setText("admin")
    screen.login_btn.click()
    assert _wait(app, lambda: screen.pages.currentIndex() == 1)
    screen.new_edit.setText("Str0ng-pass!")
    screen.repeat_edit.setText("Str0ng-pass!")
    screen.save_btn.click()
    assert _wait(app, lambda: got)
    assert got[0].username == "admin"
    screen.deleteLater()
    app.processEvents()


def test_revoked_license_turns_dashboard_into_login_then_restores_it(server, tmp_path, monkeypatch):
    app = _qt_app(monkeypatch)
    from PySide6.QtWidgets import QMainWindow, QPushButton

    from auth.gate import LicenseWatch

    headers = setup_admin(server)
    c, lic, password = approved_user_client(server, tmp_path, headers)
    window = QMainWindow()
    window.setCentralWidget(QPushButton("Run backtest"))
    window.setGeometry(50, 60, 900, 600)
    window.show()
    watch = LicenseWatch(c, lic, interval_ms=60_000)

    sid = server.get("/api/admin/overview", headers=headers).json()["online"][0]["id"]
    server.post(f"/api/admin/sessions/{sid}/revoke", headers=headers)
    watch._tick()
    assert _wait(app, lambda: watch.lock_window is not None)
    lock = watch.lock_window
    assert lock.isVisible() and not window.isVisible() and not watch.timer.isActive()
    assert lock.geometry() == window.geometry()
    assert "ended by the admin" in lock.screen_widget.login_msg.text()

    lock.screen_widget.user_edit.setText("bob")
    lock.screen_widget.pass_edit.setText(password)
    lock.screen_widget.login_btn.click()
    assert _wait(app, lambda: watch.lock_window is None)
    assert window.isVisible() and not lock.isVisible() and watch.timer.isActive()
    assert not getattr(window, "_skip_exit_confirm", False)
    watch.timer.stop()
    window.close()
    app.processEvents()


def test_exit_from_lock_screen_asks_are_you_sure_once(server, tmp_path, monkeypatch):
    app = _qt_app(monkeypatch)
    from PySide6.QtWidgets import QMainWindow

    from auth.gate import LicenseWatch

    headers = setup_admin(server)
    c, lic, _pw = approved_user_client(server, tmp_path, headers)
    window = QMainWindow()
    window.show()
    closed, asked, answers = [], [], [False, True]
    window.closeEvent = lambda ev: closed.append(True)
    window._confirm_exit = lambda: (asked.append(True), answers.pop(0))[1]
    watch = LicenseWatch(c, lic, interval_ms=60_000)
    watch.lock("You logged out.")
    monkeypatch.setattr("auth.gate.QApplication.quit", lambda *a: None)
    lock = watch.lock_window

    lock.screen_widget.exit_btn.click()
    app.processEvents()
    assert len(asked) == 1 and not closed and lock.isVisible() and watch.lock_window is lock

    lock.close()
    app.processEvents()
    assert len(asked) == 2 and closed and window._skip_exit_confirm is True


def _manager_headers(server, headers, name="sir"):
    password = make_user(server, headers, name, role="manager")
    r = server.post("/api/admin/login", json={"username": name, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def _user_id(server, headers, name):
    return next(u["id"] for u in server.get("/api/admin/overview", headers=headers).json()["users"]
                if u["username"] == name)


def test_manager_sees_and_manages_only_his_own_accounts(server, tmp_path):
    headers = setup_admin(server)
    owner_pw = make_user(server, headers, "owner_client")
    sir = _manager_headers(server, headers)

    r = server.post("/api/admin/users", json={"username": "sir_trader", "role": "admin"}, headers=sir)
    assert r.status_code == 200
    pw = r.json()["password"]
    view = server.get("/api/admin/overview", headers=sir).json()
    assert view["me"] == {"username": "sir", "role": "manager", "can_create": True}
    assert [(u["username"], u["role"], u["created_by"]) for u in view["users"]] == [("sir_trader", "user", "sir")]

    assert client_for(server, tmp_path).login("sir_trader", pw).username == "sir_trader"
    second = client_for(server, tmp_path, PC2)
    with pytest.raises(AuthError):
        second.login("sir_trader", pw)
    dev = next(d for d in server.get("/api/admin/overview", headers=sir).json()["devices"] if d["status"] == "pending")
    assert server.post(f"/api/admin/devices/{dev['id']}/approve", headers=sir).status_code == 200
    assert second.login("sir_trader", pw).username == "sir_trader"
    assert {s["username"] for s in server.get("/api/admin/overview", headers=sir).json()["online"]} == {"sir_trader"}
    client_for(server, tmp_path, dict(PC1, hardware_id="c" * 32, hostname="OWNER-PC")).login("owner_client", owner_pw)
    owner_dev = device_id(server, headers, "OWNER-PC")
    assert server.post(f"/api/admin/devices/{owner_dev}/block", headers=sir).status_code == 403
    assert "OWNER-PC" not in [d["hostname"] for d in server.get("/api/admin/overview", headers=sir).json()["devices"]]

    other = _user_id(server, headers, "owner_client")
    admin_id = _user_id(server, headers, "admin")
    for uid in (other, admin_id):
        assert server.post(f"/api/admin/users/{uid}/reset_password", headers=sir).status_code == 403
        assert server.patch(f"/api/admin/users/{uid}", json={"disabled": True}, headers=sir).status_code == 403
        assert server.delete(f"/api/admin/users/{uid}", headers=sir).status_code == 403
    mine = _user_id(server, headers, "sir_trader")
    assert server.patch(f"/api/admin/users/{mine}", json={"role": "admin"}, headers=sir).status_code == 403
    assert server.patch(f"/api/admin/users/{mine}", json={"disabled": True}, headers=sir).status_code == 200


def test_admin_switches_off_managers_right_to_create_credentials(server, tmp_path):
    headers = setup_admin(server)
    sir = _manager_headers(server, headers)
    sir_id = _user_id(server, headers, "sir")
    assert server.patch(f"/api/admin/users/{sir_id}", json={"can_create": False}, headers=headers).status_code == 200

    r = server.post("/api/admin/users", json={"username": "blocked_one"}, headers=sir)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "create_blocked"
    assert server.get("/api/admin/overview", headers=sir).json()["me"]["can_create"] is False
    assert server.patch(f"/api/admin/users/{sir_id}", json={"can_create": True}, headers=sir).status_code == 403

    server.patch(f"/api/admin/users/{sir_id}", json={"can_create": True}, headers=headers)
    assert server.post("/api/admin/users", json={"username": "allowed_one"}, headers=sir).status_code == 200


def test_disabled_manager_loses_admin_page_and_cannot_approve_his_own_computer(server, tmp_path):
    headers = setup_admin(server)
    password = make_user(server, headers, "sir", role="manager")
    sir = {"Authorization": "Bearer " + server.post(
        "/api/admin/login", json={"username": "sir", "password": password}).json()["token"]}
    assert client_for(server, tmp_path).login("sir", password).username == "sir"
    with pytest.raises(AuthError) as exc:
        client_for(server, tmp_path, PC2).login("sir", password)
    assert exc.value.code == "device_pending"
    devices = server.get("/api/admin/overview", headers=headers).json()["devices"]
    sir_dev = next(d for d in devices if d["username"] == "sir" and d["status"] == "pending")
    assert server.post(f"/api/admin/devices/{sir_dev['id']}/approve", headers=sir).status_code == 403

    server.patch(f"/api/admin/users/{_user_id(server, headers, 'sir')}", json={"disabled": True}, headers=headers)
    assert server.get("/api/admin/overview", headers=sir).status_code == 401


def test_login_window_survives_until_dashboard_shows_without_caller_reference(server, tmp_path, monkeypatch):
    """main.py drops its reference after close_when_dashboard_shows(); a freed window left a
    dangling app event filter and the next app.setStyleSheet() segfaulted."""
    import gc

    app = _qt_app(monkeypatch)
    from PySide6.QtWidgets import QMainWindow
    from shiboken6 import isValid

    from auth.gate import LoginWindow

    def gate_like_main():
        window = LoginWindow(client_for(server, tmp_path))
        window.show()
        window.close_when_dashboard_shows()

    gate_like_main()
    gc.collect()
    login = app._hammer_login_window
    assert login is not None and isValid(login)
    app.setStyleSheet("QWidget { color: black; }")
    dash = QMainWindow()
    dash.show()
    assert _wait(app, lambda: app._hammer_login_window is None)
    assert not login.isVisible()
    app.setStyleSheet("")
    dash.close()
    app.processEvents()


def test_admin_can_type_a_password_instead_of_generating_one(server, tmp_path):
    headers = setup_admin(server)
    r = server.post("/api/admin/users", json={"username": "typed", "password": "123#456"}, headers=headers)
    assert r.status_code == 200 and r.json()["password"] == "123#456"
    c = client_for(server, tmp_path)
    assert c.login("typed", "123#456").username == "typed"

    uid = _user_id(server, headers, "typed")
    r = server.post(f"/api/admin/users/{uid}/reset_password", json={"password": "admin"}, headers=headers)
    assert r.status_code == 200 and r.json()["password"] == "admin"
    assert c.login("typed", "admin").username == "typed"
    generated = server.post(f"/api/admin/users/{uid}/reset_password", json={"password": ""}, headers=headers).json()
    assert len(generated["password"].split("-")) == 3
    no_body = server.post(f"/api/admin/users/{uid}/reset_password", headers=headers).json()
    assert len(no_body["password"].split("-")) == 3
    short = server.post(f"/api/admin/users/{uid}/reset_password", json={"password": "abc"}, headers=headers)
    assert short.status_code == 400 and short.json()["detail"]["code"] == "weak_password"


def test_help_log_out_shows_login_screen_and_logging_in_restores_dashboard(server, tmp_path, monkeypatch):
    app = _qt_app(monkeypatch)
    from PySide6.QtWidgets import QMainWindow, QMessageBox, QPushButton

    from auth.gate import LicenseWatch

    headers = setup_admin(server)
    c, lic, password = approved_user_client(server, tmp_path, headers)
    window = QMainWindow()
    window.setCentralWidget(QPushButton("Run backtest"))
    window.show()
    watch = LicenseWatch(c, lic, interval_ms=60_000)

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.No)
    assert watch.logout(window) is False and watch.lock_window is None and window.isVisible()

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    assert watch.logout(window) is True
    lock = watch.lock_window
    assert lock.isVisible() and not window.isVisible()
    assert "You logged out." in lock.screen_widget.login_msg.text()
    assert _wait(app, lambda: c.cached_license() is None
                 and not server.get("/api/admin/overview", headers=headers).json()["online"])

    lock.screen_widget.user_edit.setText("bob")
    lock.screen_widget.pass_edit.setText(password)
    lock.screen_widget.login_btn.click()
    assert _wait(app, lambda: watch.lock_window is None)
    assert window.isVisible() and watch.timer.isActive()
    watch.timer.stop()
    window.close()
    app.processEvents()


def test_dashboard_help_menu_has_log_out_only_when_logged_in():
    import dashboard
    src = open(dashboard.__file__, encoding="utf-8").read()
    block = src[src.index('help_menu = menu_bar.addMenu("Help")'):src.index("self._shortcut_actions = [")]
    assert 'QAction("Log out…", self)' in block and "_hammer_license_watch" in block



def test_login_works_when_server_is_off_with_the_right_password_only(server, tmp_path):
    headers = setup_admin(server)
    c, lic, password = approved_user_client(server, tmp_path, headers)
    c.logout(lic)
    assert c.cached_license() is None

    off = client_for(server, tmp_path, http=_Down())
    with pytest.raises(AuthError) as wrong:
        off.login("bob", "not-the-password")
    assert wrong.value.code == "bad_credentials"
    with pytest.raises(AuthError) as other_user:
        off.login("carol", password)
    assert other_user.value.code == "first_login_needs_server"
    olic = off.login("BOB", password)
    assert olic.offline and olic.username == "bob"
    assert off.heartbeat(olic).offline

    pc2 = client_for(server, tmp_path, PC2, http=_Down())
    with pytest.raises(AuthError) as copied:
        pc2.login("bob", password)
    assert copied.value.code == "first_login_needs_server"

    back = client_for(server, tmp_path)
    back._relogin = off._relogin
    fresh = back.heartbeat(olic)
    assert not fresh.offline and fresh.session_id != olic.session_id and back._relogin is None
    data = server.get("/api/admin/overview", headers=headers).json()
    assert [s["username"] for s in data["online"]] == ["bob"]
    assert "used while server was off" in [e["event"] for e in data["events"]]


def test_offline_login_locks_once_server_says_no_and_is_then_gone(server, tmp_path):
    headers = setup_admin(server)
    c, lic, password = approved_user_client(server, tmp_path, headers)
    off = client_for(server, tmp_path, http=_Down())
    olic = off.login("bob", password)

    uid = _user_id(server, headers, "bob")
    server.patch(f"/api/admin/users/{uid}", json={"disabled": True}, headers=headers)
    back = client_for(server, tmp_path)
    back._relogin = off._relogin
    with pytest.raises(AuthError) as exc:
        back.heartbeat(olic)
    assert exc.value.code == "disabled"
    assert not os.path.exists(c.offline_login_path)
    with pytest.raises(AuthError) as again:
        client_for(server, tmp_path, http=_Down()).login("bob", password)
    assert again.value.code == "first_login_needs_server"


def test_offline_login_record_cannot_be_edited_to_accept_another_password(server, tmp_path):
    headers = setup_admin(server)
    c, lic, password = approved_user_client(server, tmp_path, headers)
    with open(c.offline_login_path, encoding="utf-8") as fh:
        saved = json.load(fh)
    body, sig = saved["token"].split(".")
    payload = json.loads(tokens._b64d(body))
    payload["pwv"] = tokens.password_verifier("bob", "hacker", PC1["hardware_id"])
    saved["token"] = tokens._b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()) + "." + sig
    with open(c.offline_login_path, "w", encoding="utf-8") as fh:
        json.dump(saved, fh)
    with pytest.raises(AuthError) as exc:
        client_for(server, tmp_path, http=_Down()).login("bob", "hacker")
    assert exc.value.code == "first_login_needs_server"


def _new_account_with_key(server, headers, name="bob", **extra):
    r = server.post("/api/admin/users", json={"username": name, **extra}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["password"], r.json()["license_key"]


def test_license_key_logs_in_a_new_computer_with_the_server_off(server, tmp_path):
    headers = setup_admin(server)
    password, key = _new_account_with_key(server, headers)
    off = client_for(server, tmp_path, http=_Down())
    with pytest.raises(AuthError) as no_key:
        off.login("bob", password)
    assert no_key.value.code == "first_login_needs_server"
    with pytest.raises(AuthError) as wrong:
        off.login("bob", "not-it", key)
    assert wrong.value.code == "bad_credentials"
    with pytest.raises(AuthError) as other:
        off.login("carol", password, key)
    assert other.value.code == "bad_license_key"
    lic = off.login("bob", password, "  " + key[:40] + "\n" + key[40:] + " ")
    assert lic.offline and lic.username == "bob"
    assert off.heartbeat(lic).offline
    again = client_for(server, tmp_path, http=_Down()).login("bob", password)
    assert again.offline

    back = client_for(server, tmp_path)
    back._relogin = off._relogin
    fresh = back.heartbeat(lic)
    assert not fresh.offline and fresh.session_id
    data = server.get("/api/admin/overview", headers=headers).json()
    assert [(d["hostname"], d["status"]) for d in data["devices"]] == [("TRADER-PC", "approved")]
    assert "used while server was off" in [e["event"] for e in data["events"]]


def test_license_key_cannot_be_forged_and_stops_at_expiry(server, tmp_path):
    headers = setup_admin(server)
    expiry = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 2 * 86400))
    password, key = _new_account_with_key(server, headers, expires_at=expiry)
    body, sig = key.split(".")
    payload = json.loads(tokens._b64d(body))
    payload["pwv"] = tokens.key_verifier("hacker", payload["salt"])
    forged = tokens._b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()) + "." + sig
    with pytest.raises(AuthError) as exc:
        client_for(server, tmp_path, http=_Down()).login("bob", "hacker", forged)
    assert exc.value.code == "bad_license_key"
    late = client_for(server, tmp_path, http=_Down(), clock=lambda: time.time() + 5 * 86400)
    with pytest.raises(AuthError) as expired:
        late.login("bob", password, key)
    assert expired.value.code == "bad_license_key"


def test_license_key_on_a_second_computer_locks_once_the_server_sees_it(server, tmp_path):
    headers = setup_admin(server)
    password, key = _new_account_with_key(server, headers)
    assert client_for(server, tmp_path).login("bob", password).username == "bob"
    pc2_off = client_for(server, tmp_path, PC2, http=_Down())
    lic = pc2_off.login("bob", password, key)
    pc2 = client_for(server, tmp_path, PC2)
    pc2._relogin = pc2_off._relogin
    with pytest.raises(AuthError) as exc:
        pc2.heartbeat(lic)
    assert exc.value.code == "device_pending"


def test_new_password_gives_a_new_key_and_the_old_saved_login_does_not_block_it(server, tmp_path):
    headers = setup_admin(server)
    old_pw, _old_key = _new_account_with_key(server, headers)
    client_for(server, tmp_path).login("bob", old_pw)
    r = server.post(f"/api/admin/users/{_user_id(server, headers, 'bob')}/reset_password",
                    json={"password": "fresh-1"}, headers=headers)
    new_key = r.json()["license_key"]
    off = client_for(server, tmp_path, http=_Down())
    with pytest.raises(AuthError):
        off.login("bob", "fresh-1")
    assert off.login("bob", "fresh-1", new_key).username == "bob"


def test_admin_license_key_button_rules(server, tmp_path):
    headers = setup_admin(server)
    _new_account_with_key(server, headers)
    uid = _user_id(server, headers, "bob")
    r = server.post(f"/api/admin/users/{uid}/license_key", headers=headers)
    assert r.status_code == 200 and r.json()["license_key"].count(".") == 1
    server.app.state.store.update_user(uid, disabled=1)
    assert server.post(f"/api/admin/users/{uid}/license_key", headers=headers).status_code == 400
    server.app.state.store.update_user(uid, disabled=0)
    server.app.state.store._x("UPDATE users SET key_verifier = '' WHERE id = ?", (uid,))
    r = server.post(f"/api/admin/users/{uid}/license_key", headers=headers)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "no_key"
    sir = _manager_headers(server, headers)
    assert server.post(f"/api/admin/users/{uid}/license_key", headers=sir).status_code == 403


def test_login_screen_asks_for_the_license_key_when_server_is_off(server, tmp_path, monkeypatch):
    app = _qt_app(monkeypatch)
    from auth.gate import LoginScreen

    headers = setup_admin(server)
    password, key = _new_account_with_key(server, headers)
    screen = LoginScreen(client_for(server, tmp_path, http=_Down()))
    got = []
    screen.logged_in.connect(got.append)
    assert screen.key_edit.isHidden()
    screen.user_edit.setText("bob")
    screen.pass_edit.setText(password)
    screen.login_btn.click()
    assert _wait(app, lambda: not screen.key_edit.isHidden())
    assert "license key" in screen.login_msg.text().lower()
    screen.key_edit.setText(key)
    screen.login_btn.click()
    assert _wait(app, lambda: got)
    assert got[0].username == "bob" and got[0].offline
    screen.deleteLater()
    app.processEvents()


def test_delayed_heartbeat_cannot_restore_access_after_logout(server,tmp_path,monkeypatch):
    from PySide6.QtWidgets import QMainWindow, QPushButton
    from auth import gate
    from unittest.mock import Mock
    app=_qt_app(monkeypatch)
    headers=setup_admin(server)
    client,lic,_=approved_user_client(server,tmp_path,headers)
    window=QMainWindow();window.setCentralWidget(QPushButton('Backtest'));window.show()
    watch=gate.LicenseWatch(client,lic)
    callbacks=[]
    monkeypatch.setattr(gate,'_in_background',lambda work,done:callbacks.append(done))
    publish=Mock();monkeypatch.setattr(watch,'_publish_access',publish)
    watch._tick()
    watch.lock('Testing delayed heartbeat')
    publish.assert_called_once_with(None)
    callbacks[0](lic,None)
    publish.assert_called_once_with(None)
    assert watch.lock_window is not None and not watch._busy
    watch.lock_window.license=lic  # Mimic the successful login screen before handover.
    watch._unlock(lic)
    publish.reset_mock()
    callbacks[0](lic,None)
    publish.assert_not_called()
    watch.timer.stop();window.deleteLater();app.processEvents()
