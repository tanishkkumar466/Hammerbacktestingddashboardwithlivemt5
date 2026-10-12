"""App side of the license system: log in, keep the license fresh, work while the server is off.

The license server only runs when the owner starts it. A login answers with a signed token
valid until the account's expiry date, so an approved computer keeps working while the
server is off. The app checks in every HEARTBEAT_SECONDS (every OFFLINE_RETRY_SECONDS while
the server is unreachable); each check-in sends this computer's details plus the times it
was used while the server was off. The server can refuse a check-in (account disabled,
machine blocked, session kicked) and the app locks right then.

Offline login: every online login saves its signed token, which carries a password check value
(tokens.password_verifier). When the server is unreachable, the same username + password on the
same computer logs in against that saved token. The app then logs in for real as soon as the
server answers; a refusal (wrong password now, disabled, blocked, expired) locks it and deletes
the saved token.

License key: the admin also gives each user a signed license key (username, password check value,
expiry). On a computer that never reached the server, username + password + key log in with the
server off; the key is then kept like a saved login. The next time the server answers, the app logs
in for real (registers the computer, uploads offline use), and a refusal locks it as above.
"""

from __future__ import annotations

import hmac
import json
import os
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Tuple
from urllib.parse import urlparse

from auth import license_config, tokens
from auth.device import device_info

HEARTBEAT_SECONDS = 300
OFFLINE_RETRY_SECONDS = 60
OFFLINE_GAP_SECONDS = 3 * OFFLINE_RETRY_SECONDS
MAX_OFFLINE_ENTRIES = 200
CLOCK_SKEW_SECONDS = 300
REQUEST_TIMEOUT = 10

MESSAGES = {
    "bad_credentials": "Wrong username or password.",
    "locked": "Too many wrong passwords. Try again in a few minutes.",
    "disabled": "This account is disabled. Contact your admin.",
    "license_expired": "This account's license has expired. Contact your admin.",
    "device_pending": "This computer is not approved yet. Ask your admin to approve it, then log in again.",
    "device_blocked": "This computer is blocked for this account. Contact your admin.",
    "must_change_password": "You must set a new password before continuing.",
    "session_revoked": "Your session was ended by the admin. Please log in again.",
    "session_expired": "Your license has run out. Please log in again.",
    "weak_password": "New password is too weak.",
    "server_unreachable": "Cannot reach the license server. Check your internet connection.",
    "first_login_needs_server": (
        "The license server is off. Paste the license key your admin gave you, then log in."
    ),
    "bad_license_key": (
        "This license key does not fit this username, or it has expired. Ask your admin for a new key."
    ),
    "insecure_url": "License server address must start with https://.",
    "not_configured": "This build has no license key. Run `python3.11 -m auth.server init` first.",
    "bad_response": "The license server sent an unexpected answer.",
}


# Server answers that must also end offline login on this computer.
REFUSED_FOR_GOOD = ("bad_credentials", "disabled", "license_expired", "device_blocked", "session_revoked")


class AuthError(Exception):
    def __init__(self, code: str, message: str = "", extra: Optional[dict] = None):
        self.code = code
        self.extra = extra or {}
        super().__init__(message or MESSAGES.get(code, code))


@dataclass
class License:
    token: str
    username: str
    role: str
    session_id: str
    hardware_id: str
    expires_at: float
    license_expires: Optional[str]
    offline: bool = False


def default_cache_path() -> str:
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        root = os.path.join(base, "Hammer")
    elif sys.platform == "darwin":
        root = os.path.expanduser("~/Library/Application Support/Hammer")
    else:
        root = os.path.expanduser("~/.hammer")
    return os.path.join(root, "auth", "license.json")


def _check_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme == "https":
        return url.rstrip("/")
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        return url.rstrip("/")
    raise AuthError("insecure_url")


class LicenseClient:
    def __init__(
        self,
        server_url: Optional[str] = None,
        public_key_b64: Optional[str] = None,
        cache_path: Optional[str] = None,
        device: Optional[dict] = None,
        app_version: str = "",
        http: Any = None,
        allow_insecure: bool = False,
        clock: Callable[[], float] = time.time,
    ):
        url = server_url or os.environ.get("HAMMER_AUTH_URL") or license_config.SERVER_URL
        self.server_url = url.rstrip("/") if allow_insecure else _check_url(url)
        self.public_key = license_config.PUBLIC_KEY_B64 if public_key_b64 is None else public_key_b64
        self.cache_path = cache_path or default_cache_path()
        self.usage_path = os.path.join(os.path.dirname(self.cache_path), "offline_usage.json")
        self.offline_login_path = os.path.join(os.path.dirname(self.cache_path), "offline_login.json")
        self._relogin: Optional[Tuple[str, str]] = None
        self.device = device or device_info()
        self.app_version = app_version
        self._http = http
        self._clock = clock

    # --- HTTP ---------------------------------------------------------------
    def _post(self, path: str, body: dict) -> dict:
        if not self.public_key:
            raise AuthError("not_configured")
        http = self._http
        if http is None:
            import requests as http
        try:
            resp = http.post(self.server_url + path, json=body, timeout=REQUEST_TIMEOUT)
        except Exception as exc:
            raise AuthError("server_unreachable") from exc
        try:
            data = resp.json()
        except Exception:
            data = {}
        if resp.status_code == 200 and isinstance(data, dict) and data:
            return data
        detail = data.get("detail") if isinstance(data, dict) else None
        if isinstance(detail, dict) and detail.get("code"):
            raise AuthError(detail["code"], detail.get("message", ""), detail)
        # Only a coded answer from the license server may refuse; relay/Wi-Fi/firewall pages count as "off".
        raise AuthError("server_unreachable")

    # --- tokens / cache -----------------------------------------------------
    def _license_from_token(self, token: str, offline: bool = False) -> License:
        try:
            p = tokens.verify(token, self.public_key, now=self._clock())
        except tokens.TokenError as exc:
            raise AuthError("bad_response", str(exc)) from exc
        if p.get("hw") != self.device["hardware_id"]:
            raise AuthError("bad_response", "License belongs to another computer.")
        return License(
            token=token,
            username=str(p.get("sub", "")),
            role=str(p.get("role", "user")),
            session_id=str(p.get("sid", "")),
            hardware_id=str(p.get("hw", "")),
            expires_at=float(p["exp"]),
            license_expires=p.get("lic_exp"),
            offline=offline,
        )

    def _save(self, lic: License) -> None:
        os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
        tmp = self.cache_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"token": lic.token, "checked_at": self._clock()}, fh)
        os.replace(tmp, self.cache_path)

    def clear_cache(self) -> None:
        try:
            os.remove(self.cache_path)
        except OSError:
            pass

    def _offline_usage(self) -> list:
        try:
            with open(self.usage_path, encoding="utf-8") as fh:
                entries = json.load(fh)
            return entries if isinstance(entries, list) else []
        except (OSError, ValueError):
            return []

    def _note_offline_use(self) -> None:
        """Extend the current 'used while the server was off' period, or start a new one after a gap."""
        now = self._clock()
        entries = self._offline_usage()
        if entries and now - float(entries[-1].get("end", 0)) <= OFFLINE_GAP_SECONDS:
            entries[-1]["end"] = now
        else:
            entries.append({"start": now, "end": now, "hostname": self.device.get("hostname", ""),
                            "local_ips": list(self.device.get("local_ips", []))[:5]})
        entries = entries[-MAX_OFFLINE_ENTRIES:]
        os.makedirs(os.path.dirname(self.usage_path), exist_ok=True)
        tmp = self.usage_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(entries, fh)
        os.replace(tmp, self.usage_path)

    def _clear_offline_usage(self) -> None:
        try:
            os.remove(self.usage_path)
        except OSError:
            pass

    def cached_license(self) -> Optional[License]:
        """Saved license if it is genuine, for this computer, unexpired, and the clock was not turned back."""
        try:
            with open(self.cache_path, encoding="utf-8") as fh:
                saved = json.load(fh)
            if self._clock() + CLOCK_SKEW_SECONDS < float(saved.get("checked_at", 0)):
                return None
            lic = self._license_from_token(str(saved["token"]), offline=True)
        except (OSError, ValueError, KeyError, TypeError, AuthError):
            return None
        self._save(lic)
        return lic

    # --- offline login ------------------------------------------------------
    def _save_offline_login(self, token: str) -> None:
        os.makedirs(os.path.dirname(self.offline_login_path), exist_ok=True)
        tmp = self.offline_login_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"token": token, "checked_at": self._clock()}, fh)
        os.replace(tmp, self.offline_login_path)

    def clear_offline_login(self) -> None:
        try:
            os.remove(self.offline_login_path)
        except OSError:
            pass

    def _offline_check(self, token: str, username: str, password: str) -> Optional[License]:
        """License from a saved login token or a license key: None if it is not genuine, unexpired,
        for this computer (saved login) and this username; AuthError if the password is wrong."""
        try:
            p = tokens.verify(token, self.public_key, now=self._clock())
            if str(p.get("sub", "")).lower() != username.strip().lower() or not p.get("pwv"):
                return None
            if p.get("aud") == "key":
                lic = License(token=token, username=str(p["sub"]), role=str(p.get("role", "user")), session_id="",
                              hardware_id=self.device["hardware_id"], expires_at=float(p["exp"]),
                              license_expires=p.get("lic_exp"), offline=True)
                typed = tokens.key_verifier(password, str(p["salt"]))
            else:
                lic = self._license_from_token(token, offline=True)
                typed = tokens.password_verifier(lic.username, password, self.device["hardware_id"])
        except (ValueError, KeyError, TypeError, AuthError, tokens.TokenError):
            return None
        if not hmac.compare_digest(str(p["pwv"]), typed):
            raise AuthError("bad_credentials")
        return lic

    def _offline_login(self, username: str, password: str, license_key: str = "") -> Optional[License]:
        """Log in against the saved login (or, failing that, the license key) when the server is unreachable."""
        lic = None
        key = "".join(license_key.split())
        try:
            with open(self.offline_login_path, encoding="utf-8") as fh:
                saved = json.load(fh)
            if self._clock() + CLOCK_SKEW_SECONDS >= float(saved.get("checked_at", 0)):
                lic = self._offline_check(str(saved["token"]), username, password)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        except AuthError:
            if not key:
                raise
        if lic is None and key:
            lic = self._offline_check(key, username, password)
        if lic is None:
            return None
        self._save_offline_login(lic.token)
        self._relogin = (lic.username, password)
        return lic

    # --- API ----------------------------------------------------------------
    def _login_online(self, username: str, password: str) -> License:
        try:
            data = self._post("/api/login", {
                "username": username, "password": password,
                "device": self.device, "app_version": self.app_version,
            })
        except AuthError as exc:
            if exc.code in REFUSED_FOR_GOOD:
                self.clear_offline_login()
            raise
        token = str(data.get("token", ""))
        lic = self._license_from_token(token)
        self._save(lic)
        self._save_offline_login(token)
        self._relogin = None
        return lic

    def login(self, username: str, password: str, license_key: str = "") -> License:
        """Online login; when the server is unreachable, offline login against the last online one
        or the license key."""
        try:
            return self._login_online(username, password)
        except AuthError as exc:
            if exc.code != "server_unreachable":
                raise
            lic = self._offline_login(username, password, license_key)
            if lic is None:
                raise AuthError("bad_license_key" if license_key.strip() else "first_login_needs_server") from exc
            return lic

    def change_password(self, username: str, old_password: str, new_password: str) -> None:
        self._post("/api/change_password", {
            "username": username, "old_password": old_password,
            "new_password": new_password, "device": self.device,
        })

    def heartbeat(self, lic: License) -> License:
        """Fresh license from the server; while the server is off, the current one until it expires.

        Raises AuthError when the server refuses (revoked/disabled/blocked/expired) or when
        the license ran out (account expiry) while the server was off.
        """
        if self._relogin is not None:
            try:
                fresh = self._login_online(*self._relogin)
            except AuthError as exc:
                if exc.code != "server_unreachable":
                    self._relogin = None
                    self.clear_cache()
                    raise
                if lic.expires_at <= self._clock():
                    raise AuthError("license_expired" if lic.license_expires else "session_expired") from exc
                self._note_offline_use()
                lic.offline = True
                return lic
            return self.heartbeat(fresh)
        usage = self._offline_usage()
        try:
            data = self._post("/api/heartbeat", {
                "token": lic.token, "app_version": self.app_version,
                "device": self.device, "offline_usage": usage,
            })
        except AuthError as exc:
            if exc.code != "server_unreachable":
                self._clear_offline_usage()
                self.clear_cache()
                if exc.code in REFUSED_FOR_GOOD:
                    self.clear_offline_login()
                raise
            if lic.expires_at <= self._clock():
                self.clear_cache()
                raise AuthError("license_expired" if lic.license_expires else "session_expired") from exc
            self._note_offline_use()
            lic.offline = True
            self._save(lic)
            return lic
        self._clear_offline_usage()
        fresh = self._license_from_token(str(data.get("token", "")))
        self._save(fresh)
        return fresh

    def logout(self, lic: Optional[License]) -> None:
        """Ends this session; the saved offline login stays so the same user can log in again offline."""
        self._relogin = None
        if lic is not None:
            try:
                self._post("/api/logout", {"token": lic.token})
            except AuthError:
                pass
        self.clear_cache()
