"""Settings maintenance consent tests with isolated profiles; no real cloud or AI."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QCheckBox, QDialog, QDialogButtonBox, QLabel, QWidget

from shiye.config import Settings
from shiye.store import Store
from shiye.ui_settings import SettingsDialog


ROOT = Path(__file__).resolve().parents[1]


class MaintenanceWindow(QWidget):
    def __init__(self, root):
        super().__init__()
        self.store = Store(root)
        self.settings = Settings(root)
        self.sync_busy = False
        self.saving_note = False
        self.jobs = Mock(busy=False)
        self.reset_account_from_cloud = Mock()
        self.clear_local_cache = Mock()
        self.account_record = None
        self.guard = Mock(return_value=True)


class UIMaintenanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        artifacts = ROOT / ".agent-artifacts" / "test-runs"
        artifacts.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="ui-maintenance-", dir=artifacts)
        self.window = MaintenanceWindow(Path(self.temp.name))
        self.dialogs = []
        for target in ("urllib.request.OpenerDirector.open", "socket.create_connection"):
            guard = patch(target, side_effect=AssertionError("UI maintenance tests forbid real network"))
            guard.start()
            self.addCleanup(guard.stop)

    def tearDown(self):
        for dialog in self.dialogs:
            dialog.pending = 0
            dialog.reject()
            dialog.deleteLater()
        self.window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        self.temp.cleanup()

    def dialog(self, *, cloud=True, local=False):
        if cloud:
            self.window.settings.update(repo="fixture/ai-notes")
            self.window.settings.set_secret("github_token", "fake-ui-token")
        if local:
            self.window.account_record = {"kind": "local", "login": "local:default", "username": "用户1"}
        dialog = SettingsDialog(self.window)
        self.dialogs.append(dialog)
        return dialog

    def test_data_page_distinguishes_cache_from_destructive_cloud_restore(self):
        dialog = self.dialog()
        labels = "\n".join(label.text() for label in dialog.findChildren(QLabel))
        self.assertIn("共同同步基线", labels)
        self.assertIn("未同步", labels)
        self.assertIn("强制完整备份", labels)
        self.assertIn("设置与 AI Key", labels)
        self.assertIn("不是安全擦除", labels)
        self.assertTrue(dialog.cloud_restore_button.isEnabled())
        self.assertTrue(dialog.clear_cache_button.isEnabled())

    def test_no_repo_and_local_account_disable_and_reject_cloud_restore(self):
        for local in (False, True):
            dialog = self.dialog(cloud=local, local=local)
            self.assertFalse(dialog.cloud_restore_button.isEnabled())
            with patch("shiye.ui_settings.error") as error, patch.object(dialog, "confirm_cloud_restore") as consent:
                dialog.reset_account_from_cloud()
            error.assert_called_once()
            consent.assert_not_called()
            self.window.reset_account_from_cloud.assert_not_called()
            self.assertTrue(dialog.clear_cache_button.isEnabled())

    def test_busy_sync_jobs_save_and_dialog_pending_prevent_both_actions(self):
        dialog = self.dialog()
        for owner, name in ((self.window, "sync_busy"), (self.window, "saving_note"),
                            (self.window.jobs, "busy"), (dialog, "pending")):
            setattr(owner, name, True)
            with patch("shiye.ui_settings.error") as error, patch("shiye.ui_settings.confirm") as confirm:
                dialog.clear_local_cache()
                dialog.reset_account_from_cloud()
            self.assertEqual(error.call_count, 2)
            confirm.assert_not_called()
            setattr(owner, name, False)
        self.window.clear_local_cache.assert_not_called()
        self.window.reset_account_from_cloud.assert_not_called()

    def test_first_confirmation_checkbox_is_unchecked_and_continue_disabled(self):
        dialog = self.dialog()
        def inspect(confirm_dialog):
            checkbox = confirm_dialog.findChild(QCheckBox, "cloudRestoreAcknowledgement")
            self.assertFalse(checkbox.isChecked())
            buttons = confirm_dialog.findChild(QDialogButtonBox)
            proceed = buttons.button(QDialogButtonBox.StandardButton.Ok)
            cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
            self.assertFalse(proceed.isEnabled())
            self.assertFalse(proceed.isDefault())
            self.assertTrue(cancel.isDefault())
            checkbox.setChecked(True)
            self.assertTrue(proceed.isEnabled())
            return QDialog.DialogCode.Accepted
        with patch.object(QDialog, "exec", inspect):
            self.assertTrue(dialog.confirm_cloud_restore())

    def test_programmatic_accept_without_checkbox_is_rejected(self):
        dialog = self.dialog()
        with patch.object(QDialog, "exec", return_value=QDialog.DialogCode.Accepted):
            self.assertFalse(dialog.confirm_cloud_restore())

    def test_cancel_at_either_confirmation_never_calls_restore(self):
        dialog = self.dialog()
        with patch.object(dialog, "confirm_cloud_restore", return_value=False), patch("shiye.ui_settings.confirm") as final:
            dialog.reset_account_from_cloud()
            final.assert_not_called()
        with patch.object(dialog, "confirm_cloud_restore", return_value=True), patch("shiye.ui_settings.confirm", return_value=False):
            dialog.reset_account_from_cloud()
        self.window.reset_account_from_cloud.assert_not_called()

    def test_two_confirmations_delegate_to_main_without_saving_settings_or_worker_qt(self):
        dialog = self.dialog()
        dialog.theme.setCurrentIndex(1)
        with patch.object(dialog, "confirm_cloud_restore", return_value=True), \
                patch("shiye.ui_settings.confirm", return_value=True), \
                patch.object(dialog, "save", side_effect=AssertionError("maintenance must not save dialog edits")):
            dialog.reset_account_from_cloud()
        self.window.reset_account_from_cloud.assert_called_once_with()
        self.window.guard.assert_not_called()  # Main owns guard + all worker/timer lifecycle.
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
        self.assertEqual(self.window.settings.get("theme"), "light")
        self.window.jobs.submit.assert_not_called()

    def test_background_work_started_during_confirmation_blocks_restore(self):
        dialog = self.dialog()
        def confirm(*args):
            self.window.jobs.busy = True
            return True
        with patch.object(dialog, "confirm_cloud_restore", return_value=True), \
                patch("shiye.ui_settings.confirm", side_effect=confirm), patch("shiye.ui_settings.error") as error:
            dialog.reset_account_from_cloud()
        error.assert_called_once()
        self.window.reset_account_from_cloud.assert_not_called()

    def test_clear_cache_confirms_then_delegates_without_settings_save(self):
        dialog = self.dialog()
        with patch("shiye.ui_settings.confirm", return_value=False):
            dialog.clear_local_cache()
        self.window.clear_local_cache.assert_not_called()
        with patch("shiye.ui_settings.confirm", return_value=True):
            dialog.clear_local_cache()
        self.window.clear_local_cache.assert_called_once_with()
        self.window.jobs.submit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
