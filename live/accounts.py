"""Live accounts and strategy slots.

Phase 1: multiple slots (TF/magic) per MT5 login.
Phase 2: each Live account can run in its own worker process so two logins
trade in parallel (MetaTrader5 Python is process-global).
"""

from __future__ import annotations

import json
import os
import uuid
import hashlib
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple


# Small magics, reserved series per account: 1100–1199, 1200–1299, …
MAGIC_BASE = 1100
MAGIC_SERIES_SIZE = 100
LEGACY_MAGIC_MIN = 1_000_000
# data/spot and data/futures are the legacy market folders, not account folders
RESERVED_DATA_SLUGS = ("spot", "futures")


def data_folder_slug(name: str) -> str:
    """
    Filesystem-safe folder under data/ for an account, e.g. 'IC Markets' → 'ic_markets'.
    Layout: data/<slug>/<symbol>/<timeframe>/…
    """
    raw = (name or "").strip().lower()
    if not raw:
        return "account"
    out = []
    prev_us = False
    for ch in raw:
        if ch.isalnum():
            out.append(ch)
            prev_us = False
        elif ch in (" ", "-", "_", ".", "/"):
            if not prev_us and out:
                out.append("_")
                prev_us = True
    slug = "".join(out).strip("_")
    return slug or "account"


def normalize_hhmm(raw: Optional[str]) -> str:
    """Return 'HH:MM' from user text, or '' if empty / invalid."""
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        if ":" in text:
            hh_s, mm_s = text.split(":", 1)
            hh, mm = int(hh_s), int(mm_s.split()[0] if mm_s else 0)
        else:
            hh, mm = int(text), 0
        if hh < 0 or hh > 23 or mm < 0 or mm > 59:
            return ""
        return f"{hh:02d}:{mm:02d}"
    except (TypeError, ValueError):
        return ""


@dataclass
class LiveAccount:
    id: str
    name: str
    login: str = ""
    server: str = ""
    terminal_path: str = ""
    max_daily_loss_usd: float = 100.0
    # 0 = use Live Settings global default; >0 = this account only (hot-reloadable)
    max_spread_points: float = 0.0
    magic_base: int = MAGIC_BASE
    flatten_hhmm: str = ""  # "15:55" local system clock; empty = off
    # Auto Start all / Stop live at local clock (empty = off)
    schedule_start_hhmm: str = ""
    schedule_stop_hhmm: str = ""
    # Read only migration value for desk files written before dry-run became per-slot.
    dry_run: bool = True
    # Optional override for data/<folder>/… (empty = derive from name)
    data_folder: str = ""
    # In-memory only — never written to live_desk.json
    password: str = ""

    @staticmethod
    def new(name: str = "Account", magic_base: int = MAGIC_BASE) -> "LiveAccount":
        return LiveAccount(
            id=str(uuid.uuid4())[:8],
            name=name.strip() or "Account",
            magic_base=int(magic_base),
        )

    def magic_range(self) -> Tuple[int, int]:
        base = int(self.magic_base or MAGIC_BASE)
        return base, base + MAGIC_SERIES_SIZE - 1

    def data_slug(self) -> str:
        custom = (self.data_folder or "").strip()
        return data_folder_slug(custom if custom else self.name)


@dataclass
class LiveSlot:
    id: str
    account_id: str
    name: str
    symbol: str = "XAUUSD"
    timeframe: str = "3m"
    magic: int = MAGIC_BASE
    volume: str = "0.01"
    enabled: bool = True
    # Saved strategy file under presets/ — empty means use the Parameters panel
    preset_file: str = ""
    # Telegram: when False, this slot does not send alerts (manager toggle)
    notify_enabled: bool = True
    # Each strategy chooses its own paper/live mode. New and migrated slots are safe by default.
    dry_run: bool = True
    # Persisted recovery details. A process is never restarted automatically after a crash.
    last_run_state: str = "stopped"  # stopped | running | interrupted
    last_run_started_at: str = ""
    last_strategy_label: str = ""
    last_pattern_label: str = ""
    last_journal_dir: str = ""

    @staticmethod
    def new(account_id: str, name: str, magic: int) -> "LiveSlot":
        return LiveSlot(
            id=str(uuid.uuid4())[:8],
            account_id=account_id,
            name=name.strip() or "Slot",
            magic=int(magic),
        )


@dataclass
class LiveDesk:
    accounts: List[LiveAccount] = field(default_factory=list)
    slots: List[LiveSlot] = field(default_factory=list)
    active_account_id: str = ""
    # Last global schedule values shown in Live manager (Apply copies onto accounts)
    global_start_hhmm: str = ""
    global_stop_hhmm: str = ""
    # Runtime-only persistence state; desk_to_dict deliberately excludes these.
    load_warning: str = field(default="", repr=False, compare=False)
    _save_blocked: bool = field(default=False, repr=False, compare=False)
    _storage_path: str = field(default="", repr=False, compare=False)
    _storage_revision: Optional[str] = field(default=None, repr=False, compare=False)

    def ensure_defaults(self) -> None:
        if not self.accounts:
            acc = LiveAccount.new("Primary", MAGIC_BASE)
            self.accounts.append(acc)
            self.active_account_id = acc.id
        if not self.active_account_id:
            self.active_account_id = self.accounts[0].id
        self.ensure_magic_series()
        if not self.slots:
            acc = self.account_by_id(self.active_account_id) or self.accounts[0]
            self.slots.append(LiveSlot.new(acc.id, "Slot 1", self.next_magic_for_account(acc.id)))

    def ensure_magic_series(self) -> None:
        used_bases: set = set()
        for acc in self.accounts:
            base = int(acc.magic_base or 0)
            if base < MAGIC_BASE or base >= LEGACY_MAGIC_MIN or base in used_bases:
                base = MAGIC_BASE
                while base in used_bases:
                    base += MAGIC_SERIES_SIZE
                acc.magic_base = base
            used_bases.add(acc.magic_base)
            lo, hi = acc.magic_range()
            for i, slot in enumerate(self.slots_for_account(acc.id)):
                mag = int(slot.magic)
                if mag < lo or mag > hi or mag >= LEGACY_MAGIC_MIN:
                    slot.magic = lo + i
        self._uniquify_magics()

    def _uniquify_magics(self) -> None:
        seen: set = set()
        for slot in self.slots:
            acc = self.account_by_id(slot.account_id)
            lo, hi = acc.magic_range() if acc else (MAGIC_BASE, MAGIC_BASE + MAGIC_SERIES_SIZE - 1)
            mag = int(slot.magic)
            if mag in seen or mag < lo or mag > hi:
                mag = None
                for candidate in range(lo, hi + 1):
                    if candidate not in seen:
                        mag = candidate
                        break
                if mag is None:
                    # Series exhausted — keep original and let magics_unique() fail closed
                    mag = int(slot.magic)
                slot.magic = mag
            seen.add(int(slot.magic))

    def account_by_id(self, acc_id: str) -> Optional[LiveAccount]:
        for a in self.accounts:
            if a.id == acc_id:
                return a
        return None

    def data_folder_conflict(self, acc_id: str) -> str:
        """
        Why this account's data/<slug> folder is not its own ('' when it is): another
        account maps to the same folder, or the name is a reserved market folder.
        """
        acc = self.account_by_id(acc_id)
        if acc is None:
            return ""
        slug = acc.data_slug()
        if slug in RESERVED_DATA_SLUGS:
            return (
                f"'{acc.name}' saves into data/{slug}, which is the shared {slug} market folder. "
                "Set a different Data folder name for this account."
            )
        others = [a.name for a in self.accounts if a.id != acc.id and a.data_slug() == slug]
        if others:
            return (
                f"'{acc.name}' and {', '.join(repr(n) for n in others)} both save into data/{slug}, "
                "so their candles would mix. Give each account its own Data folder name."
            )
        return ""

    def slot_by_id(self, slot_id: str) -> Optional[LiveSlot]:
        for s in self.slots:
            if s.id == slot_id:
                return s
        return None

    def slots_for_account(self, acc_id: str) -> List[LiveSlot]:
        return [s for s in self.slots if s.account_id == acc_id]

    def next_slot_timeframe(self, account_id: str) -> str:
        used = {s.timeframe for s in self.slots_for_account(account_id)}
        for tf in ("3m", "5m", "15m", "30m", "1h", "10m", "1m"):
            if tf not in used:
                return tf
        return "3m"

    def next_account_magic_base(self) -> int:
        used = {int(a.magic_base or 0) for a in self.accounts}
        n = MAGIC_BASE
        while n in used:
            n += MAGIC_SERIES_SIZE
        return n

    def next_magic_for_account(self, account_id: str) -> int:
        acc = self.account_by_id(account_id)
        lo, hi = acc.magic_range() if acc else (MAGIC_BASE, MAGIC_BASE + MAGIC_SERIES_SIZE - 1)
        used = {int(s.magic) for s in self.slots}
        for n in range(lo, hi + 1):
            if n not in used:
                return n
        raise ValueError(
            f"Magic series full for this account ({lo}–{hi}). "
            f"Max {MAGIC_SERIES_SIZE} slots per account — remove a slot or add another account."
        )

    def next_magic(self) -> int:
        acc_id = self.active_account_id or (self.accounts[0].id if self.accounts else "")
        return self.next_magic_for_account(acc_id)

    def magics_unique(self) -> bool:
        vals = [int(s.magic) for s in self.slots]
        return len(vals) == len(set(vals))

    def magics_in_series(self) -> bool:
        for slot in self.slots:
            acc = self.account_by_id(slot.account_id)
            if acc is None:
                return False
            lo, hi = acc.magic_range()
            if int(slot.magic) < lo or int(slot.magic) > hi:
                return False
        return True

    def apply_global_schedule(
        self,
        *,
        start_hhmm: Optional[str] = None,
        stop_hhmm: Optional[str] = None,
        clear: bool = False,
    ) -> None:
        """Copy global start/stop onto every account (or clear schedules)."""
        if clear:
            self.global_start_hhmm = ""
            self.global_stop_hhmm = ""
            for acc in self.accounts:
                acc.schedule_start_hhmm = ""
                acc.schedule_stop_hhmm = ""
            return
        if start_hhmm is not None:
            self.global_start_hhmm = normalize_hhmm(start_hhmm)
            for acc in self.accounts:
                acc.schedule_start_hhmm = self.global_start_hhmm
        if stop_hhmm is not None:
            self.global_stop_hhmm = normalize_hhmm(stop_hhmm)
            for acc in self.accounts:
                acc.schedule_stop_hhmm = self.global_stop_hhmm

    def remove_slot(self, slot_id: str) -> bool:
        slot = self.slot_by_id(slot_id)
        if slot is None:
            return False
        if len(self.slots_for_account(slot.account_id)) <= 1:
            return False
        self.slots = [s for s in self.slots if s.id != slot_id]
        return True

    def remove_account(self, acc_id: str) -> bool:
        if len(self.accounts) <= 1:
            return False
        if self.account_by_id(acc_id) is None:
            return False
        self.slots = [s for s in self.slots if s.account_id != acc_id]
        self.accounts = [a for a in self.accounts if a.id != acc_id]
        if self.active_account_id == acc_id:
            self.active_account_id = self.accounts[0].id
        return True


def desk_to_dict(desk: LiveDesk) -> Dict[str, Any]:
    accounts = []
    for a in desk.accounts:
        row = asdict(a)
        row.pop("password", None)
        row.pop("dry_run", None)
        accounts.append(row)
    return {
        "active_account_id": desk.active_account_id,
        "global_start_hhmm": normalize_hhmm(getattr(desk, "global_start_hhmm", "")),
        "global_stop_hhmm": normalize_hhmm(getattr(desk, "global_stop_hhmm", "")),
        "accounts": accounts,
        "slots": [asdict(s) for s in desk.slots],
    }


def desk_from_dict(raw: Optional[Dict[str, Any]]) -> LiveDesk:
    desk = LiveDesk()
    if not raw:
        desk.ensure_defaults()
        return desk
    desk.active_account_id = str(raw.get("active_account_id") or "")
    desk.global_start_hhmm = normalize_hhmm(str(raw.get("global_start_hhmm") or ""))
    desk.global_stop_hhmm = normalize_hhmm(str(raw.get("global_stop_hhmm") or ""))
    for row in raw.get("accounts") or []:
        try:
            magic_base = int(row.get("magic_base") or MAGIC_BASE)
        except (TypeError, ValueError):
            magic_base = MAGIC_BASE
        desk.accounts.append(LiveAccount(
            id=str(row.get("id") or uuid.uuid4().hex[:8]),
            name=str(row.get("name") or "Account"),
            login=str(row.get("login") or ""),
            server=str(row.get("server") or ""),
            terminal_path=str(row.get("terminal_path") or ""),
            max_daily_loss_usd=float(row.get("max_daily_loss_usd") or 100.0),
            max_spread_points=float(row.get("max_spread_points") or 0.0),
            magic_base=magic_base,
            flatten_hhmm=normalize_hhmm(str(row.get("flatten_hhmm") or "")),
            schedule_start_hhmm=normalize_hhmm(str(row.get("schedule_start_hhmm") or "")),
            schedule_stop_hhmm=normalize_hhmm(str(row.get("schedule_stop_hhmm") or "")),
            dry_run=bool(row["dry_run"]) if "dry_run" in row else True,
            data_folder=str(row.get("data_folder") or ""),
        ))
    accounts_by_id = {a.id: a for a in desk.accounts}
    for row in raw.get("slots") or []:
        try:
            magic = int(row.get("magic") or MAGIC_BASE)
        except (TypeError, ValueError):
            magic = MAGIC_BASE
        account_id = str(row.get("account_id") or "")
        legacy_account = accounts_by_id.get(account_id)
        previous_state = str(row.get("last_run_state") or "stopped")
        # A saved running process cannot be trusted after reopening the app.
        if previous_state == "running":
            previous_state = "interrupted"
        desk.slots.append(LiveSlot(
            id=str(row.get("id") or uuid.uuid4().hex[:8]),
            account_id=account_id,
            name=str(row.get("name") or "Slot"),
            symbol=str(row.get("symbol") or "XAUUSD"),
            timeframe=str(row.get("timeframe") or "3m"),
            magic=magic,
            volume=str(row.get("volume") or "0.01"),
            enabled=bool(row.get("enabled", True)),
            preset_file=str(row.get("preset_file") or ""),
            notify_enabled=bool(row.get("notify_enabled", True)),
            dry_run=bool(row["dry_run"]) if "dry_run" in row else bool(getattr(legacy_account, "dry_run", True)),
            last_run_state=previous_state,
            last_run_started_at=str(row.get("last_run_started_at") or ""),
            last_strategy_label=str(row.get("last_strategy_label") or ""),
            last_pattern_label=str(row.get("last_pattern_label") or ""),
            last_journal_dir=str(row.get("last_journal_dir") or ""),
        ))
    desk.ensure_defaults()
    if desk.slots and not desk.slots[0].account_id and desk.accounts:
        for s in desk.slots:
            if not s.account_id:
                s.account_id = desk.accounts[0].id
    return desk


def _revision(data: Optional[bytes]) -> Optional[str]:
    return hashlib.sha256(data).hexdigest() if data is not None else None


def _read_bytes(path: str) -> Optional[bytes]:
    try:
        with open(path, 'rb') as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def _decode_desk(data: bytes) -> LiveDesk:
    raw = json.loads(data.decode('utf-8-sig'))
    if (not isinstance(raw, dict) or not isinstance(raw.get('accounts'), list)
            or not raw['accounts'] or not isinstance(raw.get('slots'), list)):
        raise ValueError('Invalid Live accounts/slots structure')
    if any(not isinstance(row, dict) for row in raw['accounts'] + raw['slots']):
        raise ValueError('Invalid Live account or slot record')
    if any(not isinstance(row.get('id'), str) or not row['id'].strip()
           for row in raw['accounts'] + raw['slots']):
        raise ValueError('Missing account or slot ID; refusing to generate a replacement identity')
    if any(not isinstance(row.get('account_id'), str) or not row['account_id'].strip()
           for row in raw['slots']):
        raise ValueError('Missing slot account assignment')
    json.dumps(raw, allow_nan=False)  # Reject NaN/Infinity instead of persisting invalid settings.
    desk = desk_from_dict(raw)
    ids = [a.id for a in desk.accounts]
    slot_ids = [s.id for s in desk.slots]
    if len(ids) != len(set(ids)) or len(slot_ids) != len(set(slot_ids)):
        raise ValueError('Duplicate account or slot IDs')
    if any(s.account_id not in ids for s in desk.slots):
        raise ValueError('A slot references an unavailable account')
    if desk.active_account_id not in ids:
        desk.active_account_id = ids[0]
    return desk


def desk_backup_paths(path: str) -> List[str]:
    return [path + '.bak', path + '.bak.1', path + '.bak.2']


def load_desk(path: str) -> LiveDesk:
    path = os.path.abspath(path) if path else ''
    data, error = None, ''
    try:
        data = _read_bytes(path) if path else None
        if data is not None:
            desk = _decode_desk(data)
            desk._storage_path, desk._storage_revision = path, _revision(data)
            return desk
    except (OSError, ValueError, TypeError, AttributeError, UnicodeError) as exc:
        error = str(exc)
    for backup in desk_backup_paths(path) if path else []:
        try:
            previous = _read_bytes(backup)
            if previous is None:
                continue
            desk = _decode_desk(previous)
            desk._storage_path, desk._storage_revision = path, _revision(data)
            desk.load_warning = ('Live configuration could not be loaded. Recovered accounts and slots from '
                                 + backup + '. Review them before starting. Automatic clock actions are disabled for this session.')
            return desk
        except (OSError, ValueError, TypeError, AttributeError, UnicodeError):
            continue
    desk = LiveDesk()
    desk.ensure_defaults()
    desk._storage_path, desk._storage_revision = path, _revision(data)
    if error or data is not None:
        desk._save_blocked = True
        desk.load_warning = ('Live configuration could not be read: ' + path + '. ' + error
                             + ' No valid backup was found. Saving and starting Live are blocked to preserve recovery evidence.')
    elif path and os.path.basename(os.path.dirname(path)) == 'live' and os.path.basename(os.path.dirname(os.path.dirname(path))) == 'output':
        root = os.path.dirname(os.path.dirname(os.path.dirname(path)))
        journals = os.path.join(root, 'logs', 'live', 'accounts')
        try:
            has_history = os.path.isdir(journals) and bool(os.listdir(journals))
        except OSError:
            has_history = True  # Unreadable history must not justify resetting the desk.
        if has_history:
            desk._save_blocked = True
            desk.load_warning = ('Live trade journals exist, but ' + path + ' is missing. '
                                 'Saving and starting Live are blocked. Locate the old configuration or restore a backup; the journals have not been changed.')
    return desk


@contextmanager
def _desk_lock(path: str):
    # OS locks are released on process exit, unlike stale exclusive-create lock files.
    with open(path + '.lock', 'a+b') as lock:
        lock.seek(0, os.SEEK_END)
        if lock.tell() == 0:
            lock.write(b'0'); lock.flush()
        lock.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            lock.seek(0)
            if os.name == 'nt':
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _atomic_desk_write(path: str, data: bytes) -> None:
    fd, temporary = tempfile.mkstemp(prefix='.live_desk-', suffix='.tmp', dir=os.path.dirname(path) or '.')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data); handle.flush(); os.fsync(handle.fileno())
        os.replace(temporary, path)
        if os.name != 'nt':
            # Persist the rename metadata too where directory fsync is supported.
            try:
                directory = os.open(os.path.dirname(path) or '.', os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                pass
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def save_desk(path: str, desk: LiveDesk) -> None:
    if desk._save_blocked:
        raise OSError(desk.load_warning)
    path = os.path.abspath(path)
    data = json.dumps(desk_to_dict(desk), indent=2, allow_nan=False).encode('utf-8')
    _decode_desk(data)  # Never replace a valid desk with an unusable structure.
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with _desk_lock(path):
        current = _read_bytes(path)
        if current is not None and desk._storage_path != path:
            raise OSError('An existing Live desk must be loaded before saving. Use explicit recovery to replace it; the current file was preserved.')
        if desk._storage_path == path and _revision(current) != desk._storage_revision:
            raise OSError('Live configuration changed on disk. Another Hammer instance may be using it. Reload before saving; existing accounts were preserved.')
        if current is not None:
            try:
                _decode_desk(current)
            except (ValueError, TypeError, AttributeError, UnicodeError):
                # A recovered backup may repair the file, but retain the damaged bytes.
                if not desk.load_warning:
                    raise OSError('Existing Live configuration is damaged. Load a recovery copy before saving.')
                _atomic_desk_write(path + '.corrupt-' + uuid.uuid4().hex[:12], current)
            else:
                backups = desk_backup_paths(path)
                for source, destination in reversed(list(zip(backups, backups[1:]))):
                    previous = _read_bytes(source)
                    if previous is not None:
                        _atomic_desk_write(destination, previous)
                _atomic_desk_write(backups[0], current)
        elif not os.path.isfile(path + '.bak'):
            _atomic_desk_write(path + '.bak', data)
        _atomic_desk_write(path, data)
        desk._storage_path, desk._storage_revision = path, _revision(data)


def read_desk_snapshot(path: str) -> LiveDesk:
    """Read one exact recovery file; do not silently select another backup."""
    data = _read_bytes(path)
    if data is None:
        raise OSError('Recovery file not found')
    return _decode_desk(data)


def restore_desk(path: str, source: str) -> LiveDesk:
    """Explicit offline restore. Keep evidence and require review before any trading."""
    desk = read_desk_snapshot(source)
    path = os.path.abspath(path)
    desk._storage_path, desk._storage_revision = path, _revision(_read_bytes(path))
    desk.load_warning = 'Manual recovery: review accounts and slots before enabling trading.'
    desk.global_start_hhmm = desk.global_stop_hhmm = ''
    for account in desk.accounts:
        account.schedule_start_hhmm = account.schedule_stop_hhmm = account.flatten_hhmm = ''
    for slot in desk.slots:
        slot.enabled = False
        slot.last_run_state = 'interrupted'
    save_desk(path, desk)
    return desk
