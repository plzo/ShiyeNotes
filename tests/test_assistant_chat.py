"""Real, displayed Qt assistant tests; isolated notes and mocked AI only."""
from copy import deepcopy
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QEvent, QTimer, Qt
from PySide6.QtGui import QInputMethodEvent, QKeyEvent, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QWidget

from shiye.store import Store
from shiye.ui_assistant import AssistantDialog
from shiye.ui_common import Jobs, preview_changes
from shiye.ui_diff import (ChangesDialog, DIFF_CHARS, PAGE_CHARS, FieldComparison,
                           check_expected, diff_ranges, source_pages)

ROOT = Path(__file__).resolve().parents[1]


class QueuedJobs:
    """Run the exact submitted closures later, without a network or event race."""
    def __init__(self):
        self.tasks = []

    def submit(self, function, done, failed):
        self.tasks.append((function, done, failed))

    def complete(self):
        function, done, failed = self.tasks.pop(0)
        try:
            result = function()
        except Exception as exc:
            failed(str(exc))
        else:
            done(result)


class AssistantChatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        artifacts = ROOT / ".agent-artifacts"
        artifacts.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=artifacts)
        self.store = Store(Path(self.temp.name))
        self.note = self.store.save("允许的笔记", "完整正文" + "深处正文" * 120, "原分类", ["原标签"])
        self.hidden = self.store.save("未选笔记", "不可访问正文")
        self.main = QWidget()
        self.main.store = self.store
        self.main.current = self.note
        self.main.dirty = False
        self.main.guard = Mock(return_value=True)
        self.main.reload = Mock()
        self.main.load_current = Mock()
        self.main.jobs = QueuedJobs()
        self.client = Mock()
        self.client.organize.return_value = {"reply": "AI答复", "changes": []}
        self.main.ai_client = Mock(return_value=self.client)
        self.dialog = AssistantDialog(self.main)
        self.main.show()
        self.dialog.show()
        self.dialog.input.setFocus()
        QTest.qWait(15)
        self.previews = []

    def tearDown(self):
        for dialog in self.previews:
            dialog.reject()
            dialog.deleteLater()
        self.dialog.pending = False
        self.dialog.close()
        self.dialog.deleteLater()
        self.main.close()
        self.main.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        from tests.fs_helpers import cleanup_temporary
        cleanup_temporary(self.temp)

    def ask(self, message="用户要求"):
        self.dialog.input.setPlainText(message)
        self.dialog.ask()

    def change(self, **fields):
        return {"action": "update", "id": self.note["id"], "expected": self.note["updated_at"], **fields}

    def preview(self, changes):
        dialog = ChangesDialog(self.dialog, changes, self.store)
        self.previews.append(dialog)
        dialog.show()
        QTest.qWait(10)
        return dialog

    def test_enter_sends_once_and_pending_blocks_every_entry(self):
        self.dialog.input.setPlainText("按Enter发送")
        QTest.keyClick(self.dialog.input, Qt.Key.Key_Return)
        self.assertTrue(self.dialog.pending)
        self.assertEqual(len(self.main.jobs.tasks), 1)
        self.dialog.input.setPlainText("尚未发送的新稿")
        QTest.keyClick(self.dialog.input, Qt.Key.Key_Enter)
        self.dialog.ask()
        self.dialog.send.click()
        self.dialog.toggle_all()
        self.assertEqual(len(self.main.jobs.tasks), 1)
        self.assertEqual(self.dialog.input.toPlainText(), "尚未发送的新稿")
        self.assertFalse(self.dialog.notes.isEnabled())
        self.assertFalse(self.dialog.all_button.isEnabled())
        self.main.jobs.complete()
        self.assertTrue(self.dialog.send.isEnabled())

    def test_shift_enter_inserts_newline_without_sending(self):
        self.dialog.input.setPlainText("第一行")
        self.dialog.input.moveCursor(QTextCursor.MoveOperation.End)
        QTest.keyClick(self.dialog.input, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
        self.dialog.input.insertPlainText("第二行")
        self.assertEqual(self.dialog.input.toPlainText(), "第一行\n第二行")
        self.assertFalse(self.main.jobs.tasks)
        QTest.keyClick(self.dialog.input, Qt.Key.Key_Return)
        self.main.jobs.complete()
        self.assertEqual(self.client.organize.call_args.args[0], "第一行\n第二行")

    def test_ime_candidate_enter_does_not_send_but_next_enter_does(self):
        QApplication.sendEvent(self.dialog.input, QInputMethodEvent("zhong", []))
        QTest.keyClick(self.dialog.input, Qt.Key.Key_Return)
        self.assertFalse(self.main.jobs.tasks)
        commit = QInputMethodEvent()
        commit.setCommitString("中文")
        QApplication.sendEvent(self.dialog.input, commit)
        self.app.processEvents()
        QTest.keyClick(self.dialog.input, Qt.Key.Key_Return)
        self.assertFalse(self.main.jobs.tasks)
        self.assertEqual(self.dialog.input.toPlainText(), "中文")
        self.app.processEvents()
        QTest.keyClick(self.dialog.input, Qt.Key.Key_Return)
        self.assertEqual(len(self.main.jobs.tasks), 1)
        self.main.jobs.complete()

    def test_ime_mouse_commit_guard_expires_without_losing_later_enter(self):
        commit = QInputMethodEvent()
        commit.setCommitString("鼠标候选确认")
        QApplication.sendEvent(self.dialog.input, commit)
        QTest.qWait(140)
        QTest.keyClick(self.dialog.input, Qt.Key.Key_Return)
        self.assertEqual(len(self.main.jobs.tasks), 1)
        self.main.jobs.complete()

    def test_auto_repeat_enter_does_not_send(self):
        self.dialog.input.setPlainText("长按回车")
        event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier, "\r", True, 1)
        QApplication.sendEvent(self.dialog.input, event)
        self.assertFalse(self.main.jobs.tasks)

    def test_two_complete_rounds_append_at_end_and_html_remains_literal(self):
        first = " 第一轮问题\n<script>alert(1)</script>\n<img src='file:///C:/private.png'> "
        answer = "<script>答复</script>\n![图](https://example.invalid/image)\n末尾"
        self.client.organize.return_value = {"reply": answer, "changes": []}
        self.ask(first)
        self.dialog.output.moveCursor(QTextCursor.MoveOperation.Start)
        self.main.jobs.complete()
        self.dialog.output.selectAll()
        second = "第二轮完整问题\n最后一行"
        self.ask(second)
        self.main.jobs.complete()
        text = self.dialog.output.toPlainText()
        self.assertIn(first, text)
        self.assertIn(second, text)
        self.assertEqual(text.count(answer), 2)
        self.assertLess(text.index(first), text.index(answer))
        self.assertLess(text.index(answer), text.index(second))
        self.assertEqual([x["content"] for x in self.dialog.history], [first, answer, second, answer])
        block = self.dialog.output.document().begin()
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                fragment = it.fragment()
                if fragment.isValid():
                    self.assertFalse(fragment.charFormat().isImageFormat())
                    self.assertFalse(fragment.charFormat().isAnchor())
                it += 1
            block = block.next()
        self.assertFalse(self.dialog.output.openLinks())
        self.assertFalse(self.dialog.output.openExternalLinks())

    def test_failure_keeps_user_and_previous_round_with_visible_safe_error(self):
        self.ask("前轮问题")
        self.main.jobs.complete()
        self.client.organize.side_effect = ValueError("失败<script>不执行</script>")
        self.ask("失败轮完整问题")
        self.main.jobs.complete()
        text = self.dialog.output.toPlainText()
        for value in ("前轮问题", "AI答复", "失败轮完整问题", "失败<script>不执行</script>"):
            self.assertIn(value, text)
        self.assertEqual(self.dialog.history[-1], {"role": "user", "content": "失败轮完整问题"})
        self.assertFalse(self.dialog.pending)
        self.assertFalse(self.dialog.apply_button.isEnabled())

    def test_configuration_error_also_keeps_question(self):
        self.main.ai_client.side_effect = ValueError("请先配置API")
        self.ask("不可丢失的问题")
        self.assertIn("不可丢失的问题", self.dialog.output.toPlainText())
        self.assertIn("请先配置API", self.dialog.output.toPlainText())
        self.assertFalse(self.dialog.pending)

    def test_worker_gets_detached_history_and_full_selected_notes_only(self):
        self.ask("第一轮")
        self.main.jobs.complete()
        original_history = deepcopy(self.dialog.history)
        self.ask("第二轮")
        self.dialog.history[0]["content"] = "UI后续变动"
        self.dialog.history.append({"role": "user", "content": "后来才加入"})
        self.main.jobs.complete()
        message, notes, history = self.client.organize.call_args.args
        self.assertEqual(message, "第二轮")
        self.assertEqual(history, original_history)
        self.assertEqual([n["id"] for n in notes], [self.note["id"]])
        self.assertEqual(notes[0]["body"], self.note["body"])
        self.assertGreater(len(notes[0]["body"]), 400)

    def test_scope_change_clears_conversation_plan_and_visible_output(self):
        self.client.organize.return_value = {"reply": "旧范围答复", "changes": [self.change(category="新类")]}
        self.ask("旧范围问题")
        self.main.jobs.complete()
        self.assertTrue(self.dialog.plan)
        item = next(self.dialog.notes.item(i) for i in range(self.dialog.notes.count())
                    if self.dialog.notes.item(i).data(0, Qt.ItemDataRole.UserRole) == self.hidden["id"])
        item.setCheckState(0, Qt.CheckState.Checked)
        self.assertEqual(self.dialog.history, [])
        self.assertEqual(self.dialog.plan, [])
        self.assertNotIn("旧范围问题", self.dialog.output.toPlainText())
        self.assertFalse(self.dialog.apply_button.isEnabled())

    def test_result_from_outdated_scope_is_discarded_even_if_selection_returns(self):
        self.client.organize.return_value = {"reply": "过期范围答复", "changes": [self.change(category="旧方案")]}
        self.ask("旧范围请求")
        item = next(self.dialog.notes.item(i) for i in range(self.dialog.notes.count())
                    if self.dialog.notes.item(i).data(0, Qt.ItemDataRole.UserRole) == self.hidden["id"])
        # Disabled controls protect actual user input; programmatic changes also
        # invalidate the generation, including A -> B -> A.
        item.setCheckState(0, Qt.CheckState.Checked)
        item.setCheckState(0, Qt.CheckState.Unchecked)
        self.main.jobs.complete()
        self.assertFalse(self.dialog.pending)
        self.assertEqual(self.dialog.history, [])
        self.assertEqual(self.dialog.plan, [])
        self.assertNotIn("过期范围答复", self.dialog.output.toPlainText())

    def test_dialog_close_is_blocked_while_request_pending(self):
        self.ask()
        self.dialog.reject()
        self.dialog.close()
        self.assertTrue(self.dialog.isVisible())
        self.main.jobs.complete()
        self.dialog.close()
        self.assertFalse(self.dialog.isVisible())

    def test_unselected_update_and_delete_results_are_rejected(self):
        for change in ({"action": "delete", "id": self.note["id"]},
                       {"action": "update", "id": self.hidden["id"], "expected": self.hidden["updated_at"]}):
            self.client.organize.return_value = {"reply": "不能应用", "changes": [change]}
            self.ask()
            self.main.jobs.complete()
            self.assertEqual(self.dialog.plan, [])
            self.assertIn("不允许的操作", self.dialog.output.toPlainText())

    def test_real_jobs_runs_ai_off_main_thread_and_returns_on_gui_thread(self):
        self.main.jobs = Jobs(self.main)
        threads = []
        def organize(message, notes, history):
            threads.append(threading.get_ident())
            return {"reply": "后台完成", "changes": []}
        self.client.organize.side_effect = organize
        self.ask()
        deadline = time.monotonic() + 5
        while self.dialog.pending and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertFalse(self.dialog.pending)
        self.assertNotEqual(threads, [threading.get_ident()])
        self.assertEqual(len(threads), 1)
        self.assertIn("后台完成", self.dialog.output.toPlainText())

    def test_apply_cancel_has_no_write_and_guard_rejects_before_preview(self):
        self.dialog.plan = [self.change(body="拟改正文")]
        with patch("shiye.ui_assistant.preview_changes", return_value=False) as preview:
            self.dialog.apply()
            preview.assert_called_once()
        self.assertEqual(self.store.get(self.note["id"])["body"], self.note["body"])
        self.assertFalse(self.main.jobs.tasks)
        self.main.guard.return_value = False
        with patch("shiye.ui_assistant.preview_changes") as preview:
            self.dialog.apply()
            preview.assert_not_called()
        self.main.guard.assert_called_with(auto_ai=False)

    def test_confirmed_plan_applies_asynchronously_with_original_expected(self):
        self.dialog.plan = [self.change(body="确认后的完整正文")]
        with patch("shiye.ui_assistant.preview_changes", return_value=True):
            self.dialog.apply()
        self.assertTrue(self.dialog.pending)
        self.assertEqual(self.store.get(self.note["id"])["body"], self.note["body"])
        self.main.jobs.complete()
        self.assertEqual(self.store.get(self.note["id"])["body"], "确认后的完整正文")
        self.assertFalse(self.dialog.pending)
        self.assertEqual(self.dialog.plan, [])
        self.assertIn("备份", self.dialog.status.text())
        self.assertIn("保存版本", self.dialog.status.text())
        self.assertNotIn("历史", self.dialog.status.text())

    def test_expected_stays_bound_when_note_changes_during_preview_or_commit(self):
        self.dialog.plan = [self.change(body="不应覆盖")]
        def preview(*_):
            self.store.save("同步带来新标题", "外部更新", note_id=self.note["id"], expected=self.note["updated_at"])
            return True
        with patch("shiye.ui_assistant.preview_changes", side_effect=preview):
            self.dialog.apply()
        with patch("shiye.ui_assistant.error") as error:
            self.main.jobs.complete()
            error.assert_called_once()
        self.assertEqual(self.store.get(self.note["id"])["body"], "外部更新")
        self.assertTrue(self.dialog.plan)
        self.assertFalse(self.dialog.pending)

    def test_async_apply_completion_never_loads_over_a_new_dirty_draft(self):
        self.dialog.plan = [self.change(category="改分类")]
        with patch("shiye.ui_assistant.preview_changes", return_value=True):
            self.dialog.apply()
        self.main.dirty = True
        self.main.jobs.complete()
        self.main.reload.assert_called_once()
        self.main.load_current.assert_not_called()

    def test_preview_all_fields_new_note_and_plain_source(self):
        dialog = self.preview([self.change(title="变更标题", body="<script>源码</script>\n新增", category="新类", tags=["甲", "乙"]),
                               {"action": "create", "title": "总结", "body": "新笔记全文", "tags": ["新标签"]}])
        self.assertEqual(len(dialog._items), 2)
        self.assertEqual(dialog.fields.count(), 4)
        for field in ("title", "body", "category", "tags"):
            dialog.fields.setCurrentIndex(dialog.fields.findData(field))
            self.assertTrue(dialog.original_preview.isReadOnly())
            self.assertFalse(dialog.editor.isReadOnly())
            self.assertTrue(dialog.editor.extraSelections())
        dialog.fields.setCurrentIndex(dialog.fields.findData("body"))
        self.assertEqual(dialog.editor.toPlainText(), "<script>源码</script>\n新增")
        dialog.operations.setCurrentItem(dialog._items[1])
        self.assertEqual(dialog.original_preview.toPlainText(), "")
        self.assertEqual(dialog.editor.toPlainText(), "新笔记全文")
        dialog.fields.setCurrentIndex(dialog.fields.findData("category"))
        self.assertEqual(dialog.editor.toPlainText(), "未分类")
        self.assertEqual(self.store.get(self.note["id"])["title"], self.note["title"])

    def test_preview_stale_before_open_and_before_accept(self):
        change = self.change(category="新类")
        dialog = self.preview([change])
        self.store.save("外部新标题", "外部新正文", note_id=self.note["id"], expected=self.note["updated_at"])
        with self.assertRaisesRegex(ValueError, "过期"):
            check_expected([change], self.store)
        with patch("shiye.ui_diff.error") as error:
            dialog.accept()
            error.assert_called_once()
        self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertTrue(dialog.isVisible())

    def test_preview_helper_returns_cancel_and_accept_without_writing(self):
        with patch.object(ChangesDialog, "exec", return_value=QDialog.DialogCode.Rejected):
            self.assertFalse(preview_changes(self.dialog, [self.change(title="新标题")], self.store))
        with patch.object(ChangesDialog, "exec", return_value=QDialog.DialogCode.Accepted):
            self.assertTrue(preview_changes(self.dialog, [self.change(title="新标题")], self.store))
        self.assertEqual(self.store.get(self.note["id"])["title"], self.note["title"])

    def test_actual_modal_preview_confirm_and_cancel_only_return_decisions(self):
        def finish(accept):
            modal = QApplication.activeModalWidget()
            if isinstance(modal, ChangesDialog):
                modal.accept() if accept else modal.reject()
        QTimer.singleShot(10, lambda: finish(False))
        self.assertFalse(preview_changes(self.dialog, [self.change(title="取消的新标题")], self.store))
        QTimer.singleShot(10, lambda: finish(True))
        self.assertTrue(preview_changes(self.dialog, [self.change(title="确认的新标题")], self.store))
        self.assertEqual(self.store.get(self.note["id"])["title"], self.note["title"])

    def test_long_half_million_line_has_bounded_lossless_pages_and_no_diff(self):
        before = "原" * 499990 + "原文末尾"
        after = "新" * 499990 + "新文末尾"
        with patch("shiye.ui_diff.SequenceMatcher", side_effect=AssertionError("must not diff huge source")):
            comparison = FieldComparison.build(before, after)
            self.assertTrue(comparison.coarse)
            self.assertEqual("".join(before[a:b] for a, b in comparison.left_pages), before)
            self.assertEqual("".join(after[a:b] for a, b in comparison.right_pages), after)
            self.assertTrue(all(b - a <= PAGE_CHARS for a, b in comparison.left_pages))
            self.store.save(self.note["title"], before, note_id=self.note["id"], expected=self.note["updated_at"])
            current = self.store.get(self.note["id"])
            dialog = self.preview([{**self.change(body=after), "expected": current["updated_at"]}])
            self.assertEqual(dialog.editor.toPlainText(), after)
            self.assertEqual(dialog.editor.document().characterCount(), len(after) + 1)
            self.assertFalse(dialog.editor.isReadOnly())
            self.assertIn("整体变更", dialog.mode.text())
            self.assertIn("新文末尾", dialog.editor.toPlainText())

    def test_repetitive_diff_budget_and_pagination_preserve_every_character(self):
        before = "重复\n" * 350
        after = "重复\n" * 349 + "改\n"
        with patch("shiye.ui_diff.SequenceMatcher", side_effect=AssertionError("line budget must fall back")):
            self.assertTrue(diff_ranges(before, after)[2])
        self.assertLess(len(before) + len(after), DIFF_CHARS)
        text = "\r\n" * 121 + "😀" * 6001 + "结束\n"
        pages = source_pages(text)
        self.assertEqual("".join(text[a:b] for a, b in pages), text)
        self.assertTrue(all(b - a <= PAGE_CHARS for a, b in pages))
        removed, added, coarse = diff_ranges("共同\n旧行\n末行", "共同\n新行\n末行")
        self.assertEqual(removed, [(3, 6)])
        self.assertEqual(added, [(3, 6)])
        self.assertFalse(coarse)

    def test_unicode_and_crlf_diff_highlights_use_qt_positions(self):
        before = "共同😀\r\n旧😀\r\n末行"
        self.store.save(self.note["title"], before, note_id=self.note["id"], expected=self.note["updated_at"])
        current = self.store.get(self.note["id"])
        dialog = self.preview([{**self.change(body="共同😀\r\n新😀\r\n末行"), "expected": current["updated_at"]}])
        self.assertEqual(dialog.original_preview.toPlainText(), "旧😀\n")
        selections = dialog.editor.extraSelections()
        self.assertEqual(selections[0].cursor.selectedText(), "新😀 ")

    def test_preview_complete_scrollable_source_and_original_segment(self):
        body = "\n".join(f"第{i}行 😀 " + "长行" * 90 for i in range(80))
        self.store.save(self.note["title"], body, note_id=self.note["id"], expected=self.note["updated_at"])
        current = self.store.get(self.note["id"])
        dialog = self.preview([{**self.change(body=body.replace("😀", "😁")), "expected": current["updated_at"]}])
        self.assertGreater(dialog.editor.verticalScrollBar().maximum(), 0)
        self.assertEqual(dialog.editor.toPlainText(), body.replace("😀", "😁"))
        dialog.editor.verticalScrollBar().setValue(dialog.editor.verticalScrollBar().maximum())
        self.assertIn("第79行", dialog.editor.toPlainText())
        self.assertTrue(dialog.editor.extraSelections())
        self.assertIn("😀", dialog.original_preview.toPlainText())
        self.assertNotIn("😀", dialog.editor.toPlainText())


if __name__ == "__main__":
    unittest.main()
