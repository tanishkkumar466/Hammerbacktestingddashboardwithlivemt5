import json
import pytest
pytest.importorskip('auth.server.app')
from test_auth import server, setup_admin, approved_user_client, PC1
from auth import support


def test_support_messages_replies_and_owner_isolation(server,tmp_path):
    headers=setup_admin(server)
    alice,lic,_=approved_user_client(server,tmp_path,headers,name='alice')
    bob,boblic,_=approved_user_client(server,tmp_path,headers,name='bob')
    report=support.request(alice,lic,'create',title='Missing trade',message='Gold 3m issue',diagnostics={'preset':{'pattern':'Engulfing','password':'private'}})
    tid=report['id']
    assert report['messages'][0]['diagnostics']['preset']['password']=='[redacted]'
    assert support.request(alice,lic,'list')['threads'][0]['id']==tid
    assert support.request(bob,boblic,'list')['threads']==[]
    denied=server.post(f'/api/support/{tid}/messages',json={'token':boblic.token})
    assert denied.status_code==404
    listed=server.get('/api/admin/support',headers=headers).json()['threads']
    assert listed[0]['username']=='alice'
    response=server.post(f'/api/admin/support/{tid}/reply',headers=headers,json={'message':'Please send the candle time.'})
    assert response.status_code==200
    conversation=support.request(alice,lic,str(tid)+'/messages')
    assert conversation['messages'][-1]['sender']=='support'
    assert conversation['messages'][-1]['message']=='Please send the candle time.'
    support.request(alice,lic,str(tid)+'/reply',message='2026-09-24 18:25')
    assert len(support.request(alice,lic,str(tid)+'/messages')['messages'])==3


def test_support_rejects_revoked_login_and_oversized_details(server,tmp_path):
    headers=setup_admin(server)
    client,lic,_=approved_user_client(server,tmp_path,headers)
    r=server.post('/api/support/create',json={'token':lic.token,'title':'test','message':'help','diagnostics':{'x':'a'*130000}})
    assert r.status_code==413
    assert support.request(client,lic,'list')['threads']==[]
    server.post(f'/api/admin/sessions/{lic.session_id}/revoke',headers=headers)
    r=server.post('/api/support/list',json={'token':lic.token})
    assert r.status_code==403


def test_support_manager_cannot_read_another_managers_clients(server,tmp_path):
    headers=setup_admin(server)
    c,lic,_=approved_user_client(server,tmp_path,headers,name='otherclient')
    tid=support.request(c,lic,'create',title='test',message='private')['id']
    r=server.post('/api/admin/users',headers=headers,json={'username':'manager','role':'manager'})
    password=r.json()['password']
    manager=server.post('/api/admin/login',json={'username':'manager','password':password}).json()['token']
    mh={'Authorization':'Bearer '+manager}
    assert server.get('/api/admin/support',headers=mh).json()['threads']==[]
    assert server.get(f'/api/admin/support/{tid}',headers=mh).status_code==403


def test_diagnostics_redact_secrets_and_preserve_strategy():
    result=support.diagnostics({'pattern':'Engulfing','fields':{'body':2.5,'smtp_password':'secret','broker_token':'abc'}})
    assert result['preset']['fields']['body']==2.5
    assert 'secret' not in json.dumps(result)
    assert result['preset']['fields']['broker_token']=='[redacted]'


# This fixture isolates QSettings, presets, databases and dashboard restoration.
from test_ui_ux_features import dash


def test_support_dialog_roundtrip_uses_worker_and_receives_admin_reply(dash,server,tmp_path,monkeypatch):
    import time
    from types import SimpleNamespace
    from auth.support_ui import SupportDialog
    from auth import license_config,access
    w,popups,app,d=dash
    headers=setup_admin(server)
    client,lic,_=approved_user_client(server,tmp_path,headers)
    monkeypatch.setattr(license_config,'PUBLIC_KEY_B64',server.public_key)
    monkeypatch.setattr(access,'_session_token',lic.token)
    monkeypatch.setattr(app,'_hammer_license_watch',SimpleNamespace(client=client,license=lic),raising=False)
    dialog=SupportDialog(w)
    def wait():
        app.processEvents()
        deadline=time.monotonic()+5
        while dialog.worker is not None and time.monotonic()<deadline:
            app.processEvents();time.sleep(.005)
        app.processEvents()
        assert dialog.worker is None
    wait()
    dialog.title.setText('Gold missing candle')
    dialog.message.setPlainText('Check Gold 3min at 18:25')
    dialog._send();wait()
    assert dialog.thread_id is not None
    assert dialog.message.toPlainText()==''
    assert 'Check Gold 3min' in dialog.history.toPlainText()
    tid=dialog.thread_id
    server.post(f'/api/admin/support/{tid}/reply',headers=headers,json={'message':'Received. Checking your preset.'})
    dialog.refresh();wait()
    assert 'Received. Checking your preset.' in dialog.history.toPlainText()
    ticket=server.get(f'/api/admin/support/{tid}',headers=headers).json()
    assert ticket['messages'][0]['diagnostics']['preset']['pattern']==w.pattern_combo.currentText()
    dialog.deleteLater();app.processEvents()


def test_admin_can_manage_and_delete_reports(server,tmp_path):
    headers=setup_admin(server)
    client,lic,_=approved_user_client(server,tmp_path,headers,name='managedclient')
    tid=support.request(client,lic,'create',title='Manage me',message='Investigate',diagnostics={'preset':{'pattern':'Engulfing'}})['id']
    base=f'/api/admin/support/{tid}'
    def manage(action):
        response=server.post(base+'/manage',headers=headers,json={'action':action})
        assert response.status_code==200
        return response.json()['thread']
    assert manage('done')['status']=='closed'
    assert manage('reopen')['status']=='open'
    assert manage('hide')['hidden']==1
    assert support.request(client,lic,'list')['threads'][0]['id']==tid
    assert manage('restore')['hidden']==0
    manage('done');manage('hide')
    support.request(client,lic,f'{tid}/reply',message='More information')
    thread=server.get(base,headers=headers).json()['thread']
    assert thread['hidden']==0 and thread['status']=='open'
    assert server.post(base+'/manage',headers=headers,json={'action':'invalid'}).status_code==422
    assert server.post(base+'/manage',json={'action':'hide'}).status_code==401
    assert server.delete(base).status_code==401
    assert server.delete(base,headers=headers).status_code==200
    assert server.get(base,headers=headers).status_code==404
    assert support.request(client,lic,'list')['threads']==[]
    # Foreign key cascade must also remove attachments/messages.
    db=server.app.state.store
    assert db._q('SELECT * FROM support_messages WHERE thread_id=?',(tid,))==[]
    new_id=support.request(client,lic,'create',title='New report',message='A separate problem')['id']
    assert new_id>tid  # A deleted report must never become a different conversation.


def test_manager_cannot_modify_other_users_reports(server,tmp_path):
    headers=setup_admin(server)
    client,lic,_=approved_user_client(server,tmp_path,headers,name='outsideclient')
    tid=support.request(client,lic,'create',title='Private',message='Owner only')['id']
    created=server.post('/api/admin/users',headers=headers,json={'username':'supportmanager','role':'manager'}).json()
    token=server.post('/api/admin/login',json={'username':'supportmanager','password':created['password']}).json()['token']
    mh={'Authorization':'Bearer '+token}
    for action in ('done','reopen','hide','restore'):
        assert server.post(f'/api/admin/support/{tid}/manage',headers=mh,json={'action':action}).status_code==403
    assert server.delete(f'/api/admin/support/{tid}',headers=mh).status_code==403
    assert server.get(f'/api/admin/support/{tid}',headers=headers).status_code==200


def test_support_history_keeps_original_and_latest_preset(server,tmp_path):
    headers=setup_admin(server)
    client,lic,_=approved_user_client(server,tmp_path,headers)
    tid=support.request(client,lic,'create',title='Original issue',message='Original problem',diagnostics={'preset':{'old':True}})['id']
    db=server.app.state.store
    with db._lock:
        db.db.execute("INSERT INTO support_messages(thread_id,sender,message,diagnostics,created_at) VALUES(?,?,?,?,?)",(tid,'user','Updated preset',json.dumps({'preset':{'new':True}}),'2026-12-03T00:00:00Z'))
        db.db.executemany("INSERT INTO support_messages(thread_id,sender,message,created_at) VALUES(?,?,?,?)",[(tid,'support',f'Update {i}','2026-12-03T00:00:00Z') for i in range(205)])
        db.db.commit()
    data=server.get(f'/api/admin/support/{tid}',headers=headers).json()
    assert data['messages'][0]['message']=='Original problem'
    assert any(m['diagnostics'].get('preset',{}).get('new') for m in data['messages'])
    assert data['messages'][-1]['message']=='Update 204'
    assert len(data['messages'])<=202


def test_support_admin_pagination_filters_counts_and_scope(server,tmp_path):
    headers=setup_admin(server)
    client,lic,_=approved_user_client(server,tmp_path,headers,name='pagingclient')
    tid=support.request(client,lic,'create',title='Find original',message='Report')['id']
    db=server.app.state.store
    with db._lock:
        db.db.executemany('INSERT INTO support_threads(user_id,title,status,hidden,created_at,updated_at) VALUES(?,?,?,?,?,?)',[(db.user_by_name('pagingclient')['id'],f'Report {i}','closed',1,'2026-12-03','2026-12-03') for i in range(205)])
        db.db.commit()
    data=server.get('/api/admin/support',headers=headers).json()
    assert len(data['threads'])==200 and data['total']==206
    assert data['counts']=={'open':1,'closed':0,'hidden':205}
    page=server.get('/api/admin/support?offset=200',headers=headers).json()
    assert len(page['threads'])==6
    assert {t['id'] for t in page['threads']}.isdisjoint({t['id'] for t in data['threads']})
    found=server.get('/api/admin/support?status=open&search=Find',headers=headers).json()
    assert found['total']==1 and found['threads'][0]['id']==tid
    assert server.get('/api/admin/support?offset=-1',headers=headers).status_code==422


def test_redaction_handles_quoted_secrets_and_connection_urls():
    clean=support.sanitize({'smtp_pass':'hidden','note':'password="a secret with spaces" https://alice:private@example.com'})
    assert clean['smtp_pass']=='[redacted]'
    assert 'secret with spaces' not in clean['note'] and 'private' not in clean['note']


def test_support_ui_preserves_drafts_and_rejects_changed_session(dash,monkeypatch):
    from types import SimpleNamespace
    from auth.support_ui import SupportDialog
    w,_,app,_=dash
    watch=SimpleNamespace(client=object(),license=SimpleNamespace(username='alice',session_id='one'))
    monkeypatch.setattr(app,'_hammer_license_watch',watch,raising=False)
    dialog=SupportDialog(w);dialog.timer.stop()
    monkeypatch.setattr(dialog,'_request',lambda *a,**k:None)
    dialog.title.setText('New problem');dialog.message.setPlainText('Draft A')
    dialog.conversations.addItem('#42 Existing',42);dialog.conversations.setCurrentIndex(1)
    dialog.message.setPlainText('Draft B');dialog.conversations.setCurrentIndex(0)
    assert dialog.title.text()=='New problem' and dialog.message.toPlainText()=='Draft A'
    dialog.conversations.setCurrentIndex(1)
    assert dialog.message.toPlainText()=='Draft B'
    dialog._submitted={'message':'Sent message'}
    dialog._done('42/reply',{'messages':[]})
    assert dialog.message.toPlainText()=='Draft B'
    watch.license.session_id='two'
    with pytest.raises(ValueError):dialog._watch()
    dialog.deleteLater();app.processEvents()
