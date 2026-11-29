"""Password changes from the signed-in desktop Profile menu."""
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QVBoxLayout

from . import portal_secrets
from .dialogs import dialog_layout
from .portal_client import HostingError
from .sign_in import MIN_PASSWORD_LENGTH, SignInRequest, caption, input_field, login_client
from .workspace import configuration, token_slot


class ChangePasswordDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.setWindowTitle('Change password')
        self.setMinimumWidth(420)
        self.origin = configuration(window.store)['origin']
        self.slot = token_slot(self.origin)
        self.session_token = portal_secrets.get_secret(self.slot)
        self.session_expired = False
        self.request = None

        layout = dialog_layout(self)
        form = QVBoxLayout()
        self.current = input_field(form, 'Current password', secret=True)
        self.new = input_field(form, 'New password', secret=True)
        self.confirm = input_field(form, 'Confirm new password', secret=True)
        layout.addLayout(form)
        layout.addWidget(caption(f'Use at least {MIN_PASSWORD_LENGTH} characters.', 'hint'))
        self.status = caption('', 'status', wrap=True)
        layout.addWidget(self.status)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self.save)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    def save(self):
        if self.request:
            return
        current, new = self.current.text(), self.new.text()
        if not current:
            self.status.setText('Enter your current password.')
        elif len(new) < MIN_PASSWORD_LENGTH:
            self.status.setText(f'Use at least {MIN_PASSWORD_LENGTH} characters.')
        elif new != self.confirm.text():
            self.status.setText('The passwords do not match.')
        elif new == current:
            self.status.setText('Choose a different password.')
        else:
            def change():
                with login_client(self.origin, self.session_token) as client:
                    client.change_password(current, new)
                    return client.token

            self.status.setText('Changing your password…')
            self.buttons.setEnabled(False)
            self.request = SignInRequest(change, self)
            self.request.finished.connect(self.finished_request)
            self.request.start()

    def finished_request(self):
        request = self.request
        self.request = None
        self.buttons.setEnabled(True)
        try:
            if request.error:
                if getattr(request.error, 'http_status', None) == 401:
                    self.session_expired = True
                    self.reject()
                else:
                    message = str(request.error) if isinstance(request.error, HostingError) else 'Could not change your password.'
                    self.status.setText(message)
                return
            try:
                portal_secrets.put_secret(self.slot, request.result)
            except Exception:
                # The server has already changed the password and revoked the old token.
                self.session_expired = True
                self.reject()
                return
            self.accept()
        finally:
            request.deleteLater()

    def reject(self):
        if not self.request:
            super().reject()
