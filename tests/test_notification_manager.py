"""Tests for multi-bot NotificationManager routing."""

from datetime import datetime

from notification.manager import (
    MODE_DRY_RUN,
    MODE_LIVE,
    NotificationBot,
    NotificationManager,
    in_notify_hours,
)


def _bot(**kwargs) -> NotificationBot:
    defaults = dict(
        id="b1",
        name="Bot",
        bot_token="token",
        chat_id="111",
        enabled=True,
        mode=MODE_LIVE,
    )
    defaults.update(kwargs)
    return NotificationBot(**defaults)


def test_matching_live_vs_dry():
    live_bot = _bot(id="live", name="Live", mode=MODE_LIVE, chat_id="1")
    dry_bot = _bot(id="dry", name="Dry", mode=MODE_DRY_RUN, chat_id="2")
    mgr = NotificationManager([live_bot, dry_bot])
    assert [b.id for b in mgr.matching_bots(dry_run=False)] == ["live"]
    assert [b.id for b in mgr.matching_bots(dry_run=True)] == ["dry"]


def test_matching_account_and_timeframe_filters():
    bot = _bot(
        mode="both",
        account_ids=["acc-a"],
        timeframes=["1h", "15m"],
    )
    mgr = NotificationManager([bot])
    assert mgr.matching_bots(dry_run=False, account_id="acc-a", timeframe="1h")
    assert not mgr.matching_bots(dry_run=False, account_id="acc-b", timeframe="1h")
    assert not mgr.matching_bots(dry_run=False, account_id="acc-a", timeframe="5m")


def test_in_notify_hours_empty_means_always():
    assert in_notify_hours("", "", now=datetime(2026, 1, 1, 3, 0))
    assert in_notify_hours("", "", now=datetime(2026, 1, 1, 15, 0))


def test_in_notify_hours_same_day_and_overnight():
    assert in_notify_hours("09:00", "22:00", now=datetime(2026, 1, 1, 12, 0))
    assert not in_notify_hours("09:00", "22:00", now=datetime(2026, 1, 1, 23, 0))
    assert in_notify_hours("22:00", "07:00", now=datetime(2026, 1, 1, 23, 30))
    assert in_notify_hours("22:00", "07:00", now=datetime(2026, 1, 1, 6, 0))
    assert not in_notify_hours("22:00", "07:00", now=datetime(2026, 1, 1, 12, 0))


def test_matching_respects_notify_hours():
    bot = _bot(
        mode=MODE_LIVE,
        notify_start_hhmm="09:00",
        notify_end_hhmm="17:00",
    )
    mgr = NotificationManager([bot])
    noon = datetime(2026, 6, 1, 12, 0)
    night = datetime(2026, 6, 1, 23, 0)
    assert mgr.matching_bots(dry_run=False, now=noon)
    assert not mgr.matching_bots(dry_run=False, now=night)


def test_dispatch_skips_outside_notify_hours(monkeypatch):
    sent = []
    logs = []

    def fake_notify(self, event, **kwargs):
        sent.append(event)

    monkeypatch.setattr(
        "notification.telegram.TelegramNotifier.notify_order_event",
        fake_notify,
    )
    bot = _bot(
        id="live",
        name="LiveChan",
        mode=MODE_LIVE,
        chat_id="1",
        notify_start_hhmm="09:00",
        notify_end_hhmm="17:00",
    )
    mgr = NotificationManager([bot], log=logs.append)

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 6, 1, 23, 15)

    monkeypatch.setattr("notification.manager.datetime", _FixedDateTime)
    mgr.notify_order_event(
        "ORDER",
        symbol="XAUUSD",
        timeframe="1h",
        pattern="Hammer",
        direction="BUY",
        volume=0.01,
        entry_price=1.0,
        stop_loss=0.9,
        target=1.2,
        dry_run=False,
        account_id="a1",
        account_name="Demo",
    )
    assert sent == []
    assert any("outside notify hours" in m for m in logs)
    assert mgr.list_events(mode=MODE_LIVE) == []


def test_dispatch_records_events(monkeypatch):
    sent = []

    def fake_notify(self, event, **kwargs):
        sent.append((self._bot_name, event, kwargs.get("dry_run"), kwargs.get("account_name")))

    monkeypatch.setattr(
        "notification.telegram.TelegramNotifier.notify_order_event",
        fake_notify,
    )
    live_bot = _bot(id="live", name="LiveChan", mode=MODE_LIVE, chat_id="1")
    dry_bot = _bot(id="dry", name="DryChan", mode=MODE_DRY_RUN, chat_id="2")
    mgr = NotificationManager([live_bot, dry_bot])
    mgr.notify_order_event(
        "ORDER",
        symbol="XAUUSD",
        timeframe="1h",
        pattern="Hammer",
        direction="BUY",
        volume=0.01,
        entry_price=1.0,
        stop_loss=0.9,
        target=1.2,
        dry_run=False,
        account_id="a1",
        account_name="Demo",
    )
    mgr.notify_order_event(
        "DRY_RUN",
        symbol="XAUUSD",
        timeframe="15m",
        pattern="Hammer",
        direction="SELL",
        volume=0.02,
        entry_price=1.0,
        stop_loss=1.1,
        target=0.8,
        dry_run=True,
        account_id="a1",
        account_name="Demo",
    )
    assert len(sent) == 2
    assert sent[0][0] == "LiveChan" and sent[0][2] is False
    assert sent[1][0] == "DryChan" and sent[1][2] is True
    live_events = mgr.list_events(mode=MODE_LIVE)
    dry_events = mgr.list_events(mode=MODE_DRY_RUN)
    assert len(live_events) == 1 and live_events[0].bot_name == "LiveChan"
    assert len(dry_events) == 1 and dry_events[0].bot_name == "DryChan"


# SMTP trade reports use mocked connections: these tests never send real email.
import pytest


@pytest.mark.parametrize('security,port',[('STARTTLS',587),('SSL/TLS',465)])
def test_trade_email_uses_tls_and_contains_exact_report(monkeypatch,security,port):
    from unittest.mock import MagicMock
    from notification import email as mail
    server=MagicMock();server.__enter__.return_value=server;server.send_message.return_value={}
    factory=MagicMock(return_value=server)
    monkeypatch.setattr(mail.smtplib,'SMTP_SSL' if security=='SSL/TLS' else 'SMTP',factory)
    cfg=mail.SMTPSettings(host='smtp.example.com',port=port,security=security,
                          username='sender@example.com',password='test-app-password',sender='sender@example.com')
    details='WHY THIS RESULT\nBreak-even SL\nP&L: $0.00\nC1 / C2: 2 / 2.6\nCANDLE BY CANDLE\nexact values'
    ok,message=mail.send_trade_report(cfg,details,note='Please check this trade',summary='Engulfing BUY XAUUSD\n15min',app_version='1.0.53')
    assert ok and 'accepted' in message
    factory.assert_called_once()
    assert factory.call_args.kwargs['timeout']==15
    if security=='STARTTLS':
        assert server.starttls.call_count==1
        methods=[c[0] for c in server.method_calls]
        assert methods.index('starttls') < methods.index('login') < methods.index('send_message')
    else:
        server.starttls.assert_not_called()
        assert 'context' in factory.call_args.kwargs
    server.login.assert_called_once_with('sender@example.com','test-app-password')
    sent=server.send_message.call_args.args[0]
    assert str(sent['To'])=='tanishkkumar466@gmail.com'
    assert str(sent['From'])=='sender@example.com'
    body=sent.get_content()
    assert details in body and 'Please check this trade' in body and '1.0.53' in body
    assert 'test-app-password' not in sent.as_string()
    assert 'test-app-password' not in repr(cfg)


@pytest.mark.parametrize('changes',[
    {'recipient':'bad-address'},{'recipient':'a@example.com\r\nBcc: victim@example.com'},
    {'sender':'two@example.com,other@example.com'},{'port':0},{'port':65536},
    {'security':'NONE'},{'host':'bad\nhost'},{'username':'sender','password':''},
])
def test_trade_email_rejects_invalid_settings_before_network(monkeypatch,changes):
    from unittest.mock import Mock
    from dataclasses import replace
    from notification import email as mail
    connect=Mock();monkeypatch.setattr(mail.smtplib,'SMTP',connect)
    cfg=replace(mail.SMTPSettings(host='smtp.example.com',sender='sender@example.com'),**changes)
    ok,_=mail.send_trade_report(cfg,'Trade details')
    assert not ok
    connect.assert_not_called()


def test_trade_email_tls_failure_never_sends_credentials_or_retries(monkeypatch):
    from unittest.mock import MagicMock
    from notification import email as mail
    server=MagicMock();server.__enter__.return_value=server
    server.starttls.side_effect=mail.ssl.SSLError('certificate failed')
    connect=MagicMock(return_value=server);monkeypatch.setattr(mail.smtplib,'SMTP',connect)
    cfg=mail.SMTPSettings(host='smtp.example.com',sender='sender@example.com',username='sender',password='secret')
    ok,message=mail.send_trade_report(cfg,'Details')
    assert not ok and 'TLS' in message
    assert connect.call_count==1
    server.login.assert_not_called();server.send_message.assert_not_called()


def test_trade_email_password_storage_uses_encrypted_value_only(monkeypatch,tmp_path):
    from PySide6.QtCore import QSettings
    from API import secret_store
    from notification import email as mail
    settings=QSettings(str(tmp_path/'email.ini'),QSettings.IniFormat)
    monkeypatch.setattr(secret_store,'protect',lambda secret:'dpapi:encrypted-test')
    monkeypatch.setattr(secret_store,'unprotect',lambda stored:'secret-test' if stored=='dpapi:encrypted-test' else '')
    cfg=mail.SMTPSettings(host='smtp.example.com',sender='sender@example.com',username='sender',password='secret-test')
    mail.save_settings(settings,cfg)
    assert 'secret-test' not in (tmp_path/'email.ini').read_text()
    assert mail.load_settings(settings).password=='secret-test'
    monkeypatch.setattr(secret_store,'protect',lambda secret:'')
    mail.save_settings(settings,cfg)
    assert not settings.contains('trade_report_email/password_encrypted')
    assert mail.load_settings(settings,cached_password='session-secret').password=='session-secret'


def test_gmail_report_defaults_use_owner_as_sender_and_recipient(monkeypatch,tmp_path):
    from notification import email as mail
    from PySide6.QtCore import QSettings
    for name in ('HOST','PORT','SECURITY','USERNAME','PASSWORD','SENDER','RECIPIENT'):
        monkeypatch.delenv('HAMMER_SMTP_'+name,raising=False)
    settings=QSettings(str(tmp_path/'gmail.ini'),QSettings.IniFormat)
    cfg=mail.load_settings(settings)
    assert cfg.host=='smtp.gmail.com' and cfg.port==587 and cfg.security=='STARTTLS'
    assert cfg.sender==cfg.username==cfg.recipient=='tanishkkumar466@gmail.com'
    assert not cfg.password
    with pytest.raises(ValueError,match='Google App Password'): cfg.validate()
    cfg=mail.load_settings(settings,cached_password='abcd efgh ijkl mnop')
    assert cfg.password=='abcdefghijklmnop'
    cfg.validate()
    message=mail.build_trade_report(cfg,'Full trade details')
    assert str(message['From'])==str(message['To'])=='tanishkkumar466@gmail.com'
    assert 'abcdefghijklmnop' not in message.as_string()
