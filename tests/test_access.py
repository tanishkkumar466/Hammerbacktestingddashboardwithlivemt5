import time
import pytest
from auth import access, tokens, license_config


@pytest.fixture(autouse=True)
def session(monkeypatch):
    monkeypatch.setattr(access,'_session_token',None)
    private,public=tokens.new_keypair()
    monkeypatch.setattr(license_config,'PUBLIC_KEY_B64',public)
    return private


def signed(private,role='user',**extra):
    return tokens.sign(dict(aud='app',role=role,exp=time.time()+300,**extra),private)


@pytest.mark.parametrize('role,expected',[('user',False),('admin',True),('manager',True),('unknown',False)])
def test_signed_live_roles(session,role,expected):
    access.set_session_token(signed(session,role))
    assert access.live_allowed() is expected
    if not expected:
        with pytest.raises(PermissionError):access.require_live()


def test_frozen_fail_closed_and_expired_tampered_tokens(session,monkeypatch):
    import sys
    monkeypatch.setattr(sys,'frozen',True,raising=False)
    assert not access.live_allowed()
    access.set_session_token(tokens.sign(dict(aud='app',role='admin',exp=time.time()-1),session))
    assert not access.live_allowed()
    token=signed(session,'user')
    access.set_session_token(token[:-8]+'tampered')
    assert not access.live_allowed()
    access.set_session_token(tokens.sign(dict(aud='admin',role='admin',exp=time.time()+30),session))
    assert not access.live_allowed()


def test_user_blocked_before_api_validation_or_network(session):
    access.set_session_token(signed(session))
    from API.runtime import build_api_trade_start
    from API.service import HeadlessEngineClient
    with pytest.raises(PermissionError):build_api_trade_start(None,None,presets_dir='unused')
    with pytest.raises(PermissionError):HeadlessEngineClient().request_orders_batch({})
    from live.account_ipc import AccountWorkerHandle
    handle=AccountWorkerHandle(account_id='test',account_name='test')
    class Queue:
        def put(self,msg):raise AssertionError('Must not queue a restricted start')
    handle.cmd_q=Queue()
    with pytest.raises(PermissionError):handle.send('start_slot')


def test_order_safety_guard_blocks_existing_engine(session):
    from live.engine import LiveTradingEngine
    engine=LiveTradingEngine.__new__(LiveTradingEngine)
    access.set_session_token(signed(session))
    assert 'backtest-only' in engine._safety_blocks_order(None)
