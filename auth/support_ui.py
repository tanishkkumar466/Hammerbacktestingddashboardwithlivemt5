"""Help → Support: authenticated conversations with explicit diagnostic sharing."""
import copy
import json
from PySide6.QtCore import QThread, Signal, QTimer, Qt
from PySide6.QtWidgets import (QApplication, QDialog, QVBoxLayout, QHBoxLayout, QLabel, QComboBox,
    QLineEdit, QPlainTextEdit, QCheckBox, QPushButton, QMessageBox, QFileDialog)
from auth import support, license_config


class SupportWorker(QThread):
    result = Signal(str, object)
    failed = Signal(object)

    def __init__(self, client, license, action, payload, parent=None):
        super().__init__(parent)
        self.client,self.license,self.action,self.payload=client,copy.copy(license),action,payload

    def run(self):
        try:
            self.result.emit(self.action,support.request(self.client,self.license,self.action,**self.payload))
        except Exception as exc:
            self.failed.emit(exc)


class SupportDialog(QDialog):
    def __init__(self, dashboard):
        super().__init__(dashboard)
        self.dashboard=dashboard
        self.worker=None
        self.thread_id=None
        self._drafts={}
        self._submitted=None
        self._reload_list=False
        watch=getattr(QApplication.instance(),'_hammer_license_watch',None)
        self.username=getattr(getattr(watch,'license',None),'username',None)
        self.session_id=getattr(getattr(watch,'license',None),'session_id',None)
        self.setWindowTitle('Support / report a problem')
        self.resize(780,650)
        root=QVBoxLayout(self)
        hint=QLabel('Send a problem, ask a question, or share your current strategy preset. '
                    'Replies appear here. Online monitoring shows the computer, app version and last check-in in the admin panel. '
                    'This does not share your screen or upload broker credentials.')
        hint.setWordWrap(True);root.addWidget(hint)
        self.connection=QLabel('Support server: '+license_config.SERVER_URL)
        self.connection.setWordWrap(True);self.connection.setTextFormat(Qt.PlainText);root.addWidget(self.connection)
        row=QHBoxLayout();self.conversations=QComboBox();self.conversations.addItem('New support request',None)
        self.conversations.currentIndexChanged.connect(self._select)
        row.addWidget(self.conversations,1)
        refresh=QPushButton('Refresh / check replies');refresh.clicked.connect(self.refresh);row.addWidget(refresh)
        root.addLayout(row)
        self.title=QLineEdit();self.title.setMaxLength(160);self.title.setPlaceholderText('Subject: what went wrong?');root.addWidget(self.title)
        self.history=QPlainTextEdit();self.history.setReadOnly(True);self.history.setPlaceholderText('Your conversation with support appears here.');root.addWidget(self.history,2)
        self.message=QPlainTextEdit();self.message.setPlaceholderText('Describe the problem. For a missing trade, include symbol, timeframe and candle time. Do not paste passwords or tokens.')
        self.message.setMaximumHeight(110);root.addWidget(self.message)
        options=QHBoxLayout();self.include=QCheckBox('Attach current strategy preset and diagnostics');self.include.setChecked(True)
        options.addWidget(self.include,1)
        preview=QPushButton('Preview details');preview.clicked.connect(self._preview);options.addWidget(preview)
        root.addLayout(options)
        self.status=QLabel('');self.status.setWordWrap(True);self.status.setTextFormat(Qt.PlainText);root.addWidget(self.status)
        buttons=QHBoxLayout()
        export=QPushButton('Export preset to share…');export.clicked.connect(dashboard._export_share_preset);buttons.addWidget(export)
        self.send=QPushButton('Send to support');self.send.setObjectName('primaryButton');self.send.clicked.connect(self._send);buttons.addWidget(self.send)
        close=QPushButton('Close');close.clicked.connect(self.reject);buttons.addWidget(close);root.addLayout(buttons)
        self.timer=QTimer(self);self.timer.setInterval(10000);self.timer.timeout.connect(self._poll);self.timer.start()
        QTimer.singleShot(0,self.refresh)

    def _details(self):
        if not self.include.isChecked():
            return {}
        preset=self.dashboard._collect_preset_snapshot()
        status = dict(pattern=self.dashboard.pattern_combo.currentText())
        for key in ('symbol','start_date','end_date'):
            field=self.dashboard.field_widgets.get(key)
            if field is not None and hasattr(field,'text'):status[key]=field.text()
        config=getattr(self.dashboard,'last_backtest_config',None)
        if config is not None:status['tested_timeframes']=config.timeframes_to_test
        tables=getattr(self.dashboard,'last_tables',None) or {}
        overall=tables.get('overall')
        if overall is not None:status['last_results']=overall.to_dicts()
        return support.diagnostics(preset=preset,status=status)

    def _preview(self):
        try:data=self._details()
        except Exception as exc:
            QMessageBox.warning(self,'Diagnostics',str(exc));return
        dialog=QDialog(self);dialog.setWindowTitle('Details shared with support');dialog.resize(650,500)
        layout=QVBoxLayout(dialog);text=QPlainTextEdit();text.setReadOnly(True)
        text.setPlainText(json.dumps(data,indent=2,ensure_ascii=False));layout.addWidget(text)
        close=QPushButton('Close');close.clicked.connect(dialog.accept);layout.addWidget(close);dialog.exec()

    def _watch(self):
        watch=getattr(QApplication.instance(),'_hammer_license_watch',None)
        lic=getattr(watch,'license',None)
        if (not lic or not self.username or lic.username!=self.username
                or lic.session_id!=self.session_id or getattr(watch,'lock_window',None) is not None):
            raise ValueError('Log in to your Hammer account to contact support.')
        return watch

    def _request(self,action,**payload):
        if self.worker is not None:return
        try:watch=self._watch()
        except ValueError as exc:self.status.setText(str(exc));return
        worker=SupportWorker(watch.client,watch.license,action,payload,QApplication.instance())
        self.worker=worker
        self._submitted=dict(payload) if action=='create' or action.endswith('/reply') else None
        self.title.setReadOnly(self._submitted is not None)
        self.send.setEnabled(False);self.conversations.setEnabled(False)
        worker.result.connect(self._done);worker.failed.connect(self._error)
        worker.finished.connect(self._finished)
        worker.finished.connect(worker.deleteLater)
        QApplication.instance().aboutToQuit.connect(worker.wait)
        self.status.setText('Connecting to support… Keep Tailscale connected for this private server.')
        worker.start()

    def _finished(self):
        self.worker=None;self.send.setEnabled(True);self.conversations.setEnabled(True)
        self.title.setReadOnly(False)
        self._submitted=None
        if self._reload_list:
            self._reload_list=False
            QTimer.singleShot(0,self.refresh)

    def _error(self,message):
        if getattr(message,'code',None)=='support_not_found':
            # Admin deleted this report; preserve its draft but return to new request.
            self.conversations.setCurrentIndex(0)
            self._reload_list=True
        self.status.setText('Support unavailable: '+str(message)+' Check Tailscale and that the updated license/support server is running. Your unsent text stays here.')

    def refresh(self):
        if self.thread_id is not None:self._request(str(self.thread_id)+'/messages')
        else:self._request('list')

    def _poll(self):
        if self.isVisible():self.refresh()

    def _select(self):
        self._drafts[self.thread_id]=(self.title.text(),self.message.toPlainText(),self.include.isChecked())
        self.thread_id=self.conversations.currentData()
        title,message,include=self._drafts.get(self.thread_id,('', '', self.thread_id is None))
        if self.thread_id is not None and not title:
            title=self.conversations.currentText()
        self.title.setText(title);self.message.setPlainText(message)
        self.history.clear();self.title.setEnabled(self.thread_id is None)
        self.include.setChecked(include)
        if self.thread_id is not None:self.refresh()

    def _send(self):
        message=self.message.toPlainText().strip()
        if not message or len(message)>5000:
            self.status.setText('Enter a message of up to 5,000 characters.');return
        if self.thread_id is None and not self.title.text().strip():
            self.status.setText('Enter a subject for your new support request.');return
        try:details=self._details()
        except Exception as exc:self.status.setText(str(exc));return
        action='create' if self.thread_id is None else str(self.thread_id)+'/reply'
        self._request(action,title=self.title.text().strip(),message=message,diagnostics=details)

    def _done(self,action,data):
        try:self._watch()
        except ValueError:return  # Never display one user's responses after an account switch.
        if action=='list':
            self.conversations.blockSignals(True);self.conversations.clear();self.conversations.addItem('New support request',None)
            for t in data.get('threads',[]):self.conversations.addItem('#'+str(t['id'])+' · '+t['title']+' · '+t['status'],t['id'])
            self.conversations.blockSignals(False)
        if action=='create':
            self.thread_id=data['id'];self.title.setEnabled(False)
            self.include.setChecked(False)
            self.conversations.blockSignals(True)
            self.conversations.addItem('#'+str(self.thread_id)+' · '+self.title.text(),self.thread_id)
            self.conversations.setCurrentIndex(self.conversations.count()-1);self.conversations.blockSignals(False)
        if 'messages' in data:
            self.history.setPlainText('\n\n'.join(m['created_at']+' · '+('Support' if m['sender']=='support' else 'You')+'\n'+m['message'] for m in data['messages']))
        if action=='create' or action.endswith('/reply'):
            # Do not erase a new draft typed while the network request was pending.
            if self._submitted and self.message.toPlainText().strip()==self._submitted.get('message'):
                self.message.clear()
        self.status.setText('Connected. Replies refresh every 10 seconds while this window is open.')
