"""Support requests over the existing authenticated HTTPS license connection."""
from __future__ import annotations
import json
import math
import platform
import re
from pathlib import Path

MAX_DIAGNOSTICS = 120_000
_PRIVATE = re.compile(r'password|passwd|secret|token|credential|api.?key|private.?key|authorization|(?:^|[_ -])pass(?:$|[_ -])', re.I)


def sanitize(value):
    if isinstance(value, dict):
        return {str(k): ('[redacted]' if _PRIVATE.search(str(k)) else sanitize(v)) for k,v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize(v) for v in value]
    if isinstance(value, str):
        value = value.replace(str(Path.home()), '~')
        value = re.sub(r'\b(?:gh[pousr]_[A-Za-z0-9]{25,}|github_pat_[A-Za-z0-9_]{30,})\b', '[redacted]', value)
        value = re.sub(r'\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{20,}(?:\.[A-Za-z0-9_-]{20,})?\b', '[redacted]', value)
        value = re.sub(r'(?i)(bearer\s+)[A-Za-z0-9_.=-]+', r'\1[redacted]', value)
        value = re.sub(r'''(?i)((?:password|passwd|smtp_pass|token|secret|api[_ -]?key)\s*[=:]\s*)(?:"[^"]*"|'[^']*'|[^\s,;]+)''', r'\1[redacted]', value)
        value = re.sub(r'(https?://)[^/\s:@]+:[^@\s/]+@', r'\1[redacted]@', value)
        return value
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (bool,int,float)):
        return value
    return str(value)


def diagnostics(preset=None, status=None):
    from version import __version__, build_commit
    result = dict(app_version=__version__, commit=build_commit(), os=platform.system(),
                  os_version=platform.release(), python=platform.python_version(), status=status or {})
    if preset is not None:
        result['preset'] = preset
    clean = sanitize(result)
    blob = json.dumps(clean, indent=2, ensure_ascii=False, allow_nan=False)
    if len(blob.encode('utf-8')) > MAX_DIAGNOSTICS:
        raise ValueError('This diagnostic report is too large. Send it without the preset.')
    return clean


def request(client, license, action, **payload):
    if license is None or not license.session_id:
        raise ValueError('Connect and log in to your Hammer server before using support. Offline license keys cannot submit messages.')
    return client._post('/api/support/' + action, {'token': license.token, **payload})
