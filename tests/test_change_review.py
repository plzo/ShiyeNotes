"""Displayed plaintext review tests. Every database is isolated; no AI/network calls."""
from copy import deepcopy
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, QTimer, Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QPlainTextEdit

from shiye.store import Store
from shiye.ui_common import preview_changes
from shiye.ui_diff import ChangesDialog, OffsetMap, change_hunks, check_expected
from tests.fs_helpers import cleanup_temporary

ROOT = Path(__file__).resolve().parents[1]


class ChangeReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        artifacts = ROOT / ".agent-artifacts"
        artifacts.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=artifacts)
        self.store = Store(Path(self.temp.name))
        self.note = self.store.save("原标题", "开头😀\n旧甲\n共同一\n共同二\n旧乙\n尾部\n", "原分类", ["旧标签"])
        self.dialogs = []

    def tearDown(self):
        for dialog in self.dialogs:
            dialog.reject()
            dialog.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        cleanup_temporary(self.temp)

    def change(self, **fields):
        return {"action": "update", "id": self.note["id"], "expected": self.note["updated_at"], **fields}

    def show_review(self, changes=None):
        changes = changes if changes is not None else [self.change(body=self.note["body"].replace("旧", "新"))]
        dialog = ChangesDialog(None, changes, self.store)
        self.dialogs.append(dialog)
        dialog.show()
        QTest.qWait(10)
        return dialog

    def replace(self, dialog, old, replacement):
        cursor = dialog.editor.document().find(old)
        self.assertFalse(cursor.isNull())
        cursor.insertText(replacement)
        dialog.refresh_diff()

    def test_complete_plaintext_and_immutable_baseline(self):
        body = "<script>not executed</script>\n![远程图片](https://example.invalid/a.png)\n新正文"
        changes = [self.change(body=body)]
        original_input = deepcopy(changes)
        dialog = self.show_review(changes)
        self.assertEqual(dialog.editor.toPlainText(), body)
        self.assertFalse(dialog.editor.isReadOnly())
        self.assertEqual(dialog.editor.lineWrapMode(), QPlainTextEdit.LineWrapMode.NoWrap)
        self.assertEqual(len([edit for edit in dialog.findChildren(QPlainTextEdit) if edit.isVisible()]), 2)
        self.assertEqual(dialog.original_view.toPlainText(), self.note['body'])
        self.assertTrue(dialog.original_view.isReadOnly())
        self.assertTrue(dialog.original_view.isReadOnly())
        with self.assertRaises(TypeError):
            dialog.originals[0]["body"] = "非法改稿"
        with self.assertRaises(TypeError):
            dialog.changes[0]["expected"] = "非法升级版本"
        changes[0]["body"] = "外部修改不能改变对话框"
        self.assertEqual(dialog.reviewed_changes()[0]["body"], body)
        self.assertEqual(dialog.originals[0]["body"], self.note["body"])
        self.assertEqual(original_input[0]["expected"], dialog.reviewed_changes()[0]["expected"])
        self.assertEqual(self.store.get(self.note["id"]), self.note)
        block = dialog.editor.document().begin()
        while block.isValid():
            iterator = block.begin()
            while not iterator.atEnd():
                self.assertFalse(iterator.fragment().charFormat().isImageFormat())
                self.assertFalse(iterator.fragment().charFormat().isAnchor())
                iterator += 1
            block = block.next()

    def test_two_full_panes_sync_vertical_horizontal_and_keep_manual_draft(self):
        before = '\n'.join(f'{index}: ' + '横向内容'*45 for index in range(200))
        note = self.store.save('双栏', before)
        after = before.replace('100: ', '改动100: ')
        dialog = self.show_review([{'action':'update','id':note['id'],'expected':note['updated_at'],'body':after}])
        self.assertEqual(dialog.original_view.toPlainText(), before)
        self.assertEqual(dialog.editor.toPlainText(), after)
        for source, target in ((dialog.original_view,dialog.editor),(dialog.editor,dialog.original_view)):
            for scrollbar, other in ((source.verticalScrollBar(),target.verticalScrollBar()),
                                     (source.horizontalScrollBar(),target.horizontalScrollBar())):
                self.assertGreater(scrollbar.maximum(), 0)
                scrollbar.setValue(scrollbar.maximum()//2)
                self.assertAlmostEqual(scrollbar.value()/scrollbar.maximum(),other.value()/other.maximum(),delta=.03)
        dialog.editor.insertPlainText('用户手改')
        dialog.refresh_diff()
        self.assertEqual(dialog.original_view.toPlainText(),before)
        self.assertIn('用户手改',dialog.reviewed_changes()[0]['body'])
        self.assertTrue(dialog.original_view.extraSelections())

    def test_hunk_navigation_and_independent_undo_replacement(self):
        dialog = self.show_review()
        self.assertEqual(len(dialog.active.hunks), 2)
        self.assertEqual(dialog.current_original_text, "旧甲\n")
        dialog.next.click()
        self.assertEqual(dialog.current_original_text, "旧乙\n")
        self.assertGreater(dialog.editor.textCursor().position(), 0)
        dialog.undo_hunk.click()
        self.assertIn("新甲", dialog.editor.toPlainText())
        self.assertIn("旧乙", dialog.editor.toPlainText())
        self.assertEqual(len(dialog.active.hunks), 1)
        dialog.undo_hunk.click()
        self.assertEqual(dialog.editor.toPlainText(), self.note["body"])
        self.assertEqual(dialog.reviewed_changes(), [])

    def test_alt_arrows_navigate_without_altering_text(self):
        dialog = self.show_review()
        dialog.editor.setFocus()
        QTest.keyClick(dialog.editor, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
        self.assertEqual(dialog.active.hunk_index, 1)
        QTest.keyClick(dialog.editor, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
        self.assertEqual(dialog.active.hunk_index, 0)
        self.assertEqual(dialog.editor.toPlainText(), self.note["body"].replace("旧", "新"))

    def test_removed_only_marker_and_undo_does_not_mix_old_into_body(self):
        after = self.note["body"].replace("旧甲\n", "")
        dialog = self.show_review([self.change(body=after)])
        self.assertEqual(dialog.editor.toPlainText(), after)
        self.assertNotIn("旧甲", dialog.editor.toPlainText())
        self.assertEqual(dialog.current_original_text, "旧甲\n")
        hunk = dialog.active.hunks[0]
        self.assertEqual(hunk.after_start, hunk.after_end)
        self.assertIn("删除位置", dialog.hunk_label.text())
        self.assertTrue(dialog.editor.extraSelections())
        dialog.revert_hunk()
        self.assertEqual(dialog.editor.toPlainText(), self.note["body"])
        self.assertEqual(dialog.reviewed_changes(), [])

    def test_insert_only_hunk_undo_and_native_undo_are_preserved(self):
        after = self.note["body"].replace("共同一\n", "共同一\n新增段😀\n")
        dialog = self.show_review([self.change(body=after)])
        self.assertEqual(dialog.current_original_text, "")
        dialog.revert_hunk()
        self.assertEqual(dialog.editor.toPlainText(), self.note["body"])
        dialog.editor.undo()
        dialog.refresh_diff()
        self.assertEqual(dialog.editor.toPlainText(), after)

    def test_manual_input_near_hunk_is_never_overwritten(self):
        dialog = self.show_review()
        self.replace(dialog, "新甲", "手写甲")
        self.assertFalse(dialog.undo_hunk.isEnabled())
        self.assertIn("手动编辑", dialog.mode.text())
        dialog.revert_hunk()
        self.assertIn("手写甲", dialog.editor.toPlainText())
        dialog.navigate(1)
        self.assertTrue(dialog.undo_hunk.isEnabled())
        dialog.revert_hunk()
        self.assertIn("手写甲", dialog.editor.toPlainText())
        self.assertIn("旧乙", dialog.editor.toPlainText())
        self.assertEqual(dialog.reviewed_changes()[0]["body"], dialog.editor.toPlainText())

    def test_manual_adjacent_line_survives_other_hunk_undo(self):
        dialog = self.show_review()
        self.replace(dialog, "共同一", "用户独立输入")
        # The touched/merged first hunk may be disabled, but distant AI changes stay undoable.
        self.assertFalse(dialog.undo_hunk.isEnabled())
        dialog.navigate(1)
        self.assertTrue(dialog.undo_hunk.isEnabled())
        dialog.revert_hunk()
        self.assertIn("用户独立输入", dialog.editor.toPlainText())
        self.assertIn("新甲", dialog.editor.toPlainText())
        self.assertIn("旧乙", dialog.editor.toPlainText())

    def test_switch_field_note_keeps_manual_edits_and_native_undo(self):
        second = self.store.save("第二篇", "第二篇原文")
        dialog = self.show_review([self.change(body="AI新正文", category="AI分类", tags=["AI标签"]),
                                   {"action": "update", "id": second["id"], "expected": second["updated_at"], "body": "二的新稿"}])
        self.replace(dialog, "AI新正文", "用户新正文")
        original_document = dialog.editor.document()
        dialog.fields.setCurrentIndex(dialog.fields.findData("category"))
        self.replace(dialog, "AI分类", "用户分类")
        dialog.operations.setCurrentItem(dialog._items[1])
        self.replace(dialog, "二的新稿", "第二手工稿")
        dialog.operations.setCurrentItem(dialog._items[0])
        self.assertIs(dialog.editor.document(), original_document)
        self.assertEqual(dialog.editor.toPlainText(), "用户新正文")
        dialog.editor.undo()
        dialog.refresh_diff()
        self.assertEqual(dialog.editor.toPlainText(), "AI新正文")
        reviewed = dialog.reviewed_changes()
        self.assertEqual(reviewed[0]["category"], "用户分类")
        self.assertEqual(reviewed[0]["tags"], ["AI标签"])
        self.assertEqual(reviewed[1]["body"], "第二手工稿")

    def test_untouched_fields_and_raw_crlf_are_preserved(self):
        after = "共同😀\r\n新正文\r\n结尾\r\n"
        dialog = self.show_review([self.change(body=after, title="AI标题", category="AI分类", tags=["甲", "乙"])])
        self.assertEqual(dialog.reviewed_changes()[0]["body"], after)
        self.replace(dialog, "新正文", "用户正文😀")
        reviewed = dialog.reviewed_changes()[0]
        self.assertEqual(reviewed["body"], "共同😀\r\n用户正文😀\r\n结尾\r\n")
        self.assertEqual(reviewed["title"], "AI标题")
        self.assertEqual(reviewed["category"], "AI分类")
        self.assertEqual(reviewed["tags"], ["甲", "乙"])

    def test_unicode_crlf_offsets_and_hunk_undo_restore_exact_raw(self):
        before = "共同😀\r\n旧😀\r\n末行"
        self.note = self.store.save("原标题", before, note_id=self.note["id"], expected=self.note["updated_at"])
        dialog = self.show_review([self.change(body="共同😀\r\n新😀\r\n末行")])
        selections = dialog.editor.extraSelections()
        self.assertEqual(selections[0].cursor.selectedText(), "新😀 ")
        self.assertEqual(OffsetMap(before).qt(len("共同😀\r\n")), 5)
        dialog.revert_hunk()
        self.assertEqual(dialog.active.current, before)
        self.assertEqual(dialog.reviewed_changes(), [])

    def test_restore_whole_note_or_exclude_create_without_invalid_empty_create(self):
        changes = [self.change(title="新标题", body="新正文", category="新类", tags=["新标签"]),
                   {"action": "create", "title": "新建", "body": "新建正文"}]
        dialog = self.show_review(changes)
        dialog.restore.click()
        reviewed = dialog.reviewed_changes()
        self.assertEqual(len(reviewed), 1)
        self.assertEqual(reviewed[0]["action"], "create")
        dialog.operations.setCurrentItem(dialog._items[1])
        dialog.restore.click()
        self.assertEqual(dialog.reviewed_changes(), [])
        self.assertEqual(dialog.editor.toPlainText(), "新建正文")
        dialog.restore.click()
        self.assertEqual(len(dialog.reviewed_changes()), 1)
        dialog.editor.selectAll()
        dialog.editor.insertPlainText("")
        dialog.fields.setCurrentIndex(dialog.fields.findData("title"))
        dialog.editor.selectAll()
        dialog.editor.insertPlainText("")
        with self.assertRaisesRegex(ValueError, "内容"):
            dialog.reviewed_changes()

    def test_grouped_tree_contains_only_changed_operations_and_collapses(self):
        folder = self.store.create_folder("项目文档")
        self.store.move_notes([self.note["id"]], folder_id=folder["id"], expected={self.note["id"]: self.note["updated_at"]})
        self.note = self.store.get(self.note["id"])
        archived = self.store.save("归档笔记", "旧内容")
        self.store.move_notes([archived["id"]], archived=True, expected={archived["id"]: archived["updated_at"]})
        archived = self.store.get(archived["id"])
        unchanged = self.store.save("无变化", "不应出现")
        with patch.object(self.store, "locations", wraps=self.store.locations) as locations:
            dialog = self.show_review([self.change(body="新内容"),
                                       {"action": "update", "id": archived["id"], "expected": archived["updated_at"], "body": "归档新内容"},
                                       {"action": "create", "title": "新文档", "body": "新文档内容"},
                                       {"action": "update", "id": unchanged["id"], "expected": unchanged["updated_at"], "body": unchanged["body"]}])
            locations.assert_called_once()
        self.assertEqual(len(dialog._items), 3)
        self.assertEqual(dialog._items[0].parent().text(0), "项目文档")
        self.assertEqual(dialog._items[1].parent().text(0), "归档")
        self.assertEqual(dialog._items[2].parent().text(0), "全部笔记")
        group = dialog._items[0].parent()
        group.setExpanded(False)
        self.assertFalse(group.isExpanded())
        group.setExpanded(True)
        self.assertTrue(group.isExpanded())

    def test_cancel_preserves_input_and_accept_mutates_only_reviewed_copy(self):
        original = [self.change(body="AI正文", category="AI分类", tags=["AI标签"])]
        changes = deepcopy(original)
        def finish(accept):
            dialog = QApplication.activeModalWidget()
            self.assertIsInstance(dialog, ChangesDialog)
            self.replace(dialog, "AI正文", "用户定稿")
            dialog.accept() if accept else dialog.reject()
        QTimer.singleShot(10, lambda: finish(False))
        self.assertFalse(preview_changes(None, changes, self.store))
        self.assertEqual(changes, original)
        QTimer.singleShot(10, lambda: finish(True))
        self.assertTrue(preview_changes(None, changes, self.store))
        self.assertEqual(changes[0]["body"], "用户定稿")
        self.assertEqual(changes[0]["category"], "AI分类")
        self.assertEqual(changes[0]["expected"], self.note["updated_at"])
        self.assertEqual(self.store.get(self.note["id"]), self.note)
        self.store.apply(changes)
        self.assertEqual(self.store.get(self.note["id"])["body"], "用户定稿")

    def test_confirm_empty_result_removes_noop_operations(self):
        changes = [self.change(body="AI正文")]
        def finish():
            dialog = QApplication.activeModalWidget()
            dialog.restore_operation()
            dialog.accept()
        QTimer.singleShot(10, finish)
        self.assertTrue(preview_changes(None, changes, self.store))
        self.assertEqual(changes, [])
        self.assertEqual(self.store.get(self.note["id"]), self.note)
        self.assertFalse(list(self.store.root.glob("backups/*")))

    def test_validation_of_fields_actions_and_current_expected(self):
        for extra in ({"action": "delete"}, {"folder_id": "unknown"}, {"deleted": 1}, {"expected": None}):
            with self.assertRaises(ValueError):
                check_expected([{**self.change(body="AI正文"), **extra}], self.store)
        dialog = self.show_review()
        for name, value in (("title", "长" * 201), ("category", "类" * 81), ("tags", "标" * 51),
                            ("tags", "\n".join(str(i) for i in range(21))), ("body", "文" * 500001)):
            dialog.fields.setCurrentIndex(dialog.fields.findData(name))
            dialog.editor.selectAll()
            dialog.editor.insertPlainText(value)
            with self.assertRaises(ValueError):
                dialog.reviewed_changes()
            dialog.editor.undo()
            dialog.refresh_diff()
        expected = dialog.changes[0]["expected"]
        self.store.save("外部改动", "外部正文", note_id=self.note["id"], expected=expected)
        with patch("shiye.ui_diff.error") as error:
            dialog.accept()
            error.assert_called_once()
        self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.changes[0]["expected"], expected)

    def test_half_million_plaintext_budget_and_common_edge_fallback(self):
        before = "开" * 240000 + "旧" * 10000 + "尾" * 250000
        after = "开" * 240000 + "新" * 10000 + "尾" * 250000
        self.note = self.store.save("长文", before, note_id=self.note["id"], expected=self.note["updated_at"])
        started = time.monotonic()
        with patch("shiye.ui_diff.SequenceMatcher", side_effect=AssertionError("unbounded diff")):
            dialog = self.show_review([self.change(body=after)])
            self.assertEqual(dialog.editor.toPlainText(), after)
            hunk = dialog.active.hunks[0]
            self.assertEqual((hunk.before_start, hunk.before_end), (240000, 250000))
            self.assertTrue(hunk.coarse)
            self.assertIn("整体变更", dialog.mode.text())
            dialog.revert_hunk()
            self.assertEqual(dialog.editor.toPlainText(), before)
            self.assertEqual(dialog.reviewed_changes(), [])
        self.assertLess(time.monotonic() - started, 15)

    def test_diff_budgets_and_keystroke_does_not_copy_full_document(self):
        with patch("shiye.ui_diff.SequenceMatcher", side_effect=AssertionError("line-product budget")):
            hunks = change_hunks("重复\n" * 350, "重复\n" * 349 + "新\n")
            self.assertTrue(hunks[0].coarse)
        dialog = self.show_review()
        with patch.object(dialog.active.document, "toPlainText", side_effect=AssertionError("copy per keystroke")), \
                patch("shiye.ui_diff.SequenceMatcher", side_effect=AssertionError("diff per keystroke")):
            dialog.editor.insertPlainText("输入")
        self.assertTrue(dialog.active.dirty)
        dialog.refresh_diff()
        self.assertIn("输入", dialog.reviewed_changes()[0]["body"])


if __name__ == "__main__":
    unittest.main()
