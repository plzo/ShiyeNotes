"""Fast scheduling and close-during-sync UI regressions; never use external services."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QCloseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from shiye.config import Settings
from shiye.store import Store
from shiye.ui_common import Jobs
from shiye.ui_main import MainWindow

ROOT = Path(__file__).resolve().parents[1]


class FakeSync:
    def __init__(self):
        self.pending = False
        self.checks = 0
        self.calls = 0
        self.started = threading.Event()
        self.release = threading.Event()
        self.cancelled = threading.Event()
    def has_pending_changes(self):
        self.checks += 1
        return self.pending
    def reset_cancel(self): self.cancelled.clear()
    def cancel(self): self.cancelled.set()
    def run(self, resolution=None, *, background=False):
        self.calls += 1
        self.started.set()
        self.release.wait(10)
        return {'status': 'cancelled' if self.cancelled.is_set() else 'success', 'message': '模拟同步完成'}


class UISyncLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.app = QApplication.instance() or QApplication([])
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / '.agent-artifacts')
        self.root = Path(self.temp.name)
        self.settings = Settings(self.root)
        self.w = MainWindow(Store(self.root), self.settings)
        self.settings.update(repo='tester/ai-notes')
        self.sync = FakeSync()
        self.w.sync_service = self.sync
        self.w.show()
        QTest.qWait(20)
    def tearDown(self):
        self.sync.release.set()
        self.w.dirty = False
        self.w.close()
        self.w.body.render_timer.stop()
        self.w.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        self.temp.cleanup()
    def wait_started(self):
        deadline = time.monotonic() + 2
        while not self.sync.started.is_set() and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(self.sync.started.is_set())
    def test_repeated_unchanged_ticks_never_queue_or_disable_ui(self):
        for _ in range(100): self.w.start_sync(automatic=True)
        self.assertEqual(self.sync.checks, 100)
        self.assertEqual(self.sync.calls, 0)
        self.assertFalse(self.w.jobs.busy)
        self.assertFalse(self.w.sync_busy)
        self.assertTrue(self.w.centralWidget().isEnabled())
        self.assertEqual(self.w.sync_status.text(), '本地优先 · 离线可用')
    def test_change_triggers_timer_but_startup_and_manual_always_check_remote(self):
        self.sync.pending = True
        self.assertTrue(self.w.start_sync(automatic=True))
        self.wait_started()
        self.assertTrue(self.w.sync_busy)
        self.sync.release.set()
        deadline = time.monotonic() + 2
        while self.w.jobs.busy and time.monotonic() < deadline: QTest.qWait(10)
        self.sync.pending = False
        self.sync.started.clear()
        self.assertTrue(self.w.start_sync())
        self.wait_started()
        deadline = time.monotonic() + 2
        while self.w.jobs.busy and time.monotonic() < deadline: QTest.qWait(10)
        self.w.startup_sync_pending = True
        self.w.startup_sync()
        self.assertFalse(self.w.startup_sync_pending)
    def test_close_network_wait_is_immediate_and_late_completion_is_ignored(self):
        self.sync.pending = True
        self.w.start_sync(automatic=True)
        self.wait_started()
        event = QCloseEvent()
        before = time.perf_counter()
        with patch('shiye.ui_main.error') as warning:
            self.w.closeEvent(event)
            warning.assert_not_called()
        self.assertLess(time.perf_counter() - before, .25)
        self.assertTrue(event.isAccepted())
        self.assertTrue(self.sync.cancelled.is_set())
        self.assertFalse(self.w.timer.isActive())
        self.assertFalse(self.w.jobs.busy)
        previous = self.w.sync_status.text()
        self.sync.release.set()
        QTest.qWait(100)
        self.assertEqual(self.w.sync_status.text(), previous)
    def test_edit_pin_delete_restore_and_search_stay_enabled_during_network(self):
        first = self.w.store.save('原笔记', '原正文')
        self.w.current = first
        self.w.load_current()
        self.w.reload()
        self.sync.pending = True
        self.w.start_sync(automatic=True)
        self.wait_started()
        self.assertTrue(self.w.title.isEnabled())
        self.w.body.insertPlainText('同步时改动')
        self.w.save_note()
        self.w.current = self.w.store.get(first['id'])
        self.w.load_current()
        with patch('shiye.ui_main.confirm', return_value=True):
            self.w.toggle_pin()
        self.assertEqual(self.w.store.get(first['id'])['pinned'], 1)
        self.w.query.setText('同步时改动')
        self.w.keyword_refresh()
        self.assertEqual(self.w.list_widget.count(), 1)
        with patch('shiye.ui_main.confirm', return_value=True):
            self.w.delete_note()
        self.assertEqual(self.w.store.get(first['id'])['deleted'], 1)
        self.w.set_trash(True)
        self.w.current = self.w.store.get(first['id'])
        self.w.load_current()
        with patch('shiye.ui_main.confirm', return_value=True):
            self.w.delete_note()
        self.assertEqual(self.w.store.get(first['id'])['deleted'], 0)

    def test_sync_completion_preserves_unsaved_editor_and_does_not_reload_noop(self):
        self.sync.pending = True
        self.w.body.insertPlainText('新草稿不能被清空')
        self.w.start_sync(automatic=True)
        self.wait_started()
        with patch.object(self.w, 'load_current', side_effect=AssertionError('No editor reload on noop')):
            self.sync.release.set()
            deadline = time.monotonic() + 2
            while self.w.jobs.busy and time.monotonic() < deadline: QTest.qWait(10)
        self.assertEqual(self.w.body.toPlainText(), '新草稿不能被清空')
        self.assertTrue(self.w.dirty)

    def test_dirty_draft_is_preserved_during_automatic_background_sync(self):
        self.sync.pending = True
        self.w.body.insertPlainText('尚未保存')
        self.assertTrue(self.w.start_sync(automatic=True))
        self.wait_started()
        self.assertTrue(self.w.centralWidget().isEnabled())
        self.assertEqual(self.w.body.toPlainText(), '尚未保存')
        self.w.title.setText('同步中保存')
        self.assertTrue(self.w.save_note())
        self.assertEqual(self.w.store.list()[0]['body'], '尚未保存')


class DaemonExitTests(unittest.TestCase):
    def test_real_gui_process_exits_while_sync_network_is_blocked(self):
        with tempfile.TemporaryDirectory(dir=ROOT / '.agent-artifacts') as temp:
            code = r'''
import sys, threading, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from shiye.config import Settings
from shiye.store import Store
from shiye.ui_main import MainWindow
root=Path(sys.argv[2]); app=QApplication([])
settings=Settings(root); window=MainWindow(Store(root),settings)
settings.update(repo='tester/ai-notes')
class BlockedSync:
    def reset_cancel(self): pass
    def cancel(self): (root/'cancelled').write_text('yes')
    def has_pending_changes(self): return True
    def run(self, resolution=None, *, background=False):
        (root/'started').write_text('yes')
        threading.Event().wait(40)
        return {'status':'success','message':'should never finish before exit'}
window.sync_service=BlockedSync(); window.show()
QTimer.singleShot(50, lambda: window.start_sync(automatic=True))
def close_me():
    (root/'close-request').write_text(str(time.perf_counter()))
    window.close()
QTimer.singleShot(250, close_me)
QTimer.singleShot(5000, lambda: sys.exit(7))
code=app.exec()
(root/'exit-delay').write_text(str(time.perf_counter()-float((root/'close-request').read_text())))
raise SystemExit(code)
'''
            start = time.perf_counter()
            result = subprocess.run([sys.executable, '-I', '-B', '-c', code, str(ROOT), temp], capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
            self.assertTrue((Path(temp) / 'started').exists())
            self.assertTrue((Path(temp) / 'cancelled').exists())
            self.assertLess(float((Path(temp) / 'exit-delay').read_text()), 5)


if __name__ == '__main__': unittest.main()
