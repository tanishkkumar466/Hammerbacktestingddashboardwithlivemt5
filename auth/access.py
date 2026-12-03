"""Signed-role authorization shared by the UI, API and trading workers.

Normal users are backtest-only. Admins/managers retain Live access. A source
checkout without a login is the development mode; packaged apps fail closed.
"""
from __future__ import annotations
import sys
from auth import tokens, license_config

_session_token = None


def set_session_token(token):
    global _session_token
    _session_token = token


def session_token():
    return _session_token


def live_allowed(token=None, *, explicit=False):
    value = token if explicit else _session_token
    if value is None:
        return not getattr(sys, 'frozen', False)
    try:
        claims = tokens.verify(value, license_config.PUBLIC_KEY_B64)
        return claims.get('aud') in ('app', 'key') and claims.get('role') in ('admin', 'manager')
    except (tokens.TokenError, ValueError, TypeError, OverflowError):
        return False


def require_live():
    if not live_allowed():
        raise PermissionError('This account is backtest-only. Live trading is available to admin/manager accounts. You can still save and share strategy presets.')
