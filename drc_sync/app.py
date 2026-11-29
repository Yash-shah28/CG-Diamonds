"""Qt desktop, tray lifecycle, and single serialized background sync worker."""
import json
import os
import sys
import time
from html import escape
from queue import SimpleQueue, Empty
from pathlib import Path
from threading import Thread
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer
from PySide6.QtCore import QLockFile, QThread, Signal, QTimer, Qt
from PySide6.QtGui import QAction, QIcon, QColor
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QPlainTextEdit, QLabel, QTabWidget, QLineEdit, QComboBox, QMessageBox,
    QFileDialog, QInputDialog, QSystemTrayIcon, QMenu, QStyle, QDialog,
    QFormLayout, QTableWidget, QTableWidgetItem, QDialogButtonBox, QDoubleSpinBox, QFrame)
from .core import Store, deliver, save_attempt, attempt_snapshot, ENDPOINT, SERVICE, FormulaResultError
from .brand import STYLE, app_icon, brand_pixmap
from .rates import apply_website_rate, rate_config, RateConfigError
from .ui import build_ui, nav_icon, configure_table, status_badge
from .dialogs import dialog_layout, dialog_buttons, choose_item, MappingField, ColumnLabelDelegate
from .monitor import Stability
from .instance import Instance
from .contract import (
    INVENTORY_MAPPING_FIELDS, has_duplicate_mapping_fields, inventory_mapping_field,
    new_profile, suggested_field,
)
from .responses import response_description, redact_text
from .diagnostics import failure_detail, run_preflight
from .workbook_errors import workbook_error
from . import portal_secrets
from .sign_in import OwnerSignIn
from .backup_worker import BackupWorker
from .workspace import WorkspaceClient, cloud_workspace, configuration, connection_for, feature_enabled, token_slot

SIGN_IN_AGAIN = 70


def display_timestamp(timestamp):
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(timestamp)) if timestamp is not None else 'None'


class Events(FileSystemEventHandler):
    def __init__(self, wake):
        self.wake = wake
    def on_any_event(self, event):
        if event.event_type in ('modified', 'created', 'moved', 'deleted'):
            for path in (event.src_path, getattr(event, 'dest_path', '')):
                if path and not Path(path).name.startswith('~$'):
                    self.wake(str(Path(path).resolve()))

from .pull_worker import PullWorker as Worker
from .portal_store import PortalStore as Store

EXAMPLE = new_profile()

class Window(QMainWindow):
    def __init__(self, dbpath):
        super().__init__()
        self.setWindowTitle('Chintamani Gems')
        self.setWindowIcon(app_icon())
        self.setMinimumSize(980, 680)
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen else None
        self.resize(min(1240, max(980, available.width() - 48)) if available else 1240, min(890, max(680, available.height() - 64)) if available else 890)
        self.setStyleSheet(STYLE)
        self.store = Store(dbpath, recover=True)
        self.worker = Worker(dbpath)
        self.worker.changed.connect(self.update_status)
        self.worker.problem.connect(self.notify_problem)
        self.worker.task_done.connect(self.task_finished)
        self.worker.published.connect(self.notify_published)
        self.worker.prepared.connect(self.confirm_inspection)
        self.worker.inspect_failed.connect(self.inspection_failed)
        self.worker.response_ready.connect(self.inspection_finished)
        self.worker.inspection_problem.connect(self.inspection_problem)
        self.worker.diagnostics_ready.connect(self.show_diagnostics)
        build_ui(self)
        self.apply_workspace_features()
        self.worker.natural_validated.connect(self.rapaport_page.queue_auto_upload)
        self.tray = QSystemTrayIcon(app_icon(), self)
        self.tray.setToolTip('Chintamani Gems - Inventory Studio')
        menu = QMenu()
        for name, fn in [('Open', self.open_window),('Pause / Resume',self.pause),('Exit',self.exit)]:
            action = menu.addAction(name); action.triggered.connect(fn)
        self.tray.setContextMenu(menu); self.tray.activated.connect(lambda reason: self.open_window() if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick) else None)
        self.tray.show()
        self.tray.messageClicked.connect(lambda:self.show_latest_issue())
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_visible_page)
        self.timer.start(3000)
        self._rates_need_refresh = True
        self.navigate(0)
        self.worker.start()
        self.backup_worker = BackupWorker(dbpath, self)
        self._changing_password = False
        self._session_ending = False
        self.sign_in_message = ''
        self.backup_worker.restored.connect(self.reload_workspace_backup)
        self.backup_worker.session_expired.connect(self.require_owner_sign_in)
        self.backup_worker.finished.connect(self.rapaport_page.refresh_source)
        self.backup_timer = QTimer(self)
        self.backup_timer.timeout.connect(self.start_workspace_backup)
        self.backup_timer.start(5 * 60 * 1000)
        QTimer.singleShot(0, self, self.start_workspace_backup)

    def start_workspace_backup(self):
        if (self.backup_timer.isActive() and configuration(self.store).get('id')
                and not self.backup_worker.isRunning()):
            self.backup_worker.start()

    def reload_workspace_backup(self):
        self.reload_profiles()
        self.refresh()
        self.rebuild_rates()
        self.rapaport_page.refresh_source()
    def apply_workspace_features(self):
        for index in (2, 3):
            self.nav_buttons[index].setVisible(feature_enabled(self.store, 'buyer_feeds'))
        self.nav_buttons[5].setVisible(feature_enabled(self.store, 'rapaport'))
        for kind, feature in (('Natural', 'natural'), ('Lab Grown', 'lab_grown')):
            enabled = feature_enabled(self.store, feature)
            self.inventory_cards[kind].setVisible(enabled)
            self.connection_cards[kind].setVisible(enabled)
        if self.pages.currentIndex() in (2, 3, 5) and self.nav_buttons[self.pages.currentIndex()].isHidden():
            self.navigate(0)

    def save_workspace_profiles(self, profiles):
        info = cloud_workspace(self.store)
        if info:
            with connection_for(info) as client:
                client.call('PUT', '/owner/settings', {'profiles': profiles})

    def navigate(self, index):
        self.pages.setCurrentIndex(index); self.page_title.setText(self.page_names[index])
        for number, button in enumerate(self.nav_buttons):
            button.setChecked(number == index); button.setIcon(nav_icon([0,1,6,2,3,7][number], '#1684e8' if number == index else '#334155'))
        if self.pages.currentWidget() is self.rapaport_page:
            self.rapaport_page.refresh_source()
        self.refresh()

    def set_sidebar_collapsed(self, collapsed, persist=True):
        self.update_button.setToolButtonStyle(Qt.ToolButtonIconOnly if collapsed else Qt.ToolButtonTextBesideIcon)
        self.sidebar_collapsed = bool(collapsed); self.sidebar.setFixedWidth(64 if collapsed else 224); self.sidebar_brand.setVisible(not collapsed)
        self.sidebar.layout().setContentsMargins(8 if collapsed else 12,20,8 if collapsed else 12,14)
        for button in self.nav_buttons:
            button.setToolButtonStyle(Qt.ToolButtonIconOnly if collapsed else Qt.ToolButtonTextBesideIcon)
            button.setStyleSheet('border-radius:22px;' if collapsed else 'border-radius:6px;')
        self.collapse_button.setIcon(nav_icon(5 if collapsed else 4)); self.collapse_button.setText('' if collapsed else 'Collapse sidebar'); self.collapse_button.setToolTip('Expand sidebar' if collapsed else 'Collapse sidebar'); self.collapse_button.setAccessibleName(self.collapse_button.toolTip())
        if persist: self.store.set('ui.sidebar_collapsed', self.sidebar_collapsed)

    def update_rate_draft(self, website='drc', initial=False):
        row = self.rate_rows[website]; mode = row['mode']; percent = row['percent']
        percent.blockSignals(True); percent.setMaximum(100 if mode.currentIndex() else 99.99); percent.blockSignals(False)
        if not initial:
            row['dirty'] = True; row['save'].setEnabled(True); row['status'].setText('Not saved'); row['status'].setObjectName('muted')

    def rebuild_rates(self):
        self._rates_need_refresh = True
        if self.pages.currentIndex() == 3:
            self.refresh()
    def save_rate(self, website):
        row=self.rate_rows[website]
        try:
            row['percent'].interpretText()
            self.store.set_rate(website,'increase' if row['mode'].currentIndex() else 'discount',str(row['percent'].value()))
            row['status'].setText('Saved');row['save'].setEnabled(False)
            self.update_status('Company rate saved')
        except ValueError as exc:QMessageBox.warning(self,'Rate needs attention',redact_text(str(exc)))
        except Exception:QMessageBox.warning(self,'Rate could not be saved','Check local storage and enter a valid percentage.')
        self.refresh()
    def notify_problem(self, identity, detail):
        detail=redact_text(detail);self.latest_issue=detail
        self.update_status(detail)
        notices=getattr(self,'_issue_notices',{});fingerprint=(identity,detail);now=time.monotonic()
        if now-notices.get(fingerprint,-1000)>=60:
            self.tray.showMessage('Chintamani Gems - issue',detail,QSystemTrayIcon.Warning,10000)
            notices[fingerprint]=now
        self._issue_notices=notices
    def show_latest_issue(self):
        self.open_window();self.navigate(4)
        if getattr(self,'latest_issue',None):self.show_detail('Issue details',self.latest_issue)
    def show_detail(self,title,detail):
        dialog=QDialog(self);dialog.setWindowTitle(title);dialog.resize(760,460);layout=dialog_layout(dialog)
        editor=QPlainTextEdit(redact_text(detail));editor.setReadOnly(True);layout.addWidget(editor)
        buttons=QDialogButtonBox(QDialogButtonBox.Close);buttons.rejected.connect(dialog.reject);layout.addWidget(buttons);dialog.exec()
    def task_finished(self, action, message):
        if action == 'delete':
            self.rebuild_rates()
        if action=='error':self.notify_problem('operation',message)
        else:
            self.api_setup_status.setText(message);self.api_setup_status.show();self.update_status(message)
        self.refresh()
    def notify_published(self, company):
        self.update_status(company+' inventory published to API. Website import is not confirmed.')
    def open_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.refresh()
    def notify_sent(self, inventory_kind):
        message = inventory_kind + ' inventory successfully sent to DRC. Push queued successfully.'
        self.update_status(message)
        self.tray.showMessage('Inventory sent to DRC', message, QSystemTrayIcon.Information, 10000)
        self.refresh()
    def update_status(self, message):
        self.monitor_badge.setText('Paused' if self.worker.paused else 'Monitoring')
        self.pause_button.setText('Resume monitoring' if self.worker.paused else 'Pause monitoring')
        self.status.setText(('Paused • ' if self.worker.paused else 'Active • ') + message)
    def sync(self):
        self.worker.manual = True
        self.update_status('Validating and publishing connected inventory; no direct DRC request will be made')
    def begin_inspection(self):
        self.sync()
    def confirm_inspection(self,profile,payload):
        self.show_detail('Validated inventory preview',json.dumps({'diamonds':payload['diamonds'][:10]},indent=2,ensure_ascii=False)+'\n\nRead-only preview. Direct DRC sending is disabled.')
    def inspection_failed(self, message):
        self.inspect_button.setEnabled(True)
        QMessageBox.warning(self, 'Could not prepare inventory', message)
    def inspection_finished(self, job_id):
        self.inspect_button.setEnabled(True)
        self.refresh()
        self.show_response(job_id)
    def inspection_problem(self, result):
        self.inspect_button.setEnabled(True)
        self.show_response(result['job']['id'], snapshot=result)
    def show_diagnostics(self, report):
        text = '\n\n'.join(f"{c['stage']}: {'Ready' if c['ok'] else 'Failed'}\n{c['detail']}" for c in report['checks'])
        QMessageBox.information(self, 'Local setup check — no inventory sent', text)
    def view_response(self):
        job_id, ok = QInputDialog.getInt(self, 'View response', 'Sync history job ID', 1, 1)
        if ok: self.show_response(job_id)
    def show_response(self, job_id, snapshot=None):
        job = snapshot['job'] if snapshot else self.store.db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        if job is None:
            QMessageBox.information(self, 'Job not found', 'Choose an existing sync history job ID.'); return
        responses = [snapshot['response']] if snapshot else self.store.db.execute('SELECT * FROM responses WHERE job_id=? ORDER BY id DESC', (job_id,)).fetchall()
        dialog = QDialog(self); dialog.setWindowTitle(f'DRC response — job #{job_id}' if job_id else 'DRC response — unsaved manual request'); dialog.resize(820, 640)
        layout = dialog_layout(dialog)
        if snapshot:
            layout.addWidget(QLabel('History could not be saved completely. This response is available in this window only.'))
        picker = QComboBox()
        for response in responses:
            picker.addItem(f"Request attempt {response['attempt']} • {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(response['created']))}")
        picker.setVisible(bool(responses)); layout.addWidget(picker)
        text = QPlainTextEdit(); text.setReadOnly(True); layout.addWidget(text)
        def update(index=0):
            text.setPlainText(response_description(job, responses[index] if responses else None))
        picker.currentIndexChanged.connect(update); update()
        buttons = QDialogButtonBox(QDialogButtonBox.Close); buttons.rejected.connect(dialog.reject); layout.addWidget(buttons)
        dialog.exec()
    def pause(self):
        self.worker.paused = not self.worker.paused
        self.update_status('Monitoring paused' if self.worker.paused else 'Monitoring resumed')
    def open_history_response(self,row):
        if not 0<=row<len(self.history_ids):return
        job_id=self.history_ids[row]
        if job_id and job_id>0:self.show_response(job_id)
        else:self.show_detail('History details',self.history_details[row])
    def refresh_visible_page(self):
        if self.isVisible() and not self.isMinimized():
            self.refresh()

    def refresh(self):
        from .portal_ui import refresh_companies, start_activity_refresh
        from .ui import rebuild_rate_rows

        index = self.pages.currentIndex()
        if index == 0:
            self.refresh_dashboard()
        elif index == 1:
            self.refresh_connections()
        elif index == 2:
            refresh_companies(self)
        elif index == 3 and self._rates_need_refresh:
            rebuild_rate_rows(self)
            self._rates_need_refresh = False
        elif index == 4:
            self.refresh_history()

        if index in (0, 2, 4):
            start_activity_refresh(self)

    def refresh_dashboard(self):
        counts = self.store.inventory_counts()
        for kind in self.inventory_cards:
            self.metric_values[kind + ' diamonds'].setText(f"{counts.get(kind, 0):,}")
        stats = self.store.db.execute("""
            SELECT COUNT(CASE WHEN state='Published to API' THEN 1 END) AS publications,
                   COUNT(CASE WHEN state='Needs review' THEN 1 END) +
                       (SELECT COUNT(*) FROM jobs WHERE state='review') AS review,
                   MAX(CASE WHEN state='Published to API' THEN created END) AS last_publication,
                   MAX(CASE WHEN state='Failure' THEN created END) AS last_failure
            FROM (SELECT state,created FROM portal_history ORDER BY id DESC LIMIT 300)
        """).fetchone()
        self.metric_values['Sent to DRC'].setText(str(stats['publications']))
        self.metric_values['Needs review'].setText(str(stats['review']))
        latest_validation = self.store.db.execute('SELECT MAX(created) FROM errors').fetchone()[0]
        latest_legacy_failure = self.store.db.execute(
            "SELECT MAX(created) FROM jobs WHERE state IN ('failed','retry')").fetchone()[0]
        last_failure = max((date for date in (stats['last_failure'], latest_validation, latest_legacy_failure)
                            if date is not None), default=None)
        self.summary.setText('Last publication: '+display_timestamp(stats['last_publication'])+
                             '\nLast failure: '+display_timestamp(last_failure)+
                             '\nWebsite imports are not confirmed by publication. Legacy DRC requests remain read-only.')
        pending = self.store.db.execute("SELECT COUNT(*) FROM portal_jobs WHERE state IN ('pending','publishing')").fetchone()[0]
        self.rate_warning.setText(f'{pending} publishing/access operation(s) pending.')
        self.rate_warning.setVisible(bool(pending))
        self.refresh_dashboard_fetch()

    def refresh_dashboard_fetch(self):
        from .portal_ui import format_access_summary

        latest = max((access for access in getattr(self, '_access_cache', {}).values()
                      if isinstance(access, dict) and access.get('last_fetched_at') and access.get('fetch_count')),
                     key=lambda access: access['last_fetched_at'], default=None)
        if latest and (info := format_access_summary(latest)):
            company = latest.get('company_name')
            if not company and latest.get('client_id'):
                row = self.store.db.execute('SELECT name FROM portal_companies WHERE id=?', (latest['client_id'],)).fetchone()
                company = row['name'] if row else None
            self.dashboard_fetch_info.setText(
                f"<b>Company:</b> {escape(str(company or 'Client'))} &nbsp;•&nbsp; <b>{info['header']}</b><br>"
                f"<span style='color: #2563eb; font-weight: 600;'>{info['diamonds']}</span> &nbsp;•&nbsp; "
                f"IP: {info['ip']} ({info['agent']})"
            )
        elif getattr(self, '_activity_errors', {}):
            self.dashboard_fetch_info.setText('Fetch status unavailable. Retrying automatically.')
        elif getattr(self, '_activity_worker', None) and not getattr(self, '_activity_checked', set()):
            self.dashboard_fetch_info.setText('Checking client API fetch activity...')
        else:
            self.dashboard_fetch_info.setText('No client API fetches recorded yet.')

    def refresh_history(self):
        from .dashboard import history_cutoff, history_entries
        from .portal_ui import update_audit_paging

        profiles=self.store.get('profiles',[])
        companies=self.store.companies()
        comp_by_id={c['id']:c for c in companies}
        cutoff = history_cutoff()

        rows = self.store.db.execute("""
            SELECT j.id,j.profile,j.created,j.filename,j.kind,j.state,j.records,j.detail,
                   r.body AS response_body,r.status AS response_status,r.filename AS response_filename,r.kind AS response_kind
            FROM jobs j LEFT JOIN responses r ON r.id=(SELECT MAX(id) FROM responses WHERE job_id=j.id)
            WHERE j.created >= ? ORDER BY j.id DESC
        """, (cutoff,))
        entries=history_entries(rows,profiles)
        for e in entries:
            e['diamond_type']='Legacy '+e['kind']
            e['op_type']='Legacy Publish'
        for error in self.store.db.execute('SELECT * FROM errors WHERE created >= ? ORDER BY id DESC LIMIT 100', (cutoff,)):
            p=next((p for p in profiles if p['id']==error['profile']),{})
            entries.append(dict(id=None,created=error['created'],diamond_type=p.get('kind',error['profile']),op_type='Validation Error',records=0,result='Failure',detail=error['detail']))
        for e in self.store.db.execute('SELECT * FROM portal_history WHERE created >= ? ORDER BY id DESC LIMIT 300', (cutoff,)):
            c=comp_by_id.get(e['client_id'])
            if c and c.get('kinds'):
                try:kinds_list=json.loads(c['kinds']);d_type=', '.join(kinds_list)
                except Exception:d_type='All'
            else:d_type='All'
            event=e['event'];cname=e['name']
            if 'fetch' in event.lower():op_type=f"Fetch by {cname}"
            elif event.lower() in ('publish','email'):op_type=f"{event.title()} ({cname})"
            else:op_type=f"{event} ({cname})"
            entries.append(dict(id=-e['id'],created=e['created'],diamond_type=d_type,op_type=op_type,records=e['records'],result=e['state'],detail=e['detail']))

        cache=getattr(self,'_access_cache',{})
        for cid,acc in cache.items():
            if acc and isinstance(acc,dict) and acc.get('fetch_count') and acc.get('last_fetched_at'):
                from datetime import datetime
                try:ts=acc['last_fetched_at'].replace('Z','+00:00');created_sec=datetime.fromisoformat(ts).timestamp()
                except (AttributeError, ValueError, TypeError, OSError, OverflowError):
                    continue
                cname=acc.get('company_name') or comp_by_id.get(cid,{}).get('name') or 'Client'
                nat=acc.get('natural_count',0);lab=acc.get('lab_grown_count',0);tot=acc.get('total_count',nat+lab)
                if nat and lab:d_type='Natural & Lab Grown'
                elif nat:d_type='Natural'
                elif lab:d_type='Lab Grown'
                else:d_type='All'
                entries.append(dict(id=None,created=created_sec,diamond_type=d_type,op_type=f"Fetch by {cname}",records=tot,result='Success',detail=f"API download from IP {acc.get('last_ip')} using {acc.get('last_user_agent')}. Delivered: {nat} Natural, {lab} Lab Grown."))

        audit_labels={'accepted':'Accepted','missing_key':'Missing key','unknown_key':'Unknown key','revoked_key':'Revoked key','suspended_company':'Suspended company'}
        audit_sql = 'SELECT * FROM portal_auth_audit WHERE created >= ? ORDER BY created DESC LIMIT 3000'
        for audit_row in self.store.db.execute(audit_sql, (cutoff,)):
            audit=json.loads(audit_row['payload'])
            cname=audit['company_name'];fingerprint=audit.get('key_fingerprint');key_label=('Key ...'+fingerprint) if fingerprint else 'Missing key'
            status=audit_labels[audit['result']]
            title='Authentication - '+cname+' - '+key_label+' - '+str(audit['http_status'])
            detail=(cname+' | '+key_label+' | HTTP '+str(audit['http_status'])+' | '+status+'\n'
                    +'Company ID: '+str(audit.get('client_id') or 'Unknown')+'\nRequest ID: '+audit['request_id']
                    +'\nTime (UTC): '+audit['time']+'\nIP: '+audit['ip']+'\nUser agent: '+audit['user_agent']+'\nMethod: '+audit['method'])
            entries.append(dict(id=None,created=audit_row['created'],diamond_type='API access',op_type=title,records='',result=status,detail=detail,audit=audit))

        entries.sort(key=lambda e:e['created'],reverse=True)

        selected = self.history_filter.currentText()
        visible = [
            entry for entry in entries
            if entry['created'] >= cutoff and (
                selected in ('All results', entry['result'])
                or (selected == 'Authentication' and entry.get('audit'))
            )
        ][:getattr(self, '_history_limit', 300)]
        auth_layout=selected in ('Authentication','Accepted','Missing key','Unknown key','Revoked key','Suspended company')
        update_audit_paging(self)
        if getattr(self, '_history_rendered', None) == (auth_layout, visible):
            return
        self._history_rendered = (auth_layout, visible)
        if getattr(self,'_history_auth_layout',None)!=auth_layout:
            self._history_auth_layout=auth_layout
            self.history.setHorizontalHeaderLabels(['Date & time','Company','Result','HTTP','Key fingerprint','Request details'] if auth_layout else ['Date & time','Diamond Type','Status','Results (Diamonds)','Type','Message'])
            for column,width in enumerate([160,170,180,65,150] if auth_layout else [160,130,140,140,160]):self.history.setColumnWidth(column,width)
        self.history.setRowCount(len(visible));self.history_ids=[e['id'] for e in visible];self.history_details=[e['detail'] for e in visible]
        for row,e in enumerate(visible):
            d_time=time.strftime('%Y-%m-%d %H:%M:%S',time.localtime(e['created']))
            d_type=e.get('diamond_type','All')
            status=e['result']
            results=f"{e['records']} diamonds" if (isinstance(e['records'],int) and e['records']>0) else str(e['records'])
            op_type=e.get('op_type','Operation')
            detail=e['detail']

            values=[d_time,d_type,status,results,op_type,detail]
            if auth_layout and e.get('audit'):
                audit=e['audit'];values=[time.strftime('%d %b, %I:%M %p',time.localtime(e['created'])),audit['company_name'],status,str(audit['http_status']),('...'+audit['key_fingerprint']) if audit.get('key_fingerprint') else '-',detail]
            for column,value in enumerate(values):
                item=QTableWidgetItem('' if column==2 else value);item.setToolTip(value)
                if column==2:item.setData(Qt.UserRole,value);self.history.setCellWidget(row,column,status_badge(value))
                self.history.setItem(row,column,item)
    def refresh_connections(self):
        profiles = self.store.get('profiles', [])
        for kind,label in self.connection_labels.items():
            p=next((p for p in profiles if p['kind']==kind),None)
            label.setText((p['path']+'\nWorksheet: '+p['sheet']+' - '+str(len(p['mapping']))+' mapped columns - '+('Monitoring enabled' if p.get('enabled',True) else 'Monitoring disabled')) if p else 'No Excel workbook connected')
    def read_profiles(self):
        text = self.editor.toPlainText().strip()
        if not text:
            return []
        try:
            profiles = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f'Profile settings contain invalid JSON at line {exc.lineno}, column {exc.colno}. Use Reload saved settings to restore your saved configuration.') from None
        if isinstance(profiles, dict):
            profiles = [profiles] if profiles else []
        if not isinstance(profiles, list) or any(not isinstance(p, dict) or not {'id', 'mapping', 'path', 'sheet', 'kind'} <= p.keys() for p in profiles):
            raise ValueError('Profile settings must contain inventory profiles. Use Reload saved settings to restore your saved configuration, then use Add Excel file.')
        return profiles
    def reload_profiles(self):
        self.editor.setPlainText(json.dumps(self.store.get('profiles', []), indent=2))
        self.update_status('Saved profile settings restored')
    def save(self):
        try:
            profiles = self.read_profiles()
            if not isinstance(profiles, list): raise ValueError()
            ids = set()
            for p in profiles:
                if not p['id'] or p['id'] in ids or p['kind'] not in ('Natural','Lab Grown'): raise ValueError()
                ids.add(p['id'])
                if not isinstance(p['mapping'], dict) or not p['path']: raise ValueError()
                if not p['sheet']: raise ValueError()
                if any('key' in k.lower() for k in p): raise ValueError('Credentials belong in API credentials tab')
                if not isinstance(p.get('required', []), list) or not isinstance(p.get('numeric', []), list): raise ValueError()
                if not all(isinstance(k, str) and isinstance(v, str) and k and v for k, v in p['mapping'].items()): raise ValueError()
                if has_duplicate_mapping_fields(p['mapping'], allow_multiple_images=True):
                    raise ValueError()
                p['mapping'] = {column: inventory_mapping_field(field) for column, field in p['mapping'].items()}
            self.save_workspace_profiles(profiles)
            self.store.set('profiles', profiles)
            self.update_status('Profiles saved')
            return True
        except Exception:
            QMessageBox.warning(self, 'Invalid configuration', 'Check JSON, unique profile IDs, kind, sheet and mappings. Check workbook and column mappings.')
            return False
    def remove_profile(self, kind):
        profiles = self.store.get('profiles', [])
        existing = next((p for p in profiles if p.get('kind') == kind), None)
        if not existing:
            return
        if QMessageBox.question(self, f'Disconnect {kind}', f'Disconnect {kind} Diamonds Excel workbook?\nYou can reconnect it anytime.') != QMessageBox.Yes:
            return
        profiles = [p for p in profiles if p.get('kind') != kind]
        try:
            self.save_workspace_profiles(profiles)
        except Exception:
            QMessageBox.warning(self, 'Workspace settings', 'Could not save the workspace changes. Try again.')
            return
        self.store.set('profiles', profiles)
        self.store.db.execute('DELETE FROM portal_cache WHERE kind=?', (kind,))
        self.store.db.execute("DELETE FROM errors WHERE profile=?", (existing.get('id', ''),))
        self.store.db.commit()
        self.editor.setPlainText(json.dumps(profiles, indent=2))
        self.update_status(f'{kind} workbook disconnected')
        self.refresh()
    def add_file(self, inventory_kind=None, persist=False, edit=False):
        try:
            profiles = self.read_profiles()
        except ValueError as exc:
            QMessageBox.warning(self, 'Profile settings', str(exc)); return
        existing = next((p for p in profiles if p['kind'] == inventory_kind), None)
        if edit and not existing:
            QMessageBox.information(self, 'Connect Excel first', 'Connect a workbook before editing its mapping.'); return
        path = existing['path'] if edit else QFileDialog.getOpenFileName(self,'Select inventory workbook','','Excel (*.xlsx)')[0]
        if not path: return
        try:
            from openpyxl import load_workbook
            wb = load_workbook(path, read_only=True, data_only=True)
            try:
                sheet, ok = choose_item(self, 'Worksheet', 'Choose inventory sheet', wb.sheetnames, 0, False)
                if not ok: return
                headers = next(wb[sheet].values, ())
            finally:
                wb.close()
            dialog = QDialog(self); dialog.setWindowTitle('Column mapping'); dialog.resize(860,640);dialog.setMinimumSize(680,440)
            form = dialog_layout(dialog)
            heading=QLabel('Column mapping');heading.setObjectName('dialogTitle');form.addWidget(heading)
            kind = QComboBox(); kind.addItems([inventory_kind] if inventory_kind else ['Natural','Lab Grown']);kind.setMinimumHeight(40)
            if inventory_kind:
                kind.hide();badge=QLabel(inventory_kind+' diamonds');badge.setObjectName('badge');form.addWidget(badge,0,Qt.AlignLeft)
            else:form.addWidget(kind)
            note=QLabel('Match your Excel columns to inventory fields. Leave a field blank to skip it.');note.setWordWrap(True);note.setObjectName('muted');form.addWidget(note)
            table=QTableWidget(len(headers),2);table.setObjectName('mappingTable');table.setHorizontalHeaderLabels(['Excel column','API field']);configure_table(table,56,False);table.setColumnWidth(0,240);table.setItemDelegateForColumn(0,ColumnLabelDelegate(table))
            used = set()
            existing_mapping = existing.get('mapping', {}) if existing else {}
            for index, header in enumerate(headers):
                table.setItem(index, 0, QTableWidgetItem(str(header or '')))
                field = QComboBox()
                field.setEditable(True)
                field.lineEdit().setPlaceholderText('Skip column')
                field.addItems(['', *INVENTORY_MAPPING_FIELDS])
                suggested = inventory_mapping_field(existing_mapping.get(str(header).strip()) or suggested_field(header))
                if suggested in used and suggested != 'Image':
                    suggested = ''
                if suggested:
                    used.add(suggested)
                field.setCurrentText(suggested)
                table.setCellWidget(index, 1, MappingField(field))
            table.horizontalHeader().setStretchLastSection(True);form.addWidget(table,1)
            form.addWidget(dialog_buttons(dialog,'Save mapping'))
            if dialog.exec() != QDialog.Accepted: return
            p = dict(existing) if existing else new_profile(); p['path']=path; p['id']=existing['id'] if existing else 'feed-'+str(time.time_ns())
            p['sheet'] = sheet; p['kind'] = kind.currentText()
            p.setdefault('upload_on_save', True)
            p['mapping'] = {}
            for index, header in enumerate(headers):
                target = table.cellWidget(index, 1).currentText().strip()
                if target:
                    p['mapping'][str(header).strip()] = inventory_mapping_field(target)
            if inventory_kind: profiles = [old for old in profiles if old['kind'] != inventory_kind]
            profiles.append(p); self.editor.setPlainText(json.dumps(profiles,indent=2))
            if persist:
                if self.save():
                    self.sync()
                else:
                    self.reload_profiles()
                self.refresh()
        except Exception as exc:
            QMessageBox.warning(self, 'Could not add workbook', workbook_error({'path':path,'kind':inventory_kind or 'Inventory'},exc)+'\nYour saved profiles are unchanged.')
    def auto_map(self):
        try:
            from openpyxl import load_workbook
            profiles = self.read_profiles()
            for profile in profiles:
                wb = load_workbook(profile['path'], read_only=True, data_only=True)
                try: headers = next(wb[profile['sheet']].values, ())
                finally: wb.close()
                mapping = {column: inventory_mapping_field(field) for column, field in profile['mapping'].items()}
                profile['mapping'] = mapping
                used = set(mapping.values())
                for header in headers:
                    column = str(header or '').strip()
                    target = inventory_mapping_field(suggested_field(column))
                    if column not in mapping and target and (target == 'Image' or target not in used):
                        mapping[column] = target
                        used.add(target)
                profile['confirmed'] = False
            self.editor.setPlainText(json.dumps(profiles, indent=2))
            self.update_status('Mappings suggested. Preview the API payload, then save profiles.')
        except Exception as exc:
            QMessageBox.warning(self, 'Mapping failed', workbook_error(locals().get('profile',{}),exc)+'\nNo mappings were saved.')
    def show_inventory(self, kind):
        profile = next((p for p in self.store.get('profiles', []) if p.get('kind') == kind), None)
        if profile is None:
            QMessageBox.information(self, f'{kind} Diamonds',
                                    f'Connect a {kind} workbook in Excel Mapping to view its inventory.')
            return
        from .dashboard import show_workbook_inventory
        show_workbook_inventory(self, profile)

    def preview_payload(self):
        try:
            profiles = self.read_profiles()
            if not profiles:
                QMessageBox.information(self, 'No files', 'Add an Excel file first.'); return
            labels = [f"{p['id']} ({p['kind']})" for p in profiles]
            chosen, ok = choose_item(self, 'Payload preview', 'Choose inventory profile', labels, 0, False)
            if not ok: return
            profile = profiles[labels.index(chosen)]
            payload = apply_website_rate(self.worker.parse_profile(profile), {}, truncate=True)
            dialog = QDialog(self); dialog.setWindowTitle('API payload preview — nothing is sent'); dialog.resize(780, 600)
            layout = dialog_layout(dialog)
            layout.addWidget(QLabel(f"Validated {len(payload['diamonds'])} records. Showing the first 10 records before company price adjustments."))
            editor = QPlainTextEdit(json.dumps({'diamonds': payload['diamonds'][:10]}, indent=2, ensure_ascii=False))
            editor.setReadOnly(True); layout.addWidget(editor)
            buttons = QDialogButtonBox(QDialogButtonBox.Close); buttons.rejected.connect(dialog.reject); layout.addWidget(buttons)
            dialog.exec()
        except Exception as exc:
            QMessageBox.warning(self, 'Inventory preview failed', workbook_error(locals().get('profile',{}),exc))
    def preview(self):
        path, _ = QFileDialog.getOpenFileName(self,'Preview workbook','','Excel (*.xlsx)')
        if not path: return
        try:
            from openpyxl import load_workbook
            wb = load_workbook(path,read_only=True,data_only=True)
            try:
                sheet, ok = choose_item(self,'Worksheet','Choose sheet',wb.sheetnames,0,False)
                if ok:
                    from itertools import islice
                    text = '\n'.join(str(r) for r in islice(wb[sheet].values, 11))
                    QMessageBox.information(self,'First 10 rows',text)
            finally: wb.close()
        except Exception as exc:
            QMessageBox.warning(self,'Preview failed',workbook_error({'path':path},exc))
    def save_key(self):
        QMessageBox.information(self,'Pull publishing','Manage company API access in API Access. DRC upload keys are not used.')
    def retry(self):
        QMessageBox.information(self,'Legacy history','Legacy DRC jobs are read-only and cannot be resent. Publish current inventory through the pull API instead.')
    def closeEvent(self,event):
        if QSystemTrayIcon.isSystemTrayAvailable(): self.hide(); event.ignore()
        elif self.exit():
            event.accept()
        else:
            event.ignore()
    def exit(self):
        if self.rapaport_page.busy:
            QMessageBox.information(self, 'Rapaport operation in progress', 'Wait for the Rapaport operation to finish before exiting.')
            return False
        if hasattr(self, 'updater'): self.updater.stop()
        act_w = getattr(self, '_activity_worker', None)
        if act_w and act_w.isRunning():
            act_w.requestInterruption()
            act_w.wait(2000)
        self.worker.requestInterruption(); self.worker.wait(2000); self.tray.hide(); QApplication.quit()
        return True

    def change_owner_password(self):
        from .workspace_ui import ChangePasswordDialog

        self._changing_password = True
        try:
            dialog = ChangePasswordDialog(self)
            result = dialog.exec()
        except Exception:
            QMessageBox.warning(self, 'Change password', 'Could not open the password form. Sign in and try again.')
            return
        finally:
            self._changing_password = False
        if dialog.session_expired:
            self.require_owner_sign_in(dialog.session_token)
        elif result == QDialog.Accepted:
            QMessageBox.information(self, 'Change password', 'Your password has been changed.')

    def request_owner_sign_out(self):
        if not self.sign_out_owner():
            QMessageBox.information(self, 'Sign out', 'Wait for the current inventory operation to finish.')

    def require_owner_sign_in(self, token):
        info = configuration(self.store)
        if (self._session_ending or not info
                or portal_secrets.get_secret(token_slot(info['origin'])) != token):
            return
        if not self._changing_password and self.sign_out_owner(revoke=False):
            self.sign_in_message = 'Your session ended. Sign in to continue.'
        else:
            QTimer.singleShot(1000, self, lambda: self.require_owner_sign_in(token))

    def sign_out_owner(self, *, revoke=True):
        if self._session_ending:
            return True
        if self.rapaport_page.busy or not self.worker.publisher_lock.acquire(blocking=False):
            return False
        try:
            origin = configuration(self.store)['origin']
            slot = token_slot(origin)
            token = portal_secrets.get_secret(slot)
            portal_secrets.remove_secret(slot)
            self.worker.requestInterruption()
        finally:
            self.worker.publisher_lock.release()
        self._session_ending = True
        if revoke and token:
            Thread(target=end_owner_session, args=(origin, token), daemon=True).start()
        self.tray.hide()
        self.hide()
        self.backup_timer.stop()
        QTimer.singleShot(0, lambda: QApplication.exit(SIGN_IN_AGAIN))
        return True


def end_owner_session(origin, token):
    try:
        with WorkspaceClient(origin, token, timeout=5) as client:
            client.call('POST', '/owner/sign-out')
    except Exception:
        # Local sign-out also works when the workspace server is unreachable.
        pass


def run_authenticated_desktop(app, instance, dbpath, startup):
    sign_in_message = ''
    while True:
        store = Store(dbpath)
        login = OwnerSignIn(store)
        if sign_in_message:
            login.message(sign_in_message, error=True)
        instance.activated.connect(login.restore_window)
        try:
            authenticated = login.exec() == QDialog.Accepted
        finally:
            instance.activated.disconnect(login.restore_window)
            store.db.close()
            login.deleteLater()
        if not authenticated:
            return

        window = Window(dbpath)
        if os.environ.get('CHINTAMANI_DISABLE_UPDATES') != '1':
            from .update_ui import UpdateController
            window.updater = UpdateController(window, dbpath.parent/'updates', can_install=bool(getattr(sys, 'frozen', False)))
        else:
            window.update_button.setEnabled(False)
            window.update_button.setToolTip('Updates are disabled for this test session.')
        if not startup or not QSystemTrayIcon.isSystemTrayAvailable():
            window.show()
        instance.activated.connect(window.open_window)
        try:
            exit_code = app.exec()
        finally:
            instance.activated.disconnect(window.open_window)
            if hasattr(window, 'updater'):
                window.updater.stop()
            window.backup_timer.stop()
            for worker in (window.worker, getattr(window, '_activity_worker', None), window.backup_worker):
                if worker and worker.isRunning():
                    worker.requestInterruption()
                    worker.wait()
            window.timer.stop()
            window.tray.hide()
            window.hide()
            window.store.db.close()
            window.deleteLater()
        if exit_code != SIGN_IN_AGAIN:
            return
        sign_in_message = window.sign_in_message
        startup = False

def main():
    if '--provision-credentials' in sys.argv or '--credential-self-test' in sys.argv:
        raise SystemExit(2)  # Legacy DRC provisioning is intentionally disabled.
    if '--portal-self-test' in sys.argv:
        import argparse,tempfile
        from .portal_store import PortalStore
        from .yahoo_mail import SMTP_HOST
        from .integration_guide import guide_pdf
        parser=argparse.ArgumentParser();parser.add_argument('--portal-self-test',action='store_true');parser.add_argument('--diagnostics-output',required=True);args=parser.parse_args()
        with tempfile.TemporaryDirectory() as directory:
            test_store=PortalStore(Path(directory)/'test.db')
            company_id=test_store.add_company('Offline test','test@example.com',['Natural'],secret_writer=lambda *a:None)
            assert test_store.company(company_id)['status']=='Draft'
            test_store.db.close()
        pdf=guide_pdf('https://inventory.example.com/api/v1/inventory',['Natural'])
        report={'ok':pdf.startswith(b'%PDF'),'offline':True,'requests_sent':0,'mode':'pull-only','legacy_dispatch':False,'mail_provider':'Yahoo Mail','smtp_host':SMTP_HOST,'pdf_ready':True}
        Path(args.diagnostics_output).write_text(json.dumps(report,indent=2));return
    if '--diagnose' in sys.argv:
        import argparse
        import threading
        parser = argparse.ArgumentParser()
        parser.add_argument('--diagnose',action='store_true')
        parser.add_argument('--inventory-kind',choices=['Natural','Lab Grown'],default='Natural')
        parser.add_argument('--diagnostics-output',required=True)
        args = parser.parse_args()
        result = []
        thread = threading.Thread(target=lambda: result.append(run_preflight(args.inventory_kind)))
        thread.start(); thread.join()
        Path(args.diagnostics_output).write_text(json.dumps(result[0],indent=2),encoding='utf-8')
        return
    startup = '--startup' in sys.argv
    app = QApplication([arg for arg in sys.argv if arg != '--startup'])
    app.setApplicationName('Chintamani Gems')
    app.setApplicationDisplayName('Chintamani Gems')
    app.setWindowIcon(app_icon())
    app.setStyle('Fusion')
    if os.name == 'nt':
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('ChintamaniGems.Inventory')
    app.setQuitOnLastWindowClosed(False)
    # Inno Setup checks this mutex and never force-closes a running sync worker.
    mutex = None
    if os.name == 'nt':
        ctypes.windll.kernel32.CreateMutexW.restype = ctypes.c_void_p
        ctypes.windll.kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        mutex = ctypes.windll.kernel32.CreateMutexW(None, False, 'Local\\ChintamaniGemsInventory')
    root = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'DRCInventorySync'
    root.mkdir(parents=True,exist_ok=True)
    instance = Instance(root)
    try:
        if not instance.acquire():
            if not instance.notify():
                QMessageBox.information(None, 'App is starting', 'The app is still starting or an older version is running. Open it from the Chintamani Gems tray icon, or exit that copy and reopen this version.')
            return
        try:
            run_authenticated_desktop(app, instance, root/'sync.db', startup)
        finally:
            instance.close()
    finally:
        if mutex:
            ctypes.windll.kernel32.CloseHandle(mutex)

if __name__ == '__main__': main()
