"""Account gate tests never open the user database or send real requests."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from PySide6.QtCore import QCoreApplication,QEvent,QElapsedTimer
from PySide6.QtWidgets import QApplication,QDialog,QLabel
from shiye.accounts import AccountManager
from shiye.config import Settings
from shiye.ui_login import UnlockDialog,LockedRemoteDialog,TokenDialog,select_session,prepare_legacy_lock
from shiye.store import Store
from shiye.ui_main import MainWindow
from shiye.ui_settings import SettingsDialog

ROOT=Path(__file__).resolve().parents[1]


class UIAccountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.app=QApplication.instance() or QApplication([])
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=ROOT/'.agent-artifacts')
        self.root=Path(self.temp.name)
        self.manager=AccountManager(self.root)
        for target in ('urllib.request.OpenerDirector.open','socket.create_connection'):
            guard=patch(target,side_effect=AssertionError('UI tests must not use the network'))
            guard.start();self.addCleanup(guard.stop)
    def tearDown(self):
        QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
        from tests.fs_helpers import cleanup_temporary
        cleanup_temporary(self.temp)
    def local_window(self):
        record=self.manager.register_local()
        root=self.manager.profile_root(record)
        settings=Settings(root)
        window=MainWindow(Store(root),settings)
        window.account_manager=self.manager;window.account_record=record
        def cleanup():
            window.dirty=False;window.close();window.deleteLater()
            QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
        self.addCleanup(cleanup)
        return record,window

    def wait_for_jobs(self,window):
        timer=QElapsedTimer();timer.start()
        while window.jobs.busy and timer.elapsed()<5000:
            self.app.processEvents()
        self.assertFalse(window.jobs.busy,'account migration worker did not finish')

    def test_initial_local_action_needs_no_token_or_network_and_creates_only_after_accept(self):
        dialog=TokenDialog(manager=self.manager)
        with patch('shiye.ui_login.GitHub') as github:
            dialog.local_button.click()
            github.assert_not_called()
        self.assertEqual(dialog.result(),QDialog.DialogCode.Accepted)
        self.assertEqual(self.manager.list_accounts(),[], 'action itself only reports user choice')
        def choose(dialog):
            dialog.use_local();return dialog.result()
        with patch.object(TokenDialog,'exec',choose),patch('shiye.ui_login.GitHub') as github:
            record=select_session(self.manager)
            github.assert_not_called()
        self.assertEqual(record['kind'],'local')
        self.assertEqual(record['username'],'用户1')
        root=self.manager.profile_root(record)
        self.assertFalse((root/'notes.db').exists())
        self.assertFalse((root/'secrets.bin').exists())
        self.assertNotIn('github_login',self.manager.load_local_lock(record))

    def test_initial_cancel_does_not_create_a_profile(self):
        with patch.object(TokenDialog,'exec',return_value=QDialog.DialogCode.Rejected):
            self.assertIsNone(select_session(self.manager))
        self.assertEqual(self.manager.list_accounts(),[])
        self.assertFalse((self.root/'local-account').exists())

    def test_local_existing_selection_without_pin_and_restart_pin_gate(self):
        record=self.manager.register_local()
        dialog=UnlockDialog(self.manager,[record])
        self.assertIn('仅本地',dialog.accounts.itemText(0))
        self.assertFalse(dialog.pin.isEnabled())
        dialog.unlock();self.assertEqual(dialog.result(),QDialog.DialogCode.Accepted)
        self.manager.set_local_lock(record,'本机用户','000007')
        manager=AccountManager(self.root)
        dialog=UnlockDialog(manager,manager.list_accounts())
        dialog.pin.setText('111111');dialog.unlock()
        self.assertIsNone(dialog.record)
        self.assertNotEqual(dialog.result(),QDialog.DialogCode.Accepted)
        dialog.pin.setText('000007');dialog.unlock()
        self.assertEqual(dialog.result(),QDialog.DialogCode.Accepted)
        self.assertFalse((manager.profile_root(record)/'notes.db').exists())

    def test_token_local_action_cannot_bypass_existing_local_pin(self):
        record=self.manager.register_local()
        self.manager.set_local_lock(record,'已加锁','123456')
        from PySide6.QtWidgets import QMessageBox
        def add_account(question):
            buttons=question.buttons();question._test_clicked=next(b for b in buttons if '添加账号' in b.text())
            return 0
        count=[]
        def local_then_cancel(dialog):
            count.append(1)
            if len(count)>1:
                return QDialog.DialogCode.Rejected
            dialog.use_local();return dialog.result()
        # Existing-account question is shown again after PIN cancellation; exit on second question.
        def question_exec(question):
            if len(count):
                question._test_clicked=next(b for b in question.buttons() if b.text()=='退出')
            else:
                add_account(question)
            return 0
        with patch.object(QMessageBox,'exec',question_exec),patch.object(QMessageBox,'clickedButton',lambda q:q._test_clicked),patch.object(TokenDialog,'exec',local_then_cancel),patch.object(UnlockDialog,'exec',return_value=QDialog.DialogCode.Rejected):
            self.assertIsNone(select_session(self.manager))
        self.assertTrue(self.manager.requires_pin(record))

    def test_local_settings_username_pin_are_local_and_do_not_queue_sync_or_token(self):
        record,window=self.local_window()
        dialog=SettingsDialog(window)
        self.assertIn('未登录 GitHub',dialog.account.text())
        self.assertFalse(dialog.sync_ai.isEnabled());self.assertFalse(dialog.sync_ai.isChecked())
        self.assertFalse(dialog.config_pull.isEnabled());self.assertFalse(dialog.minutes.isEnabled())
        hints=' '.join(label.text() for label in dialog.findChildren(QLabel))
        self.assertIn('只保存在本机',hints)
        dialog.account_username.setText('我的离线笔记')
        dialog.new_pin.setText('012345');dialog.repeat_pin.setText('012345')
        dialog.save()
        self.assertTrue(self.manager.verify(record,'012345'))
        self.assertIn('仅本地',window.windowTitle())
        self.assertFalse(window.settings_sync_pending)
        self.assertFalse(window.settings_login_pending)
        self.assertFalse(window.settings.get('repo'))
        self.assertFalse(window.settings.secret('github_token'))
        with patch('shiye.ui_settings.error') as shown,patch.object(window.sync_service,'prepare_config') as sync:
            dialog.transfer_config('local');shown.assert_called_once();sync.assert_not_called()

    def test_local_settings_can_rename_without_enabling_pin(self):
        record,window=self.local_window()
        dialog=SettingsDialog(window)
        dialog.account_username.setText('本机别名');dialog.save()
        self.assertEqual(self.manager.load_local_lock(record)['username'],'本机别名')
        self.assertFalse(self.manager.requires_pin(record))

    def test_local_binding_token_cancel_keeps_source_and_identity(self):
        record,window=self.local_window()
        note=window.store.save('保留笔记','不会丢失')
        dialog=SettingsDialog(window)
        with patch.object(TokenDialog,'exec',return_value=QDialog.DialogCode.Rejected),patch.object(window,'switch_account') as switch:
            dialog.login();switch.assert_not_called()
        self.assertEqual(window.store.get(note['id'])['body'],'不会丢失')
        self.assertEqual(self.manager.list_accounts(),[record])
        self.assertFalse(window.settings.get('repo'))

    def test_local_binding_worker_preserves_notes_and_switches_only_after_complete(self):
        record,window=self.local_window()
        note=window.store.save('待同步笔记','完整本地正文')
        dialog=SettingsDialog(window)
        def token_exec(dialog):
            self.assertFalse(dialog.local_button.isEnabled())
            dialog.token.setText('fake-verified-token')
            dialog.result_value={'login':'bound','repo':'bound/ai-notes','lock':None}
            return QDialog.DialogCode.Accepted
        with patch.object(TokenDialog,'exec',token_exec),patch('shiye.ui_settings.confirm',return_value=True),patch.object(window,'switch_account') as switch:
            dialog.login()
            self.wait_for_jobs(window)
            switch.assert_called_once()
        new=self.manager.get_select('bound')
        self.assertIsNotNone(new)
        self.assertEqual(Store(self.manager.profile_root(new)).get(note['id'])['body'],'完整本地正文')
        self.assertEqual(window.store.get(note['id'])['body'],'完整本地正文')
        self.assertEqual(window.account_record['kind'],'local')
        self.assertFalse(window.settings.get('repo'),'old MainWindow must retain its local settings')
        self.assertEqual(self.manager.active()['login'],'bound')
        selection=UnlockDialog(self.manager,self.manager.list_accounts())
        self.assertEqual(selection.accounts.currentData()['login'],'bound')

    def test_local_binding_remote_pin_cancel_or_final_decline_does_not_copy(self):
        record,window=self.local_window()
        dialog=SettingsDialog(window)
        remote={'format_version':1,'github_login':'remote','username':'远端','pin':'000009'}
        def token_exec(dialog):
            dialog.token.setText('fake')
            dialog.result_value={'login':'remote','repo':'remote/ai-notes','lock':remote}
            return QDialog.DialogCode.Accepted
        with patch.object(TokenDialog,'exec',token_exec),patch.object(LockedRemoteDialog,'exec',return_value=QDialog.DialogCode.Rejected),patch.object(window,'switch_account') as switch:
            dialog.login();switch.assert_not_called()
        self.assertEqual(self.manager.list_accounts(),[record])
        def verify(dialog):
            dialog.pin.setText('000009');dialog.verify(remote);return dialog.result()
        with patch.object(TokenDialog,'exec',token_exec),patch.object(LockedRemoteDialog,'exec',verify),patch('shiye.ui_settings.confirm',return_value=False):
            dialog.login()
        self.assertEqual(self.manager.list_accounts(),[record])
        self.assertFalse((self.root/'accounts'/'remote').exists())

    def test_unprotected_account_selection_enters_without_pin(self):
        record=self.manager.register('first-user')
        self.assertEqual(record['username'],'用户1')
        dialog=UnlockDialog(self.manager,[record])
        self.assertFalse(dialog.pin.isEnabled())
        dialog.unlock()
        self.assertEqual(dialog.result(),QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.record['login'],'first-user')
        self.assertFalse((self.manager.profile_root(record)/'notes.db').exists())
    def test_protected_wrong_pin_cannot_accept_or_open_database(self):
        record=self.manager.register('protected')
        self.manager.set_local_lock(record,'工作账号','001234')
        dialog=UnlockDialog(self.manager,[record])
        dialog.pin.setText('111111');dialog.unlock()
        self.assertNotEqual(dialog.result(),QDialog.DialogCode.Accepted)
        self.assertIsNone(dialog.record)
        dialog.pin.setText('001234');dialog.unlock()
        self.assertEqual(dialog.result(),QDialog.DialogCode.Accepted)
        self.assertFalse((self.manager.profile_root(record)/'notes.db').exists())
    def test_new_device_remote_password_cancel_never_registers_unprotected_profile(self):
        value={'login':'cloud-user','repo':'cloud-user/ai-notes','lock':{'format_version':1,'github_login':'cloud-user','username':'云账号','pin':'123456'}}
        calls=[]
        def token_exec(dialog):
            dialog.token.setText('fake')
            dialog.result_value=value
            calls.append(True)
            return QDialog.DialogCode.Accepted if len(calls)==1 else QDialog.DialogCode.Rejected
        with patch.object(TokenDialog,'exec',token_exec),patch.object(QDialog,'exec',return_value=QDialog.DialogCode.Rejected):
            self.assertIsNone(select_session(self.manager))
        self.assertEqual(self.manager.list_accounts(),[])
    def test_new_device_protected_remote_must_validate_before_profile_and_notes_exist(self):
        document={'format_version':1,'github_login':'cloud-protected','username':'家用账号','pin':'012345'}
        value={'login':'cloud-protected','repo':'cloud-protected/ai-notes','lock':document}
        def token_exec(dialog):
            dialog.token.setText('new-device-token');dialog.result_value=value
            return QDialog.DialogCode.Accepted
        def remote_exec(dialog):
            self.assertEqual(self.manager.list_accounts(),[])
            dialog.pin.setText('012345');dialog.verify(document)
            return dialog.result()
        with patch.object(TokenDialog,'exec',token_exec),patch.object(LockedRemoteDialog,'exec',remote_exec):
            record=select_session(self.manager)
        self.assertEqual(record['username'],'家用账号')
        self.assertTrue(self.manager.requires_pin(record))
        self.assertFalse((self.manager.profile_root(record)/'notes.db').exists())

    def test_old_version_legacy_unprotected_keeps_original_bytes_and_needs_no_new_pin(self):
        old=self.root/'old-version';old.mkdir()
        settings=Settings(old)
        settings.update(github_login='legacy-user',repo='legacy-user/ai-notes')
        settings.set_secret('github_token','legacy-token')
        sentinel=b'opaque preexisting bytes are never read by gate'
        (old/'notes.db').write_bytes(sentinel)
        manager=AccountManager(old);record=manager.list_accounts()[0]
        class ImmediateJobs:
            busy=False
            def __init__(self,*a):pass
            def submit(self,op,done,failed):done(op())
        def accept(dialog):return QDialog.DialogCode.Accepted
        with patch('shiye.ui_login.Jobs',ImmediateJobs),patch('shiye.ui_login.GitHub') as github,patch('shiye.accounts.fetch_remote_lock',return_value=(None,None)),patch.object(QDialog,'exec',accept):
            self.assertTrue(prepare_legacy_lock(manager,record))
        self.assertFalse(manager.requires_pin(record))
        self.assertEqual((old/'notes.db').read_bytes(),sentinel)

    def test_old_offline_notes_can_be_adopted_after_token_verification_without_moving_data(self):
        sentinel=b'preexisting offline note database'
        (self.root/'notes.db').write_bytes(sentinel)
        settings=Settings(self.root)
        settings.set_secret('api_key','fake-old-ai-key')
        manager=AccountManager(self.root)
        value={'login':'adopter','repo':'adopter/ai-notes','lock':None}
        def token_exec(dialog):
            dialog.token.setText('verified-fake-token');dialog.result_value=value
            return QDialog.DialogCode.Accepted
        from PySide6.QtWidgets import QMessageBox
        with patch.object(TokenDialog,'exec',token_exec),patch.object(QMessageBox,'question',return_value=QMessageBox.StandardButton.Yes):
            record=select_session(manager)
        self.assertEqual(record['path'],'.')
        self.assertEqual((self.root/'notes.db').read_bytes(),sentinel)
        self.assertFalse(manager.requires_pin(record))

    def test_remote_startup_baseline_allows_immediate_password_change(self):
        from shiye.accounts import remember_verified_remote, sync_account_lock
        from tests.test_accounts import FakeGitHub, lock_doc
        from types import SimpleNamespace
        gh=FakeGitHub();doc=lock_doc();sha=gh.put_doc(doc)
        record=self.manager.register_verified_remote(doc,doc['pin'])
        root=self.manager.profile_root(record)
        remember_verified_remote(root,'tester/ai-notes',doc,sha)
        self.manager.set_local_lock(record,'更改后用户名','123456',old_pin=doc['pin'])
        settings=SimpleNamespace(root=root,get=lambda key:{'github_login':'tester','repo':'tester/ai-notes'}[key])
        self.assertEqual(sync_account_lock(settings,gh)['status'],'uploaded')
        self.assertEqual(gh.read_doc()['pin'],'123456')

    def test_token_login_preserves_known_repository_and_freezes_credentials(self):
        record=self.manager.register('known');settings=Settings(self.manager.profile_root(record))
        settings.update(repo='known/original-repository')
        dialog=TokenDialog(manager=self.manager);dialog.token.setText('fake')
        class HeldJobs:
            def submit(self,op,done,failed):self.op=op;self.done=done;self.failed=failed
        jobs=HeldJobs();dialog.jobs=jobs
        with patch('shiye.ui_login.GitHub') as github,patch('shiye.accounts.fetch_remote_lock',return_value=(None,None)):
            github.return_value.call.return_value={'login':'known'}
            github.return_value.login.return_value={'login':'known','repo':'known/original-repository'}
            dialog.check()
            self.assertFalse(dialog.token.isEnabled());self.assertFalse(dialog.proxy.isEnabled())
            jobs.done(jobs.op())
            github.return_value.login.assert_called_once_with(preferred_repo='known/original-repository')
        self.assertEqual(dialog.result(),QDialog.DialogCode.Accepted)

    def test_new_user_without_remote_lock_gets_default_name_no_password(self):
        value={'login':'new-user','repo':'new-user/ai-notes','lock':None}
        def token_exec(dialog):
            dialog.token.setText('fake-new-token');dialog.result_value=value
            return QDialog.DialogCode.Accepted
        with patch.object(TokenDialog,'exec',token_exec):record=select_session(self.manager)
        self.assertEqual(record['username'],'用户1')
        self.assertFalse(self.manager.requires_pin(record))
        settings=Settings(self.manager.profile_root(record))
        self.assertEqual(settings.secret('github_token'),'fake-new-token')
        self.assertFalse((settings.root/'notes.db').exists())
    def test_settings_enable_and_change_password_with_username_and_original_pin(self):
        record=self.manager.register('settings-user')
        root=self.manager.profile_root(record);settings=Settings(root)
        settings.update(github_login=record['login'],repo=record['login']+'/ai-notes')
        window=MainWindow(Store(root),settings)
        window.account_manager=self.manager;window.account_record=record
        dialog=SettingsDialog(window)
        dialog.account_username.setText('我的工作账号')
        dialog.new_pin.setText('012345');dialog.repeat_pin.setText('012345')
        dialog.save()
        self.assertTrue(self.manager.verify(record,'012345'))
        self.assertEqual(self.manager.load_local_lock(record)['username'],'我的工作账号')
        dialog=SettingsDialog(window)
        dialog.new_pin.setText('111111');dialog.repeat_pin.setText('111111');dialog.old_pin.setText('000000')
        with patch('shiye.ui_settings.error') as error:
            dialog.save();error.assert_called_once()
        self.assertTrue(self.manager.verify(record,'012345'))
        dialog.old_pin.setText('012345');dialog.save()
        self.assertTrue(self.manager.verify(record,'111111'))
        window.dirty=False;window.close();window.deleteLater();QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
    def test_settings_profile_token_is_readonly_and_switch_does_not_rebind_open_db(self):
        record=self.manager.register('isolated')
        root=self.manager.profile_root(record);settings=Settings(root)
        settings.update(repo='isolated/ai-notes',github_login='isolated')
        window=MainWindow(Store(root),settings);window.account_manager=self.manager;window.account_record=record
        dialog=SettingsDialog(window)
        self.assertTrue(dialog.token.isReadOnly())
        with patch.object(window,'switch_account') as switch:
            dialog.login();switch.assert_called_once()
        self.assertEqual(settings.get('repo'),'isolated/ai-notes')
        window.dirty=False;window.close();window.deleteLater();QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)


if __name__=='__main__':unittest.main()
