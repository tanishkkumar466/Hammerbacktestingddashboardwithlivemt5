"""API account passwords survive an app restart, but never as plain text on disk."""

from __future__ import annotations

import base64
import json
import sys

import pytest

from API import secret_store
from API.accounts import ApiAccount, ApiAccountStore, load_accounts, save_accounts


@pytest.fixture
def fake_dpapi(monkeypatch):
    """Reversible stand-in for DPAPI (the real one only exists on Windows)."""
    monkeypatch.setattr(secret_store, "protect",
                        lambda s: secret_store.PREFIX + base64.b64encode(s[::-1].encode()).decode() if s else "")

    def unprotect(stored):
        if not stored.startswith(secret_store.PREFIX):
            return ""
        return base64.b64decode(stored[len(secret_store.PREFIX):]).decode()[::-1]

    monkeypatch.setattr(secret_store, "unprotect", unprotect)


def _account(pw="S3cret!pw"):
    acc = ApiAccount.new("Demo 1")
    acc.login, acc.server, acc.password = "5001", "Broker-Demo", pw
    return acc


def test_password_is_back_after_restart(tmp_path, fake_dpapi):
    path = str(tmp_path / "accounts.json")
    save_accounts(path, ApiAccountStore([_account()]))
    again = load_accounts(path)
    assert again.accounts[0].password == "S3cret!pw"
    assert again.accounts[0].login == "5001"


def test_password_is_never_written_in_plain_text(tmp_path, fake_dpapi):
    path = tmp_path / "accounts.json"
    save_accounts(str(path), ApiAccountStore([_account()]))
    text = path.read_text(encoding="utf-8")
    assert "S3cret!pw" not in text
    row = json.loads(text)["accounts"][0]
    assert "password" not in row
    assert row["password_protected"].startswith(secret_store.PREFIX)


def test_without_encryption_nothing_is_stored(tmp_path, monkeypatch):
    monkeypatch.setattr(secret_store, "protect", lambda s: "")
    path = tmp_path / "accounts.json"
    save_accounts(str(path), ApiAccountStore([_account()]))
    row = json.loads(path.read_text(encoding="utf-8"))["accounts"][0]
    assert "S3cret!pw" not in path.read_text(encoding="utf-8")
    assert "password_protected" not in row


def test_empty_password_writes_no_secret(tmp_path, fake_dpapi):
    path = tmp_path / "accounts.json"
    save_accounts(str(path), ApiAccountStore([_account(pw="")]))
    assert "password_protected" not in json.loads(path.read_text(encoding="utf-8"))["accounts"][0]


def test_old_account_files_still_load(tmp_path, fake_dpapi):
    path = tmp_path / "accounts.json"
    path.write_text(json.dumps({"version": 1, "accounts": [
        {"id": "a1", "name": "Old", "login": "1", "server": "S"},
    ]}), encoding="utf-8")
    acc = load_accounts(str(path)).accounts[0]
    assert acc.name == "Old" and acc.password == ""


def test_secret_from_another_user_or_garbage_loads_as_blank():
    if secret_store.available():
        assert secret_store.unprotect(secret_store.PREFIX + base64.b64encode(b"not-a-dpapi-blob").decode()) == ""
    assert secret_store.unprotect("plain-text-password") == ""
    assert secret_store.unprotect("") == ""


def test_non_windows_never_stores_a_password():
    if sys.platform != "win32":
        assert secret_store.protect("pw") == ""


@pytest.mark.skipif(sys.platform != "win32", reason="real DPAPI")
def test_real_dpapi_round_trip():
    sealed = secret_store.protect("p@ss wörd 123")
    assert sealed.startswith(secret_store.PREFIX) and "p@ss" not in sealed
    assert secret_store.unprotect(sealed) == "p@ss wörd 123"
