"""Package imports must remain spawn-safe and preserve existing engine references."""
import pickle
import subprocess
import sys


def test_accounts_and_ipc_import_without_loading_engine_or_qt():
    script='''
import sys
from live import accounts, account_ipc
assert 'live.engine' not in sys.modules
assert not any(name.startswith('PySide6') for name in sys.modules)
assert accounts.LiveAccount.new('Example').name=='Example'
assert account_ipc.AccountWorkerHandle('a','Example').account_id=='a'
'''
    subprocess.run([sys.executable,'-c',script],check=True,timeout=10)


def test_legacy_engine_pickle_globals_resolve_to_packaged_classes():
    import live
    from live import engine
    assert live.LiveRunConfig is engine.LiveRunConfig
    assert pickle.loads(b'clive\nLiveRunConfig\n.') is engine.LiveRunConfig
    assert pickle.loads(b'clive\nfind_bar_signal_outcome\n.') is engine.find_bar_signal_outcome
    config=engine.LiveRunConfig('XAUUSD','3m',.01,1100,1,2)
    restored=pickle.loads(pickle.dumps(config))
    assert restored==config and type(restored).__module__=='live.engine'


def test_account_worker_spawn_target_remains_importable_and_picklable():
    from live.account_worker import account_worker_main
    assert account_worker_main.__module__=='live.account_worker'
    assert pickle.loads(pickle.dumps(account_worker_main)) is account_worker_main
