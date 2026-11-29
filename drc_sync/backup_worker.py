"""Run workspace backups separately from the inventory publisher."""
from PySide6.QtCore import QThread, Signal

from . import portal_secrets
from .backup import BACKUP_SETTING, sync_backup
from .portal_client import HostingError
from .portal_store import PortalStore
from .workspace import WorkspaceClient, token_slot, workspace_context


class BackupWorker(QThread):
    restored = Signal()
    session_expired = Signal(str)

    def __init__(self, dbpath, parent=None):
        super().__init__(parent)
        self.dbpath = dbpath

    def run(self):
        store = PortalStore(self.dbpath)
        token = None
        info = None
        try:
            info = workspace_context(store)
            if not info:
                return
            token = portal_secrets.get_secret(token_slot(info['origin']))
            if not token:
                return
            if info.get('backup_enabled'):
                if sync_backup(store, self.dbpath.parent, info):
                    self.restored.emit()
            else:
                with WorkspaceClient(info['origin'], token, timeout=10) as client:
                    client.call('GET', '/owner/session')
        except Exception as error:
            if token and getattr(error, 'http_status', None) == 401:
                self.session_expired.emit(token)
            elif info and info.get('backup_enabled'):
                message = str(error) if isinstance(error, HostingError) else 'Workspace backup unavailable. It will retry.'
                state = store.get(BACKUP_SETTING, {})
                store.set(BACKUP_SETTING, {**state, 'status': message})
        finally:
            store.db.close()
