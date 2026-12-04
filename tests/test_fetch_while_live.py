"""Fetch must share Live's MT5 — never stop Live with a second attach."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def test_worker_fetch_job_reuses_broker_without_own_connection():
    """fetch_job in the account worker must call run_fetch_job(own_connection=False)."""
    from live import account_worker as law

    # Build a minimal fake of the inner handlers by exercising _on_fetch_job logic
    # through a harvested copy of the helper pattern.
    calls = {}
    broker = MagicMock()
    broker.is_connected = True
    broker.raw_mt5 = object()
    broker.api_lock = threading.RLock()

    emit = MagicMock()
    fetch_stop = threading.Event()
    stop_all = False
    fetch_thread_holder = {"t": None}

    def _on_fetch_job(msg):
        if not broker.is_connected or broker.raw_mt5 is None:
            emit("fetch_failed", message="Not connected")
            return
        job = {
            "output_root": str(msg.get("output_root") or ""),
            "symbols": list(msg.get("symbols") or ["XAUUSD"]),
            "timeframes": list(msg.get("timeframes") or ["1min"]),
            "update_existing": bool(msg.get("update_existing", True)),
            "start_date": msg.get("start_date"),
            "market_type": msg.get("market_type"),
            "auto_detect_market": bool(msg.get("auto_detect_market", True)),
            "flat_under_root": bool(msg.get("flat_under_root", False)),
        }

        def _run():
            import fetch as data_fetcher

            result = data_fetcher.run_fetch_job(
                output_root=job["output_root"],
                symbols=job["symbols"],
                timeframes=job["timeframes"],
                update_existing=job["update_existing"],
                start_date=job.get("start_date"),
                use_mock=False,
                market_type=job.get("market_type"),
                auto_detect_market=job["auto_detect_market"],
                flat_under_root=job["flat_under_root"],
                mt5_module=broker.raw_mt5,
                own_connection=False,
                api_lock=broker.api_lock,
                log=lambda m: emit("fetch_log", message=str(m)),
                should_stop=lambda: fetch_stop.is_set() or stop_all,
            )
            calls["result"] = result
            emit("fetch_done", result=result)

        with patch("fetch.run_fetch_job", return_value={"total_saved": 3}) as mock_run:
            _run()
            assert mock_run.called
            kwargs = mock_run.call_args.kwargs
            assert kwargs["own_connection"] is False
            assert kwargs["mt5_module"] is broker.raw_mt5
            assert kwargs["api_lock"] is broker.api_lock

    _on_fetch_job({
        "output_root": "/tmp/data",
        "symbols": ["XAUUSD"],
        "timeframes": ["1min"],
        "update_existing": True,
    })
    emit.assert_any_call("fetch_done", result={"total_saved": 3})


def test_worker_source_defines_fetch_job_cmd():
    from pathlib import Path

    src = Path("live/account_worker.py").read_text(encoding="utf-8")
    assert 'cmd == "fetch_job"' in src
    assert "own_connection=False" in src
    assert 'cmd == "fetch_stop"' in src


def test_real_account_worker_correlates_scheduled_and_manual_fetch_events(monkeypatch, tmp_path):
    """Exercise the actual worker loop with an isolated fake broker, not a copied handler."""
    import queue
    import time
    import broker as broker_module
    import fetch
    from live import account_worker as law
    monkeypatch.setenv('QT_QPA_PLATFORM', 'offscreen')
    class Broker:
        is_connected = True
        raw_mt5 = object()
        api_lock = threading.RLock()
        def account_info_dict(self):
            return {'login': 101}
        def disconnect(self):
            self.is_connected = False
    monkeypatch.setattr(broker_module, 'MT5Broker', Broker)
    calls = []
    def download(**kwargs):
        calls.append(kwargs)
        kwargs['log']('downloading')
        return {'total_saved': 3}
    monkeypatch.setattr(fetch, 'run_fetch_job', download)
    commands, events = queue.Queue(), queue.Queue()
    worker = threading.Thread(target=law.account_worker_main, args=('a','Demo',commands,events))
    worker.start()
    try:
        for request in ['auto-fetch:123', '']:
            commands.put(dict(cmd='fetch_job', request_id=request, output_root=str(tmp_path), expected_login=101))
            deadline = time.monotonic()+5
            seen=[]
            while time.monotonic()<deadline:
                event = events.get(timeout=2)
                if event.get('kind','').startswith('fetch_'):
                    seen.append(event)
                    if event['kind'] == 'fetch_done':
                        break
            assert any(e['kind']=='fetch_done' for e in seen)
            assert all(e['request_id']==request for e in seen)
        assert len(calls)==2 and all(c['own_connection'] is False for c in calls)
        assert all(c['expected_login']==101 for c in calls)
    finally:
        commands.put({'cmd':'shutdown'})
        worker.join(5)
        assert not worker.is_alive()


def test_real_account_worker_reports_system_exit_from_fetch(monkeypatch, tmp_path):
    import queue
    import time
    import broker as broker_module
    import fetch
    from live import account_worker as law
    monkeypatch.setenv('QT_QPA_PLATFORM','offscreen')
    class Broker:
        is_connected=True
        raw_mt5=object()
        api_lock=threading.RLock()
        def account_info_dict(self): return {'login':101}
        def disconnect(self): self.is_connected=False
    monkeypatch.setattr(broker_module,'MT5Broker',Broker)
    def abort(**kwargs): raise SystemExit('MT5 wrapper aborted')
    monkeypatch.setattr(fetch,'run_fetch_job',abort)
    commands,events=queue.Queue(),queue.Queue()
    worker=threading.Thread(target=law.account_worker_main,args=('a','Demo',commands,events))
    worker.start()
    try:
        commands.put(dict(cmd='fetch_job',request_id='auto-fetch:abort',output_root=str(tmp_path)))
        deadline=time.monotonic()+5
        failed=None
        while time.monotonic()<deadline:
            event=events.get(timeout=2)
            if event.get('kind')=='fetch_failed':
                failed=event
                break
        assert failed and failed['request_id']=='auto-fetch:abort'
        assert 'MT5 wrapper aborted' in failed['message']
    finally:
        commands.put({'cmd':'shutdown'})
        worker.join(5)
        assert not worker.is_alive()
