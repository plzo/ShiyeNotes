"""核心后端回归测试：仅用临时数据和内存中的远端/Transport，不访问网络。"""
from __future__ import annotations

import base64
from contextlib import closing
import copy
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error

from shiye.ai import AI
from shiye.config import Settings, data_directory
from shiye.network import NetworkError, Transport, normalize_base
from shiye.store import MAX_DATABASE_BYTES, StaleNoteError, Store
from shiye.sync import GitHub, Sync


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = PROJECT_ROOT / ".agent-artifacts"


def database_rows(path):
    """比较逻辑内容，不依赖 SQLite 页布局或文件时间。"""
    with closing(sqlite3.connect(path)) as db:
        return (
            db.execute("SELECT * FROM notes ORDER BY id").fetchall(),
            db.execute("SELECT * FROM history ORDER BY seq").fetchall(),
        )


class IsolatedCase(unittest.TestCase):
    def setUp(self):
        # 即使忘了注入某个模拟对象，也必须在真实连接前失败。
        guard = patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("测试禁止真实联网"))
        guard.start()
        self.addCleanup(guard.stop)
        socket_guard = patch("socket.create_connection", side_effect=AssertionError("测试禁止真实联网"))
        socket_guard.start()
        self.addCleanup(socket_guard.stop)
        ARTIFACTS.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="core-test-", dir=ARTIFACTS)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root / "local")
        self.clock = 0

    def save(self, title="原笔记", body="完整正文", **kwargs):
        self.clock += 1
        with patch("shiye.store.now", return_value=f"2026-01-01T00:00:{self.clock // 1000000:02d}.{self.clock % 1000000:06d}+00:00"):
            return self.store.save(title, body, **kwargs)

    def write_snapshot(self, data, name="snapshot.db"):
        path = self.root / name
        path.write_bytes(data)
        return path


class StoreTests(IsolatedCase):
    def test_crud_tags_trash_restore_and_history(self):
        first = self.save("  标题  ", "保留\n正文", category="  工作  ", tags=[" 会议 ", "", "会议", "计划"])
        self.assertEqual((first["title"], first["category"], first["tags"]), ("标题", "工作", ["会议", "计划"]))
        self.assertEqual(self.store.get(first["id"]), first)
        self.store.save_version(first["id"], first["updated_at"])
        second = self.save("新标题", "新正文", note_id=first["id"], expected=first["updated_at"])
        self.assertEqual(second["created_at"], first["created_at"])
        self.assertNotEqual(second["updated_at"], first["updated_at"])
        self.store.save_version(first["id"])
        self.store.delete(first["id"])
        self.assertEqual(self.store.list(), [])
        self.assertEqual([n["id"] for n in self.store.list(trash=True)], [first["id"]])
        self.store.save_version(first["id"])
        self.store.delete(first["id"], restore=True)
        self.assertEqual(self.store.list(trash=True), [])
        self.assertEqual(self.store.list()[0]["deleted"], 0)
        history = self.store.history(first["id"])
        self.assertEqual(len(history), 3)
        self.assertEqual([json.loads(h["snapshot"])["deleted"] for h in history], [1, 0, 0])
        self.assertEqual(json.loads(history[-1]["snapshot"]), first)
        self.assertEqual(json.loads(history[1]["snapshot"]), second)
        self.assertEqual([h["seq"] for h in history], sorted((h["seq"] for h in history), reverse=True))
        self.assertIsNone(self.store.get("unknown"))
        with self.assertRaises(ValueError):
            self.store.delete("unknown")

    def test_default_title_and_category_and_invalid_input_do_not_write(self):
        note = self.save(" ", "第一行\n第二行", category="  ")
        self.assertEqual((note["title"], note["category"]), ("第一行 第二行", "未分类"))
        before = self.store.digest()
        invalid = [
            {"title": " ", "body": "\n"}, {"title": "x" * 201},
            {"body": "x" * 500001}, {"category": "x" * 81},
            {"tags": ["x"] * 21}, {"tags": ["x" * 51]},
            {"title": None}, {"tags": [1]},
        ]
        for values in invalid:
            with self.subTest(values=list(values)):
                arguments = {"title": "标题", "body": "正文", **values}
                with self.assertRaises(ValueError):
                    self.store.save(**arguments)
                self.assertEqual(self.store.digest(), before)

    def test_keyword_search_uses_literal_fragments_and_bound_parameters(self):
        percent = self.save("进度 100%", "alpha", category="工作", tags=["有_下划线"])
        quote = self.save("普通", "O'Reilly 数据库", category="阅读", tags=["SQLite"])
        self.save("普通", "完全不同", category="工作", tags=["plain"])
        checks = [("%", percent), ("_", percent), ("o'reilly", quote), ("sqlite", quote), ("LPH", percent)]
        for query, expected in checks:
            with self.subTest(query=query):
                self.assertEqual([n["id"] for n in self.store.list(query=query)], [expected["id"]])
        self.assertEqual(self.store.list(query="%' OR 1=1 --"), [])
        self.assertEqual(self.store.list(query="100", category="阅读"), [])
        self.assertEqual(len(self.store.list(category="工作")), 2)

    def test_category_days_and_deleted_filters(self):
        recent = self.store.save("近期", "正文", category="工作")
        with patch("shiye.store.now", return_value="2000-01-01T00:00:00+00:00"):
            old = self.store.save("旧文", "正文", category="工作")
        self.store.delete(old["id"])
        self.assertEqual([n["id"] for n in self.store.list(days=1, category="工作")], [recent["id"]])
        self.assertEqual([n["id"] for n in self.store.list(days=1, trash=True)], [old["id"]])
        # 删除会更新日期，显式设置旧时间验证日期过滤，而不依赖执行当天。
        with self.store.connect() as db:
            db.execute("UPDATE notes SET updated_at='2000-01-01T00:00:00+00:00' WHERE id=?", (old["id"],))
        self.assertEqual(self.store.list(days=1, trash=True), [])
        self.assertEqual([n["id"] for n in self.store.list(trash=True)], [old["id"]])

    def test_optimistic_lock_rejects_stale_and_missing_without_history_changes(self):
        original = self.save()
        latest = self.save("新版本", note_id=original["id"], expected=original["updated_at"])
        before = self.store.digest()
        for note_id, expected in [(original["id"], original["updated_at"]), ("missing", latest["updated_at"])]:
            with self.subTest(note_id=note_id):
                with self.assertRaises(StaleNoteError):
                    self.store.save("过期覆盖", "正文", note_id=note_id, expected=expected)
                self.assertEqual(self.store.digest(), before)
        self.assertEqual(self.store.get(original["id"]), latest)
        self.assertEqual(len(self.store.history(original["id"])), 0)

    def test_apply_success_is_backed_up_and_only_updates_requested_fields(self):
        note = self.save(category="工作", tags=["原标签"])
        self.store.save_version(note["id"], note["updated_at"])
        before = database_rows(self.store.path)
        self.store.apply([
            {"action": "update", "id": note["id"], "expected": note["updated_at"], "category": "整理"},
            {"action": "create", "title": "汇总", "body": "总结", "tags": ["总结"]},
        ])
        changed = self.store.get(note["id"])
        self.assertEqual((changed["title"], changed["body"], changed["tags"], changed["category"]),
                         (note["title"], note["body"], note["tags"], "整理"))
        self.assertEqual(len(self.store.list()), 2)
        self.assertEqual(json.loads(self.store.history(note["id"])[0]["snapshot"]), note)
        backups = list((self.store.root / "backups").glob("*.db"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(database_rows(backups[0]), before)

    def test_apply_stale_later_operation_rolls_back_notes_and_history(self):
        first = self.save("第一条")
        second = self.save("第二条")
        before = self.store.digest()
        rows = database_rows(self.store.path)
        with self.assertRaises(StaleNoteError):
            self.store.apply([
                {"action": "update", "id": first["id"], "expected": first["updated_at"], "body": "不应保存"},
                {"action": "create", "title": "不应新建", "body": "正文"},
                {"action": "update", "id": second["id"], "expected": "过期版本", "body": "不应保存"},
            ])
        self.assertEqual(self.store.digest(), before)
        backups = list((self.store.root / "backups").glob("*.db"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(database_rows(backups[0]), rows)

    def test_apply_invalid_later_operation_rolls_back_and_rejects_delete(self):
        self.save()
        before = self.store.digest()
        for last in [{"action": "delete"}, {"action": "create", "title": "", "body": ""}]:
            with self.subTest(action=last):
                with self.assertRaises(ValueError):
                    self.store.apply([{"action": "create", "title": "临时", "body": "必须回滚"}, last])
                self.assertEqual(self.store.digest(), before)
        for changes in ([], [{"action": "create"}] * 101):
            with self.assertRaises(ValueError):
                self.store.apply(changes)

    def test_snapshot_digest_validation_and_replacement_preserve_full_database(self):
        note = self.save()
        self.save("历史之后", note_id=note["id"], expected=note["updated_at"])
        self.store.delete(note["id"])
        digest = self.store.digest()
        snapshot = self.write_snapshot(self.store.snapshot())
        Store.validate_database(snapshot)
        self.assertEqual(database_rows(snapshot), database_rows(self.store.path))
        self.assertEqual(self.store.digest(), digest)
        peer = Store(self.root / "peer")
        peer.save("另一端", "完整内容", tags=["远端"])
        prior = database_rows(self.store.path)
        backup = self.store.replace(peer.snapshot())
        self.assertEqual(database_rows(backup), prior)
        self.assertEqual(self.store.digest(), peer.digest())
        self.assertEqual(self.store.list(), peer.list())
        self.assertFalse(list(self.store.root.glob("tmp*.db")))

    def test_snapshot_rejects_bad_bytes_schema_version_views_triggers_and_tags(self):
        self.save()
        baseline = self.store.digest()
        original = self.store.snapshot()
        mutations = [
            "PRAGMA user_version=999",
            "ALTER TABLE notes ADD COLUMN surprise TEXT",
            "DROP TABLE history",
            "CREATE VIEW extra_view AS SELECT * FROM notes",
            "CREATE TRIGGER extra_trigger AFTER INSERT ON notes BEGIN DELETE FROM history; END",
            "UPDATE notes SET tags='not json'",
            "UPDATE notes SET tags='[1]'",
            "ALTER TABLE notes RENAME TO hidden; CREATE VIEW notes AS SELECT * FROM hidden",
        ]
        for index, sql in enumerate(mutations):
            with self.subTest(sql=sql):
                path = self.write_snapshot(original, f"invalid-{index}.db")
                with closing(sqlite3.connect(path)) as db:
                    db.executescript(sql)
                    db.commit()
                self.store.path.write_bytes(original)
                try:
                    with self.assertRaises(ValueError):
                        self.store.replace(path.read_bytes())
                    self.assertEqual(self.store.digest(), baseline)
                finally:
                    self.store.path.write_bytes(original)
        with self.assertRaises(ValueError):
            self.store.replace(b"not a sqlite database")
        with self.assertRaises(ValueError):
            Store.validate_database(self.root / "missing.db")
        self.assertEqual(self.store.digest(), baseline)
        self.assertFalse((self.store.root / "backups").exists())

    def test_snapshot_rejects_reordered_columns_used_by_positional_writes(self):
        self.save()
        path = self.write_snapshot(self.store.snapshot())
        with closing(sqlite3.connect(path)) as db:
            db.executescript(
                "ALTER TABLE notes RENAME TO old_notes; "
                "CREATE TABLE notes AS SELECT id,body,title,category,tags,created_at,updated_at,deleted FROM old_notes; "
                "DROP TABLE old_notes;"
            )
            db.commit()
        before = self.store.digest()
        with self.assertRaises(ValueError):
            self.store.replace(path.read_bytes())
        self.assertEqual(self.store.digest(), before)

    def test_snapshot_rejects_invalid_note_identity_and_visibility(self):
        self.save()
        original = self.store.snapshot()
        before = self.store.digest()
        for index, sql in enumerate(("UPDATE notes SET id=NULL", "UPDATE notes SET deleted=2",
                                     "UPDATE notes SET updated_at='not-a-timestamp'")):
            with self.subTest(sql=sql):
                path = self.write_snapshot(original, f"bad-record-{index}.db")
                with closing(sqlite3.connect(path)) as db:
                    db.execute(sql)
                    db.commit()
                # 从已知良好快照恢复隔离，避免缺陷造成后续子用例连锁失败。
                self.store.path.write_bytes(original)
                try:
                    with self.assertRaises(ValueError):
                        self.store.replace(path.read_bytes())
                    self.assertEqual(self.store.digest(), before)
                finally:
                    self.store.path.write_bytes(original)

    def test_snapshot_rejects_corrupt_history_json(self):
        note = self.save()
        self.store.save_version(note["id"])
        self.save("更新后", note_id=note["id"])
        original = self.store.snapshot()
        snapshot = json.loads(self.store.history(note["id"])[0]["snapshot"])
        invalid_records = [
            ("not json", note["id"], "2026-01-01T00:00:00+00:00"),
            ("{}", note["id"], "2026-01-01T00:00:00+00:00"),
            (json.dumps({**snapshot, "id": "different-id"}), note["id"], "2026-01-01T00:00:00+00:00"),
            (json.dumps(snapshot), note["id"], "bad-time"),
            (json.dumps(snapshot), "missing-note-id", "2026-01-01T00:00:00+00:00"),
        ]
        before = self.store.digest()
        for index, values in enumerate(invalid_records):
            with self.subTest(values=values):
                path = self.write_snapshot(original, f"bad-history-{index}.db")
                with closing(sqlite3.connect(path)) as db:
                    db.execute("UPDATE history SET snapshot=?,note_id=?,saved_at=?", values)
                    db.commit()
                self.store.path.write_bytes(original)
                try:
                    with self.assertRaises(ValueError):
                        self.store.replace(path.read_bytes())
                    self.assertEqual(self.store.digest(), before)
                finally:
                    self.store.path.write_bytes(original)

    def test_database_size_guard_does_not_read_oversized_file(self):
        path = self.write_snapshot(self.store.snapshot())
        with patch("shiye.store.MAX_DATABASE_BYTES", path.stat().st_size - 1):
            with self.assertRaises(ValueError):
                Store.validate_database(path)


class RecordingTransport:
    """按次响应的 Transport 替身，保留请求供协议断言使用。"""
    def __init__(self, responses=(), handler=None):
        self.responses = list(responses)
        self.handler = handler
        self.calls = []

    def request(self, method, url, headers=None, payload=None, timeout=60):
        call = {"method": method, "url": url, "headers": copy.deepcopy(headers or {}),
                "payload": copy.deepcopy(payload), "timeout": timeout}
        self.calls.append(call)
        if self.handler:
            return self.handler(call)
        if not self.responses:
            raise AssertionError("出现未预期的模拟请求")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return copy.deepcopy(response)


def completion(content, finish_reason="stop"):
    return {"choices": [{"finish_reason": finish_reason, "message": {
        "content": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)}}]}


class AITests(IsolatedCase):
    def client(self, result=None, *, responses=None, handler=None):
        transport = RecordingTransport([completion(result)] if responses is None else responses, handler)
        return AI(" https://ai.example.test/v1/ ", " fake-key ", " model-id ", transport), transport

    def test_completion_request_protocol_and_json_response(self):
        ai, transport = self.client({"reply": "中文结果"})
        data = {"message": "请整理", "notes": [{"body": "所有原文\n不得截断"}]}
        self.assertEqual(ai.complete("系统规则", data), {"reply": "中文结果"})
        call = transport.calls[0]
        self.assertEqual((call["method"], call["url"], call["headers"], call["timeout"]),
                         ("POST", "https://ai.example.test/v1/chat/completions", {"Authorization": "Bearer fake-key"}, 120))
        payload = call["payload"]
        self.assertEqual(payload["model"], "model-id")
        self.assertEqual(payload["max_tokens"], 4096)
        self.assertEqual([m["role"] for m in payload["messages"]], ["system", "user"])
        self.assertTrue(payload["messages"][0]["content"].startswith("系统规则"))
        self.assertEqual(json.loads(payload["messages"][1]["content"]), data)
        self.assertNotIn("tools", payload)

    def test_models_protocol_filters_deduplicates_and_sorts(self):
        ai, transport = self.client(responses=[{"data": [{"id": "z"}, {"id": "a"}, {"id": "a"}, {"id": 4}, {}, "bad"]}, {"data": []}])
        self.assertEqual(ai.models(), ["a", "z"])
        self.assertEqual((transport.calls[0]["method"], transport.calls[0]["url"], transport.calls[0]["payload"]),
                         ("GET", "https://ai.example.test/v1/models", None))
        with self.assertRaises(ValueError):
            ai.models()

    def test_malformed_or_incomplete_completions_are_rejected(self):
        responses = [{}, {"choices": []}, {"choices": [None]}, completion("not json"),
                     completion("[]"), completion("null"), completion({"ok": True}, "length"),
                     {"choices": [{"message": {"content": None}}]}]
        for response in responses:
            with self.subTest(response=response):
                ai, _ = self.client(responses=[response])
                with self.assertRaises(ValueError):
                    ai.complete("规则", {})
        ai, _ = self.client(responses=[completion('```json\n{"ok": true}\n```')])
        self.assertEqual(ai.complete("规则", {}), {"ok": True})

    def test_missing_key_or_model_fails_before_request(self):
        transport = RecordingTransport()
        with self.assertRaises(ValueError):
            AI("https://ai.example.test/v1", " ", "model", transport)
        ai = AI("https://ai.example.test/v1", "fake", " ", transport)
        with self.assertRaises(ValueError):
            ai.complete("规则", {})
        self.assertEqual(transport.calls, [])

    def test_classification_schema_and_result_whitelist(self):
        note = self.save()
        ai, _ = self.client({"category": "学习", "tags": ["Python"], "id": "unauthorized", "sql": "DROP TABLE notes"})
        self.assertEqual(ai.classify(note), {"category": "学习", "tags": ["Python"]})
        for result in ({"category": 1, "tags": []}, {"category": "学习", "tags": "bad"}, {"category": "学习", "tags": [None]}):
            with self.subTest(result=result):
                ai, _ = self.client(result)
                with self.assertRaises(ValueError):
                    ai.classify(note)

    def test_organize_returns_preview_with_whitelisted_fields_and_real_versions(self):
        note = self.save(tags=["原标签"])
        before = self.store.digest()
        proposed = {"reply": "请确认方案", "changes": [
            {"action": "update", "id": note["id"], "category": "学习", "expected": "伪造版本", "deleted": 1, "sql": "bad"},
            {"action": "create", "title": "总结", "body": "完整总结", "category": "整理", "tags": [], "id": note["id"], "deleted": 1},
        ]}
        ai, transport = self.client(proposed)
        history = [{"role": "user", "content": "上一句"}]
        preview = ai.organize("只改分类并总结", [note], history)
        self.assertEqual(preview, {"reply": "请确认方案", "changes": [
            {"action": "update", "id": note["id"], "expected": note["updated_at"], "category": "学习"},
            {"action": "create", "title": "总结", "body": "完整总结", "category": "整理", "tags": []},
        ]})
        sent = json.loads(transport.calls[0]["payload"]["messages"][1]["content"])
        self.assertEqual(sent, {"message": "只改分类并总结", "notes": [note], "conversation": history})
        self.assertEqual(self.store.digest(), before)
        self.assertFalse((self.store.root / "backups").exists())
        self.store.apply(preview["changes"])
        self.assertEqual(self.store.get(note["id"])["body"], note["body"])
        self.assertEqual(len(self.store.list()), 2)

    def test_organize_rejects_unauthorized_ids_duplicate_updates_and_delete(self):
        note = self.save()
        good = {"action": "update", "id": note["id"], "category": "允许分类"}
        invalid = [
            [good, {"action": "update", "id": "not-provided", "body": "越权"}],
            [good, good], [good, {"action": "delete", "id": note["id"]}],
            [good, {"action": "execute", "sql": "DROP TABLE notes"}],
        ]
        before = self.store.digest()
        for changes in invalid:
            with self.subTest(changes=changes):
                ai, _ = self.client({"reply": "未执行", "changes": changes})
                with self.assertRaises(ValueError):
                    ai.organize("整理", [note])
                self.assertEqual(self.store.digest(), before)

    def test_organize_rejects_invalid_structures_or_note_fields(self):
        note = self.save()
        bad = [{"reply": 1, "changes": []}, {"reply": "x", "changes": {}},
               {"reply": "x", "changes": [None]}, {"reply": "x", "changes": [{}] * 101},
               {"reply": "x", "changes": [{"action": "create", "title": "", "body": ""}]},
               {"reply": "x", "changes": [{"action": "update", "id": note["id"], "tags": [1]}]}]
        for result in bad + [
            {"reply": "x", "changes": [{"action": "update", "id": value, "body": "越权"}]}
            for value in (None, [], {})
        ]:
            with self.subTest(result=result):
                ai, _ = self.client(result)
                with self.assertRaises(ValueError):
                    ai.organize("整理", [note])

    def test_confirming_old_ai_preview_cannot_overwrite_later_edit(self):
        note = self.save()
        ai, _ = self.client({"reply": "确认", "changes": [{"action": "update", "id": note["id"], "body": "AI正文"}]})
        preview = ai.organize("改正文", [note])
        latest = self.save("后来编辑", "人工正文", note_id=note["id"])
        before = self.store.digest()
        with self.assertRaises(StaleNoteError):
            self.store.apply(preview["changes"])
        self.assertEqual(self.store.digest(), before)
        self.assertEqual(self.store.get(note["id"]), latest)

    def test_completion_input_limit_sends_full_boundary_and_rejects_excess(self):
        overhead = len(json.dumps({"text": ""}, ensure_ascii=False))
        text = "文" * (60000 - overhead)
        ai, transport = self.client({"ok": True})
        self.assertEqual(ai.complete("规则", {"text": text}), {"ok": True})
        sent = transport.calls[0]["payload"]["messages"][1]["content"]
        self.assertEqual(len(sent), 60000)
        self.assertEqual(json.loads(sent)["text"], text)
        with self.assertRaises(ValueError):
            ai.complete("规则", {"text": text + "多"})
        self.assertEqual(len(transport.calls), 1)

    def test_semantic_search_batches_full_notes_and_whitelists_results(self):
        notes = [{"id": f"n{i}", "title": f"笔记{i}", "body": "文" * 20000, "category": "学习", "tags": ["完整"]} for i in range(5)]

        def answer(call):
            data = json.loads(call["payload"]["messages"][1]["content"])
            batch = data["notes"]
            other = next(n["id"] for n in notes if n["id"] not in {n["id"] for n in batch})
            matches = [{"id": batch[0]["id"], "score": 0.9, "reason": "理" * 250},
                       {"id": other, "score": 1, "reason": "不在本批"}, {"id": "invented", "score": 1}, None]
            if len(batch) > 1:
                matches += [{"id": batch[1]["id"], "score": score} for score in ("0.9", 1.1, -1, 0.34)]
            return completion({"matches": matches})

        ai, transport = self.client(handler=answer)
        found = ai.search("学习意图", notes)
        self.assertEqual(set(found), {"n0", "n2", "n4"})
        self.assertTrue(all(v == {"score": 0.9, "reason": "理" * 200} for v in found.values()))
        sent_notes = []
        self.assertEqual(len(transport.calls), 3)
        for call in transport.calls:
            data = json.loads(call["payload"]["messages"][1]["content"])
            self.assertEqual(data["query"], "学习意图")
            self.assertLessEqual(sum(len(json.dumps(n, ensure_ascii=False)) for n in data["notes"]), 48000)
            sent_notes.extend(data["notes"])
        self.assertEqual(sent_notes, notes)

    def test_semantic_search_rejects_oversize_notes_or_too_many_batches_without_requests(self):
        ai, transport = self.client()
        big = {"id": "big", "title": "长文", "body": "文" * 48000, "category": "学习", "tags": []}
        with self.assertRaises(ValueError):
            ai.search("意图", [big])
        many = [{**big, "id": str(i), "body": "文" * 25000} for i in range(31)]
        with self.assertRaises(ValueError):
            ai.search("意图", many)
        self.assertEqual(ai.search("意图", []), {})
        self.assertEqual(transport.calls, [])

    def test_semantic_search_requires_matches_array_and_numeric_scores(self):
        note = self.save()
        for matches in (None, {}, "bad"):
            with self.subTest(matches=matches):
                ai, _ = self.client({"matches": matches})
                with self.assertRaises(ValueError):
                    ai.search("意图", [note])
        ai, _ = self.client({"matches": [{"id": note["id"], "score": True}]})
        self.assertEqual(ai.search("意图", [note]), {}, "JSON 布尔值不是相关度数值")

    def test_semantic_search_ignores_malformed_match_ids(self):
        note = self.save()
        ai, _ = self.client({"matches": [{"id": value, "score": 0.9} for value in (None, [], {})]})
        self.assertEqual(ai.search("意图", [note]), {})


class MemoryGitHub:
    """保留不可变 blob，模拟 metadata、基于 SHA 的 CAS 和并发回调。"""
    def __init__(self):
        self.sha = None
        self.data = None
        self.blobs = {}
        self.calls = []
        self.private = True
        self.on_download = None
        self.on_upload = None

    def set_remote(self, data):
        self.data = data
        self.sha = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
        self.blobs[self.sha] = data

    def verify_repo(self, repo):
        self.calls.append(("verify", repo))
        if not self.private:
            raise ValueError("公开仓库禁止同步")

    def metadata(self, repo):
        self.calls.append(("metadata", repo))
        return {"sha": self.sha, "size": len(self.data)} if self.sha else None

    def download(self, repo, metadata):
        self.calls.append(("download", metadata["sha"]))
        if self.on_download:
            callback, self.on_download = self.on_download, None
            callback()
        return self.blobs[metadata["sha"]]

    def upload(self, repo, data, sha):
        self.calls.append(("upload", sha))
        if self.on_upload:
            callback, self.on_upload = self.on_upload, None
            callback()
        if sha != self.sha:
            raise NetworkError("HTTP 409: 远端并发修改", 409)
        self.set_remote(data)
        return self.sha


class SyncTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.settings = Settings(self.store.root)
        self.settings.update(repo="test-user/ai-notes")
        self.settings.secrets["github_token"] = "fake-test-token"
        self.gh = MemoryGitHub()
        self.peer = Store(self.root / "remote")

        def factory(token):
            self.assertEqual(token, "fake-test-token")
            return self.gh

        self.sync = Sync(self.store, self.settings, factory)

    def state(self):
        return json.loads(self.sync.state_path.read_text(encoding="utf-8"))

    def baseline(self):
        note = self.save("共同基线", "原文")
        self.assertEqual(self.sync.run()["status"], "success")
        self.peer.replace(self.gh.data)
        self.gh.calls.clear()
        return note

    def remote_edit(self, title="远端新笔记"):
        self.peer.save(title, "远端完整正文")
        self.gh.set_remote(self.peer.snapshot())

    def conflict(self):
        note = self.baseline()
        self.save("本地新笔记", "本地正文")
        self.remote_edit()
        result = self.sync.run()
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(set(result), {"status", "message", "repo", "sha", "digest"})
        self.assertEqual((result["sha"], result["digest"]), (self.gh.sha, self.store.digest()))
        return note, result

    def transfers(self):
        return [c for c in self.gh.calls if c[0] in ("upload", "download")]

    def test_first_upload_establishes_baseline_and_next_sync_is_noop(self):
        self.save()
        self.assertEqual(self.sync.run()["status"], "success")
        self.assertEqual(self.state(), {"repo": "test-user/ai-notes", "sha": self.gh.sha, "digest": self.store.digest()})
        self.assertEqual(database_rows(self.write_snapshot(self.gh.data)), database_rows(self.store.path))
        self.assertTrue(self.settings.get("last_sync"))
        self.gh.calls.clear()
        self.assertEqual(self.sync.run()["status"], "success")
        self.assertEqual(self.transfers(), [])

    def test_first_empty_device_downloads_instead_of_overwriting_remote(self):
        self.remote_edit()
        remote = self.gh.data
        empty_rows = database_rows(self.store.path)
        self.assertEqual(self.sync.run()["status"], "success")
        self.assertEqual(self.store.digest(), self.peer.digest())
        self.assertEqual(self.gh.data, remote)
        self.assertEqual(self.transfers(), [("download", self.gh.sha)])
        backups = list((self.store.root / "backups").glob("*.db"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(database_rows(backups[0]), empty_rows)
        self.assertEqual(self.state()["digest"], self.store.digest())

    def test_first_nonempty_device_requires_explicit_conflict_resolution(self):
        self.save("本地笔记")
        self.remote_edit()
        before = self.store.digest()
        remote = self.gh.data
        result = self.sync.run()
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.store.digest(), before)
        self.assertEqual(self.gh.data, remote)
        self.assertFalse(self.sync.state_path.exists())

    def test_unreadable_or_other_repo_baseline_does_not_authorize_overwrite(self):
        self.baseline()
        local, remote = self.store.digest(), self.gh.data
        for state in ("{invalid json", json.dumps({"repo": "someone/other", "sha": self.gh.sha, "digest": local})):
            with self.subTest(state=state):
                self.sync.state_path.write_text(state, encoding="utf-8")
                self.assertEqual(self.sync.run()["status"], "conflict")
                self.assertEqual(self.transfers(), [])
                self.assertEqual(self.store.digest(), local)
                self.assertEqual(self.gh.data, remote)
                self.assertEqual(self.sync.state_path.read_text(encoding="utf-8"), state)

    def test_invalid_remote_snapshot_cannot_replace_local_or_advance_baseline(self):
        self.baseline()
        state, local = self.state(), self.store.digest()
        self.gh.set_remote(b"not a notebook database")
        with self.assertRaises(ValueError):
            self.sync.run()
        self.assertEqual(self.store.digest(), local)
        self.assertEqual(self.state(), state)
        self.assertFalse((self.store.root / "backups").exists())

    def test_only_local_changes_upload_with_baseline_sha(self):
        self.baseline()
        sha = self.gh.sha
        self.save("只改本地")
        self.assertEqual(self.sync.run()["status"], "success")
        self.assertEqual(self.transfers(), [("upload", sha)])
        self.assertEqual(database_rows(self.write_snapshot(self.gh.data)), database_rows(self.store.path))
        self.assertEqual(self.state()["digest"], self.store.digest())

    def test_only_remote_changes_download_with_backup(self):
        self.baseline()
        before = database_rows(self.store.path)
        self.remote_edit()
        self.assertEqual(self.sync.run()["status"], "success")
        self.assertEqual(self.transfers(), [("download", self.gh.sha)])
        self.assertEqual(self.store.digest(), self.peer.digest())
        backups = list((self.store.root / "backups").glob("*.db"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(database_rows(backups[0]), before)

    def test_both_changed_remote_choice_preserves_local_backup(self):
        _, result = self.conflict()
        self.assertEqual(self.transfers(), [])
        before = database_rows(self.store.path)
        self.assertEqual(self.sync.run({**result, "choice": "remote"})["status"], "success")
        self.assertEqual(self.store.digest(), self.peer.digest())
        backups = list((self.store.root / "backups").glob("notes-*.db"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(database_rows(backups[0]), before)

    def test_both_changed_local_choice_archives_exact_remote_before_cas(self):
        _, result = self.conflict()
        remote, sha = self.gh.data, self.gh.sha
        digest = self.store.digest()
        self.assertEqual(self.sync.run({**result, "choice": "local"})["status"], "success")
        archives = list((self.store.root / "backups").glob("remote-*.db"))
        self.assertEqual(len(archives), 1)
        self.assertEqual(archives[0].read_bytes(), remote)
        self.assertEqual(self.transfers(), [("download", sha), ("upload", sha)])
        self.assertEqual(self.store.digest(), digest)
        self.assertEqual(database_rows(self.write_snapshot(self.gh.data)), database_rows(self.store.path))

    def test_changed_versions_invalidate_previously_displayed_choice(self):
        _, conflict = self.conflict()
        state = self.state()
        choice = {**conflict, "choice": "remote"}
        self.save("选择前本地又改了")
        new = self.sync.run(choice)
        self.assertEqual(new["status"], "conflict")
        self.assertNotEqual(new["digest"], conflict["digest"])
        self.remote_edit("选择前远端又改了")
        newest = self.sync.run({**new, "choice": "local"})
        self.assertEqual(newest["status"], "conflict")
        self.assertNotEqual(newest["sha"], new["sha"])
        self.assertEqual(self.state(), state)
        self.assertEqual(self.transfers(), [])

    def test_stale_choice_cannot_be_reinterpreted_when_remote_returns_to_baseline(self):
        _, conflict = self.conflict()
        baseline_sha = self.state()["sha"]
        self.gh.set_remote(self.gh.blobs[baseline_sha])
        remote, state, local = self.gh.data, self.state(), self.store.digest()
        self.gh.calls.clear()
        result = self.sync.run({**conflict, "choice": "remote"})
        self.assertIn(result["status"], ("conflict", "retry"))
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.gh.data, remote)
        self.assertEqual(self.state(), state)
        self.assertEqual(self.store.digest(), local)

    def test_edit_during_remote_download_returns_retry_without_replacement(self):
        self.baseline()
        state = self.state()
        self.remote_edit()
        self.gh.on_download = lambda: self.save("下载期间的人工编辑")
        self.assertEqual(self.sync.run()["status"], "retry")
        self.assertTrue(self.store.list(query="下载期间的人工编辑"))
        self.assertEqual(self.store.list(query="远端新笔记"), [])
        self.assertEqual(self.state(), state)
        self.assertFalse((self.store.root / "backups").exists())

    def test_edit_while_archiving_divergent_remote_prevents_local_upload(self):
        _, conflict = self.conflict()
        remote, state = self.gh.data, self.state()
        self.gh.on_download = lambda: self.save("冲突确认后又编辑")
        self.assertEqual(self.sync.run({**conflict, "choice": "local"})["status"], "retry")
        self.assertEqual(self.gh.data, remote)
        self.assertEqual(self.state(), state)
        self.assertTrue(self.store.list(query="冲突确认后又编辑"))
        self.assertFalse(any(c[0] == "upload" for c in self.transfers()))

    def test_edit_during_upload_is_not_marked_as_synced_and_uploads_next_time(self):
        self.baseline()
        self.save("要上传的版本")
        uploaded_digest = self.store.digest()
        self.gh.on_upload = lambda: self.save("上传期间的新编辑")
        self.assertEqual(self.sync.run()["status"], "success")
        self.assertEqual(self.state()["digest"], uploaded_digest)
        self.assertNotEqual(self.store.digest(), uploaded_digest)
        remote_path = self.write_snapshot(self.gh.data)
        self.assertFalse(any(row[1] == "上传期间的新编辑" for row in database_rows(remote_path)[0]))
        self.gh.calls.clear()
        self.assertEqual(self.sync.run()["status"], "success")
        self.assertEqual([c[0] for c in self.transfers()], ["upload"])
        self.assertEqual(self.state()["digest"], self.store.digest())

    def test_cas_upload_conflict_preserves_both_sides_and_old_baseline(self):
        self.baseline()
        self.save("本地新版本")
        state, local = self.state(), self.store.digest()
        self.gh.on_upload = lambda: self.remote_edit("并发远端获胜版本")
        with self.assertRaises(NetworkError) as caught:
            self.sync.run()
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.state(), state)
        self.assertEqual(self.store.digest(), local)
        self.assertEqual(database_rows(self.write_snapshot(self.gh.data)), database_rows(self.peer.path))
        self.assertEqual(self.sync.run()["status"], "conflict")

    def test_remote_deletion_is_conflict_not_empty_overwrite(self):
        self.baseline()
        self.gh.data, self.gh.sha = None, None
        local, state = self.store.digest(), self.state()
        result = self.sync.run()
        self.assertEqual(result["status"], "conflict")
        with self.assertRaises(ValueError):
            self.sync.run({**result, "choice": "remote"})
        self.assertEqual(self.store.digest(), local)
        self.assertEqual(self.state(), state)
        self.assertEqual(self.sync.run({**result, "choice": "local"})["status"], "success")
        self.assertEqual(self.transfers(), [("upload", None)])

    def test_real_github_public_guard_stops_sync_before_metadata_or_upload(self):
        self.save()
        transport = RecordingTransport([{"private": False}])
        sync = Sync(self.store, self.settings, lambda token: GitHub(token, transport))
        with self.assertRaises(ValueError):
            sync.run()
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]["method"], "GET")
        self.assertEqual(transport.calls[0]["url"], "https://api.github.com/repos/test-user/ai-notes")
        self.assertFalse(sync.state_path.exists())

    def test_busy_and_error_paths_release_sync_lock(self):
        self.sync.running.acquire()
        try:
            self.assertEqual(self.sync.run()["status"], "busy")
            self.assertEqual(self.gh.calls, [])
        finally:
            self.sync.running.release()
        self.gh.private = False
        with self.assertRaises(ValueError):
            self.sync.run()
        self.gh.private = True
        self.assertEqual(self.sync.run()["status"], "success")


class GitHubTests(IsolatedCase):
    def test_login_creates_private_repo_only_after_404(self):
        transport = RecordingTransport([
            {"login": "Tester"}, NetworkError("not found", 404),
            {"private": True, "owner": {"login": "tester"}},
        ])
        self.assertEqual(GitHub(" fake ", transport).login(), {"login": "Tester", "repo": "Tester/ai-notes"})
        create = transport.calls[2]
        self.assertEqual((create["method"], create["url"]), ("POST", "https://api.github.com/user/repos"))
        self.assertEqual(create["payload"]["name"], "ai-notes")
        self.assertIs(create["payload"]["private"], True)
        self.assertIs(create["payload"]["auto_init"], False)
        self.assertEqual(create["headers"]["Authorization"], "Bearer fake")

    def test_login_rejects_public_or_foreign_owned_repo(self):
        for repository in ({"private": False, "owner": {"login": "tester"}},
                           {"private": True, "owner": {"login": "another-user"}}):
            with self.subTest(repository=repository):
                transport = RecordingTransport([{"login": "tester"}, repository])
                with self.assertRaises(ValueError):
                    GitHub("fake", transport).login()
                self.assertEqual([c["method"] for c in transport.calls], ["GET", "GET"])
        transport = RecordingTransport([{"login": "tester"}, NetworkError("forbidden", 403)])
        with self.assertRaises(NetworkError):
            GitHub("fake", transport).login()
        self.assertEqual(len(transport.calls), 2)

    def test_blob_download_and_upload_protocol_preserve_exact_bytes_and_cas_sha(self):
        data = self.store.snapshot()
        transport = RecordingTransport([
            {"encoding": "base64", "content": "\n" + base64.b64encode(data).decode() + "\n"},
            {"content": {"sha": "new-sha"}}, {"content": {"sha": "first-sha"}},
        ])
        gh = GitHub("fake", transport)
        self.assertEqual(gh.download("tester/ai-notes", {"sha": "old-sha", "size": len(data)}), data)
        self.assertEqual(transport.calls[0]["url"], "https://api.github.com/repos/tester/ai-notes/git/blobs/old-sha")
        self.assertEqual(gh.upload("tester/ai-notes", data, "old-sha"), "new-sha")
        payload = transport.calls[1]["payload"]
        self.assertEqual(payload["sha"], "old-sha")
        self.assertEqual(base64.b64decode(payload["content"]), data)
        self.assertEqual(transport.calls[1]["method"], "PUT")
        self.assertEqual(gh.upload("tester/ai-notes", data, None), "first-sha")
        self.assertNotIn("sha", transport.calls[2]["payload"])

    def test_metadata_404_only_and_download_validation(self):
        transport = RecordingTransport([NetworkError("missing", 404), NetworkError("auth", 401)])
        gh = GitHub("fake", transport)
        self.assertIsNone(gh.metadata("tester/ai-notes"))
        with self.assertRaises(NetworkError) as caught:
            gh.metadata("tester/ai-notes")
        self.assertEqual(caught.exception.status, 401)
        for blob in ({"encoding": "utf8", "content": "abc"}, {"encoding": "base64", "content": "%%%"}, {"encoding": "base64"}):
            with self.subTest(blob=blob):
                gh = GitHub("fake", RecordingTransport([blob]))
                with self.assertRaises(ValueError):
                    gh.download("tester/ai-notes", {"sha": "abc"})
        transport = RecordingTransport()
        with self.assertRaises(ValueError):
            GitHub("fake", transport).download("tester/ai-notes", {"size": MAX_DATABASE_BYTES + 1})
        self.assertEqual(transport.calls, [])
        with patch("shiye.sync.MAX_DATABASE_BYTES", 3):
            with self.assertRaises(ValueError):
                GitHub("fake", transport).upload("tester/ai-notes", b"four", None)
        self.assertEqual(transport.calls, [])


class NetworkAndSettingsTests(IsolatedCase):
    def test_base_url_normalization_and_security_boundaries(self):
        valid = {
            " https://example.test/v1/// ": "https://example.test/v1",
            "https://example.test/custom/api/": "https://example.test/custom/api",
            "http://localhost:8000/v1/": "http://localhost:8000/v1",
            "http://127.0.0.1:1234/v1": "http://127.0.0.1:1234/v1",
            "http://[::1]:8000/v1": "http://[::1]:8000/v1",
        }
        for value, expected in valid.items():
            with self.subTest(value=value):
                self.assertEqual(normalize_base(value), expected)
        invalid = ["", "example.test/v1", "http://example.test/v1", "ftp://localhost/v1",
                   "https://user:password@example.test/v1", "https://example.test/v1?key=secret",
                   "https://example.test/v1#fragment", "https://example.test/v1/models/",
                   "https://example.test/v1/chat/completions", "http://127.0.0.1.evil.test/v1"]
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    normalize_base(value)

    def test_transport_json_protocol_and_error_mapping_without_network(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = '{"ok":"中文"}'.encode()
        opener = Mock()
        opener.open.return_value = response
        with patch("shiye.network.urllib.request.build_opener", return_value=opener) as build:
            result = Transport().request("POST", "https://example.test/api", {"Authorization": "Bearer fake"}, {"text": "中文"}, timeout=7)
        self.assertEqual(result, {"ok": "中文"})
        request = opener.open.call_args.args[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(json.loads(request.data), {"text": "中文"})
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(request.get_header("Authorization"), "Bearer fake")
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 7)
        self.assertIsNone(build.call_args.args[0].redirect_request(request, None, 302, "redirect", {}, "https://evil.test"))
        for error, status in [(urllib.error.HTTPError("https://example.test", 409, "conflict", {}, None), 409),
                              (urllib.error.URLError("offline"), 0), (TimeoutError(), 0)]:
            with self.subTest(error=type(error).__name__):
                opener.open.side_effect = error
                with patch("shiye.network.urllib.request.build_opener", return_value=opener):
                    with self.assertRaises(NetworkError) as caught:
                        Transport().request("GET", "https://example.test")
                self.assertEqual(caught.exception.status, status)
                self.assertNotIn("Bearer fake", str(caught.exception))
        opener.open.side_effect = None
        response.read.return_value = b"not json"
        with patch("shiye.network.urllib.request.build_opener", return_value=opener):
            with self.assertRaises(NetworkError):
                Transport().request("GET", "https://example.test")

    def test_settings_and_data_directory_are_isolated_and_persist_preferences(self):
        target = self.root / "isolated-data"
        with patch.dict("os.environ", {"SHIYE_DATA_DIR": str(target)}):
            self.assertEqual(data_directory(), target.resolve())
        self.assertTrue(target.is_dir())
        settings = Settings(target)
        settings.update(model="test-model", ai_consent=True, sync_minutes=10)
        loaded = Settings(target)
        self.assertEqual((loaded.get("model"), loaded.get("ai_consent"), loaded.get("sync_minutes")), ("test-model", True, 10))
        self.assertFalse((target / "settings.tmp").exists())
        invalid = target / "settings.json"
        invalid.write_text("{invalid", encoding="utf-8")
        loaded = Settings(target)
        self.assertEqual(loaded.get("model"), "")
        self.assertTrue(loaded.warning)
        self.assertEqual(invalid.read_text(encoding="utf-8"), "{invalid")

    @unittest.skipUnless(sys.platform == "win32", "真实 DPAPI 仅适用于 Windows")
    def test_windows_dpapi_secrets_roundtrip_never_store_plaintext(self):
        settings = Settings(self.store.root)
        key, token = "fake-api-key-仅测试-123", "fake-github-token-456"
        settings.update(model="test-model")
        settings.set_secret("api_key", key)
        settings.set_secret("github_token", token)
        protected = (self.store.root / "secrets.bin").read_bytes()
        self.assertNotIn(key.encode(), protected)
        self.assertNotIn(token.encode(), protected)
        self.assertNotIn(token.encode(), (self.store.root / "settings.json").read_bytes())
        loaded = Settings(self.store.root)
        self.assertEqual(loaded.secret("api_key"), key)
        self.assertEqual(loaded.secret("github_token"), token)
        self.assertEqual(loaded.warning, "")
        self.assertFalse((self.store.root / "secrets.tmp").exists())
        with patch("shiye.config._dpapi", side_effect=RuntimeError("模拟加密失败")):
            with self.assertRaises(RuntimeError):
                settings.set_secret("api_key", "must-not-replace")
        self.assertEqual(settings.secret("api_key"), key)
        self.assertEqual((self.store.root / "secrets.bin").read_bytes(), protected)
        (self.store.root / "secrets.bin").write_bytes(b"invalid dpapi data")
        broken = Settings(self.store.root)
        self.assertEqual(broken.secret("api_key"), "")
        self.assertTrue(broken.warning)


if __name__ == "__main__":
    unittest.main()
