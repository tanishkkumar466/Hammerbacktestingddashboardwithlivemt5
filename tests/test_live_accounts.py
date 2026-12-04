import json
import os

from live import accounts as la


def test_defaults_have_one_account_and_slot():
    desk = la.LiveDesk()
    desk.ensure_defaults()
    assert len(desk.accounts) == 1
    assert len(desk.slots) == 1
    assert desk.slots[0].account_id == desk.accounts[0].id
    assert desk.magics_unique()


def test_next_magic_skips_used():
    desk = la.LiveDesk()
    desk.ensure_defaults()
    desk.slots[0].magic = la.MAGIC_BASE
    desk.slots.append(la.LiveSlot.new(desk.accounts[0].id, "Slot 2", la.MAGIC_BASE + 1))
    assert desk.next_magic() == la.MAGIC_BASE + 2


def test_roundtrip_json(tmp_path):
    desk = la.LiveDesk()
    desk.ensure_defaults()
    acc = la.LiveAccount.new("Demo 2")
    acc.login = "12345"
    acc.server = "ICMarkets"
    desk.accounts.append(acc)
    desk.slots.append(la.LiveSlot.new(acc.id, "15m", desk.next_magic()))
    path = str(tmp_path / "desk.json")
    la.save_desk(path, desk)
    loaded = la.load_desk(path)
    assert len(loaded.accounts) == 2
    assert len(loaded.slots) == 2
    assert loaded.magics_unique()
    assert any(a.name == "Demo 2" for a in loaded.accounts)
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    assert "password" not in json.dumps(raw)


def test_account_max_spread_points_roundtrip(tmp_path):
    desk = la.LiveDesk()
    desk.ensure_defaults()
    desk.accounts[0].max_spread_points = 120.0
    path = str(tmp_path / "desk.json")
    la.save_desk(path, desk)
    loaded = la.load_desk(path)
    assert loaded.accounts[0].max_spread_points == 120.0


def test_slot_preset_file_roundtrip(tmp_path):
    desk = la.LiveDesk()
    desk.ensure_defaults()
    desk.slots[0].preset_file = "hammer_3m_rsi.json"
    path = str(tmp_path / "desk.json")
    la.save_desk(path, desk)
    loaded = la.load_desk(path)
    assert loaded.slots[0].preset_file == "hammer_3m_rsi.json"


def test_next_slot_timeframe_skips_used():
    desk = la.LiveDesk()
    desk.ensure_defaults()
    acc_id = desk.accounts[0].id
    desk.slots[0].timeframe = "3m"
    assert desk.next_slot_timeframe(acc_id) == "5m"
    desk.slots.append(la.LiveSlot.new(acc_id, "Slot 2", desk.next_magic()))
    desk.slots[-1].timeframe = "5m"
    assert desk.next_slot_timeframe(acc_id) == "15m"


def test_password_stripped_from_account_dict():
    acc = la.LiveAccount.new("Secret")
    acc.password = "not-in-file"
    desk = la.LiveDesk(accounts=[acc], slots=[], active_account_id=acc.id)
    desk.ensure_defaults()
    raw = la.desk_to_dict(desk)
    assert all("password" not in a for a in raw["accounts"])


def test_remove_slot_keeps_one_per_account():
    desk = la.LiveDesk()
    desk.ensure_defaults()
    acc = desk.accounts[0].id
    assert desk.remove_slot(desk.slots[0].id) is False
    extra = la.LiveSlot.new(acc, "Slot 2", desk.next_magic())
    desk.slots.append(extra)
    assert desk.remove_slot(extra.id) is True
    assert len(desk.slots) == 1


def test_each_account_gets_its_own_magic_series():
    desk = la.LiveDesk()
    desk.ensure_defaults()
    a1 = desk.accounts[0]
    a2 = la.LiveAccount.new("Two", desk.next_account_magic_base())
    desk.accounts.append(a2)
    desk.slots.append(la.LiveSlot.new(a2.id, "S", desk.next_magic_for_account(a2.id)))
    desk.ensure_magic_series()
    lo1, hi1 = a1.magic_range()
    lo2, hi2 = a2.magic_range()
    assert hi1 < lo2
    assert a1.magic_base == la.MAGIC_BASE
    assert a2.magic_base == la.MAGIC_BASE + la.MAGIC_SERIES_SIZE
    assert all(lo1 <= s.magic <= hi1 for s in desk.slots_for_account(a1.id))
    assert all(lo2 <= s.magic <= hi2 for s in desk.slots_for_account(a2.id))
    assert desk.magics_unique()
    assert desk.magics_in_series()


def test_legacy_large_magics_are_rewritten_into_series():
    desk = la.LiveDesk()
    desk.ensure_defaults()
    desk.slots[0].magic = 88_001_001
    desk.ensure_magic_series()
    lo, hi = desk.accounts[0].magic_range()
    assert lo <= desk.slots[0].magic <= hi
    assert desk.slots[0].magic < la.LEGACY_MAGIC_MIN


def test_remove_account_keeps_one():
    desk = la.LiveDesk()
    desk.ensure_defaults()
    assert desk.remove_account(desk.accounts[0].id) is False
    acc2 = la.LiveAccount.new("Two")
    desk.accounts.append(acc2)
    desk.slots.append(la.LiveSlot.new(acc2.id, "S", desk.next_magic()))
    first = desk.accounts[0].id
    assert desk.remove_account(first) is True
    assert len(desk.accounts) == 1
    assert desk.accounts[0].id == acc2.id
    assert all(s.account_id == acc2.id for s in desk.slots)


def test_next_magic_raises_when_series_full():
    desk = la.LiveDesk()
    desk.ensure_defaults()
    acc = desk.accounts[0]
    lo, hi = acc.magic_range()
    # Fill every magic in the series (including the default slot)
    desk.slots = [
        la.LiveSlot.new(acc.id, f"S{i}", lo + i) for i in range(hi - lo + 1)
    ]
    try:
        desk.next_magic_for_account(acc.id)
        assert False, "expected ValueError"
    except ValueError as exc:
        assert "full" in str(exc).lower() or "Max" in str(exc)


def test_many_accounts_get_isolated_magic_series():
    desk = la.LiveDesk()
    desk.ensure_defaults()
    for i in range(5):
        acc = la.LiveAccount.new(f"Acc{i + 2}", desk.next_account_magic_base())
        desk.accounts.append(acc)
        desk.slots.append(la.LiveSlot.new(acc.id, "S1", desk.next_magic_for_account(acc.id)))
    desk.ensure_magic_series()
    bases = [a.magic_base for a in desk.accounts]
    assert len(bases) == len(set(bases))
    assert desk.magics_unique()
    assert desk.magics_in_series()
    # No overlapping ranges
    ranges = [a.magic_range() for a in desk.accounts]
    for i, (lo_a, hi_a) in enumerate(ranges):
        for j, (lo_b, hi_b) in enumerate(ranges):
            if i >= j:
                continue
            assert hi_a < lo_b or hi_b < lo_a


def test_dry_run_persists_per_slot(tmp_path):
    desk = la.LiveDesk()
    desk.ensure_defaults()
    acc2 = la.LiveAccount.new("Two", desk.next_account_magic_base())
    desk.accounts.append(acc2)
    desk.slots[0].dry_run = False
    second = la.LiveSlot.new(acc2.id, "S", desk.next_magic_for_account(acc2.id))
    second.dry_run = True
    desk.slots.append(second)
    path = str(tmp_path / "desk.json")
    la.save_desk(path, desk)
    loaded = la.load_desk(path)
    by_id = {slot.id: slot for slot in loaded.slots}
    assert by_id[desk.slots[0].id].dry_run is False
    assert by_id[second.id].dry_run is True


def test_normalize_hhmm():
    assert la.normalize_hhmm("") == ""
    assert la.normalize_hhmm("9:5") == "09:05"
    assert la.normalize_hhmm("15:55") == "15:55"
    assert la.normalize_hhmm("25:00") == ""
    assert la.normalize_hhmm("bad") == ""


def test_apply_global_schedule_same_and_per_account(tmp_path):
    desk = la.LiveDesk()
    desk.ensure_defaults()
    a2 = la.LiveAccount.new("Two", desk.next_account_magic_base())
    desk.accounts.append(a2)
    desk.slots.append(la.LiveSlot.new(a2.id, "S", desk.next_magic_for_account(a2.id)))
    desk.apply_global_schedule(start_hhmm="09:15", stop_hhmm="15:55")
    assert desk.global_start_hhmm == "09:15"
    assert all(a.schedule_start_hhmm == "09:15" for a in desk.accounts)
    assert all(a.schedule_stop_hhmm == "15:55" for a in desk.accounts)
    # Per-account override
    desk.accounts[0].schedule_start_hhmm = "10:00"
    path = str(tmp_path / "desk.json")
    la.save_desk(path, desk)
    loaded = la.load_desk(path)
    assert loaded.accounts[0].schedule_start_hhmm == "10:00"
    assert loaded.accounts[1].schedule_start_hhmm == "09:15"
    desk.apply_global_schedule(clear=True)
    assert desk.global_start_hhmm == ""
    assert all(a.schedule_start_hhmm == "" for a in desk.accounts)


def test_dashboard_schedule_stop_closes_positions():
    """Global/schedule stop must flatten (close positions), not only halt bots."""
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "dashboard.py").read_text(encoding="utf-8")
    marker = "def _check_live_schedule_timers"
    idx = src.find(marker)
    assert idx > 0
    chunk = src[idx : idx + 2500]
    assert "_emergency_flatten_account" in chunk
    assert "stop slots + close positions" in chunk


def test_corrupt_configuration_without_backup_is_not_overwritten(tmp_path):
    import pytest
    path=tmp_path/'live_desk.json';original=b'{"accounts": [';path.write_bytes(original)
    desk=la.load_desk(str(path))
    assert desk._save_blocked and desk.load_warning
    with pytest.raises(OSError):la.save_desk(str(path),desk)
    assert path.read_bytes()==original


def test_atomic_save_failure_preserves_original_file(tmp_path,monkeypatch):
    import pytest
    path=tmp_path/'live_desk.json';desk=la.LiveDesk();desk.ensure_defaults();la.save_desk(str(path),desk)
    original=path.read_bytes();desk.accounts[0].name='Changed'
    replace=la.os.replace
    def fail_target(source,destination):
        if str(destination)==str(path):raise OSError('Simulated interrupted save')
        return replace(source,destination)
    monkeypatch.setattr(la.os,'replace',fail_target)
    with pytest.raises(OSError):la.save_desk(str(path),desk)
    assert path.read_bytes()==original
    assert not list(tmp_path.glob('.live_desk-*.tmp'))


def test_backup_recovery_preserves_damaged_file_and_slot_settings(tmp_path):
    path=tmp_path/'live_desk.json';desk=la.LiveDesk();desk.ensure_defaults()
    desk.accounts[0].name='Client account';desk.slots[0].preset_file='saved_strategy.json'
    desk.slots[0].dry_run=False;desk.slots[0].last_run_state='running'
    la.save_desk(str(path),desk);path.write_bytes(b'crashed half-write')
    recovered=la.load_desk(str(path))
    assert recovered.load_warning and not recovered._save_blocked
    assert recovered.accounts[0].name=='Client account'
    assert recovered.slots[0].preset_file=='saved_strategy.json'
    assert recovered.slots[0].last_run_state=='interrupted'
    assert recovered.slots[0].dry_run is False
    la.save_desk(str(path),recovered)
    assert list(tmp_path.glob('live_desk.json.corrupt-*'))[0].read_bytes()==b'crashed half-write'
    assert la.load_desk(str(path)).accounts[0].name=='Client account'


def test_stale_instance_cannot_overwrite_newer_accounts(tmp_path):
    import pytest
    path=tmp_path/'live_desk.json';desk=la.LiveDesk();desk.ensure_defaults();la.save_desk(str(path),desk)
    first=la.load_desk(str(path));second=la.load_desk(str(path))
    first.accounts.append(la.LiveAccount.new('Added in first window',1200));la.save_desk(str(path),first)
    second.accounts[0].name='Stale window'
    with pytest.raises(OSError,match='changed on disk'):la.save_desk(str(path),second)
    assert len(la.load_desk(str(path)).accounts)==2


def test_missing_file_recovers_backup_and_empty_schema_stays_protected(tmp_path):
    import pytest
    path=tmp_path/'live_desk.json';desk=la.LiveDesk();desk.ensure_defaults();la.save_desk(str(path),desk)
    path.unlink()
    assert la.load_desk(str(path)).load_warning
    path.write_text('{}');(tmp_path/'live_desk.json.bak').unlink()
    broken=la.load_desk(str(path))
    assert broken._save_blocked
    with pytest.raises(OSError):la.save_desk(str(path),broken)
    assert path.read_text()=='{}'


def test_backup_rotation_can_recover_when_latest_backup_is_broken(tmp_path):
    path=tmp_path/'live_desk.json';desk=la.LiveDesk();desk.ensure_defaults()
    for i in range(5):desk.accounts[0].name=f'Save {i}';la.save_desk(str(path),desk)
    path.write_text('broken');(tmp_path/'live_desk.json.bak').write_text('broken')
    recovered=la.load_desk(str(path))
    assert recovered.load_warning and recovered.accounts[0].name=='Save 2'


def test_restore_keeps_evidence_and_disables_automatic_trading(tmp_path):
    path=tmp_path/'live_desk.json';source=tmp_path/'older.json'
    desk=la.LiveDesk();desk.ensure_defaults();desk.accounts[0].schedule_start_hhmm='09:15'
    desk.accounts[0].flatten_hhmm='15:30';desk.slots[0].preset_file='client.json'
    la.save_desk(str(source),desk);path.write_text('old damaged evidence')
    restored=la.restore_desk(str(path),str(source))
    assert not restored.slots[0].enabled and restored.slots[0].last_run_state=='interrupted'
    assert restored.slots[0].preset_file=='client.json'
    assert restored.accounts[0].schedule_start_hhmm==restored.accounts[0].flatten_hhmm==''
    assert list(tmp_path.glob('live_desk.json.corrupt-*'))
    assert not la.load_desk(str(path)).load_warning


def test_existing_history_without_config_blocks_new_defaults(tmp_path):
    path=tmp_path/'output'/'live'/'live_desk.json'
    journal=tmp_path/'logs'/'live'/'accounts'/'client_123';journal.mkdir(parents=True)
    (journal/'account.log').write_text('Existing history')
    desk=la.load_desk(str(path))
    assert desk._save_blocked and 'journals exist' in desk.load_warning
    assert not path.exists()


def test_corrupt_schema_and_encoding_preserve_original_bytes(tmp_path):
    import pytest
    path=tmp_path/'live_desk.json'
    for payload in (b'[]',b'\xff\xfe',b'{"accounts":[null],"slots":[]}',b'{"accounts":[{"max_daily_loss_usd":"oops"}],"slots":[]}'):
        path.write_bytes(payload);desk=la.load_desk(str(path))
        assert desk._save_blocked
        with pytest.raises(OSError):la.save_desk(str(path),desk)
        assert path.read_bytes()==payload


def test_locked_desk_cannot_be_saved_by_another_writer(tmp_path):
    import pytest
    path=tmp_path/'live_desk.json';desk=la.LiveDesk();desk.ensure_defaults();la.save_desk(str(path),desk)
    original=path.read_bytes()
    with la._desk_lock(str(path)):
        with pytest.raises(OSError):la.save_desk(str(path),desk)
    assert path.read_bytes()==original


def test_new_default_object_cannot_replace_existing_accounts(tmp_path):
    import pytest
    path=str(tmp_path/'live_desk.json');desk=la.LiveDesk();desk.ensure_defaults()
    desk.accounts[0].name='Keep this account';la.save_desk(path,desk)
    original=open(path,'rb').read();fresh=la.LiveDesk();fresh.ensure_defaults()
    with pytest.raises(OSError,match='must be loaded'):la.save_desk(path,fresh)
    assert open(path,'rb').read()==original


def test_missing_ids_do_not_generate_new_account_or_slot_identities(tmp_path):
    path=tmp_path/'live_desk.json'
    for raw in ({'accounts':[{}],'slots':[]},
                {'accounts':[{'id':'account'}],'slots':[{'id':'slot'}]},
                {'accounts':[{'id':'account'}],'slots':[{'account_id':'account'}]}):
        path.write_text(json.dumps(raw));desk=la.load_desk(str(path))
        assert desk._save_blocked
        assert json.loads(path.read_text())==raw


def test_full_length_legacy_ids_remain_linked_during_recovery(tmp_path):
    path=tmp_path/'live_desk.json'
    account='12345678-1234-1234-1234-123456789abc'
    slot='87654321-4321-4321-4321-cba987654321'
    path.write_text(json.dumps({'active_account_id':account,'accounts':[{'id':account,'name':'Old account'}],
                               'slots':[{'id':slot,'account_id':account,'preset_file':'old.json'}]}))
    desk=la.load_desk(str(path))
    assert not desk._save_blocked and not desk.load_warning
    assert desk.accounts[0].id==account and desk.slots[0].id==slot
    assert desk.slots[0].account_id==account
    la.save_desk(str(path),desk)
    assert la.load_desk(str(path)).accounts[0].id==account


def test_invalid_recovery_file_does_not_modify_current_configuration(tmp_path):
    import pytest
    path=str(tmp_path/'live_desk.json');desk=la.LiveDesk();desk.ensure_defaults();la.save_desk(path,desk)
    original=open(path,'rb').read();source=tmp_path/'wrong.json';source.write_text('{bad')
    with pytest.raises(ValueError):la.restore_desk(path,str(source))
    assert open(path,'rb').read()==original


def test_killed_writer_preserves_accounts_and_releases_os_lock(tmp_path):
    import subprocess,sys,time
    path=tmp_path/'live_desk.json';ready=tmp_path/'writer_ready'
    desk=la.LiveDesk();desk.ensure_defaults();desk.accounts[0].name='Keep original'
    la.save_desk(str(path),desk);original=path.read_bytes()
    script='''
import os,sys,time
from pathlib import Path
from live import accounts as la
path,ready=sys.argv[1:]
desk=la.load_desk(path);desk.accounts[0].name='Interrupted change'
replace=os.replace
def pause_before_commit(source,destination):
    if str(destination)==path:
        Path(ready).write_text('ready')
        time.sleep(30)
    return replace(source,destination)
os.replace=pause_before_commit
la.save_desk(path,desk)
'''
    process=subprocess.Popen([sys.executable,'-c',script,str(path),str(ready)])
    try:
        deadline=time.monotonic()+5
        while not ready.exists() and time.monotonic()<deadline and process.poll() is None:time.sleep(.01)
        assert ready.exists(),'Writer did not reach the atomic commit boundary'
        process.kill();process.wait(timeout=5)
        assert path.read_bytes()==original
        recovered=la.load_desk(str(path));assert recovered.accounts[0].name=='Keep original'
        recovered.accounts[0].name='After restart';la.save_desk(str(path),recovered)
        assert la.load_desk(str(path)).accounts[0].name=='After restart'
    finally:
        if process.poll() is None:process.kill();process.wait(timeout=5)
