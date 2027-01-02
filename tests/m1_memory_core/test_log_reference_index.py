"""T-1855 (L-A): derived original-log index schema v2, turn-atomic replacement,
session purge, instance id and cross-language pointer/ref compatibility."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.retrieval import (
    LogReferenceIndex,
    RetrievalError,
    build_original_index_ref,
    make_log_pointer,
)
from m1_memory_core.retrieval.log_reference_index import (
    LOG_INDEX_SCHEMA_VERSION,
    keyword_token_hashes,
)
from m1_memory_core.storage import sha256_hex

FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "plugin" / "fixtures" / "originals-vectors.json"
)


def _rows(*entries):
    """Build derived replace_turn rows from (pointer, text) pairs."""

    rows = []
    for pointer, text in entries:
        rows.append(
            {
                "pointer": pointer,
                "text": text,
                "term_hashes": sorted(set(keyword_token_hashes(text))),
            }
        )
    return rows


class LogReferenceIndexV2Tests(unittest.TestCase):
    def _index(self) -> LogReferenceIndex:
        root = Path(tempfile.mkdtemp(prefix="knowu-t1855-index-"))
        self.addCleanup(shutil.rmtree, root, True)
        return LogReferenceIndex(root / "original_log_index.sqlite3")

    @staticmethod
    def _columns(path: Path, table: str) -> list[str]:
        connection = sqlite3.connect(str(path))
        try:
            return [str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")]
        finally:
            connection.close()

    def _fetch(self, path: Path, sql: str, params: tuple = ()):
        connection = sqlite3.connect(str(path))
        try:
            return connection.execute(sql, params).fetchall()
        finally:
            connection.close()

    # ---------------------------------------------------------------- schema/meta
    def test_schema_v2_meta_instance_and_no_text_columns(self) -> None:
        index = self._index()
        connection = index.connect()
        try:
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            meta = {
                str(row[0]): str(row[1])
                for row in connection.execute("SELECT key, value FROM log_index_meta").fetchall()
            }
            indexes = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                ).fetchall()
            }
        finally:
            connection.close()
        self.assertEqual(index.schema_version, LOG_INDEX_SCHEMA_VERSION)
        self.assertEqual(LOG_INDEX_SCHEMA_VERSION, 2)
        for table in ("log_index_meta", "log_segments", "log_terms", "log_turns"):
            self.assertIn(table, tables)
        self.assertEqual(meta["schema_version"], "2")
        self.assertGreaterEqual(len(meta["index_instance_id"]), 16)
        self.assertEqual(index.instance_id, meta["index_instance_id"])
        for name in (
            "idx_log_segments_scene_ts",
            "idx_log_terms_hash",
            "idx_log_segments_session",
        ):
            self.assertIn(name, indexes)
        segment_columns = self._columns(index.path, "log_segments")
        self.assertEqual(
            segment_columns,
            [
                "ref_id",
                "pointer",
                "host",
                "session_id",
                "turn_id",
                "scene_id",
                "ts",
                "source",
                "sha256",
                "char_len",
                "model_id",
                "model_revision",
                "model_precision",
                "dim",
                "vector",
                "updated_at",
            ],
        )
        for forbidden in (
            "content",
            "text",
            "body",
            "reference_text",
            "full_text",
            "raw_text",
            "original_text",
        ):
            self.assertNotIn(forbidden, segment_columns)
        turn_columns = self._columns(index.path, "log_turns")
        self.assertEqual(
            turn_columns,
            ["host", "session_id", "turn_id", "scene_id", "ref_ids", "updated_at"],
        )
        term_columns = self._columns(index.path, "log_terms")
        self.assertEqual(term_columns, ["ref_id", "term_hash"])

    def test_v1_index_is_archived_and_rebuilt_as_v2(self) -> None:
        index = self._index()
        v1_path = index.path
        marker_fragment = "旧版派生缓存合成片段"
        old_pointer = make_log_pointer(marker_fragment, session="s-old", turn="1")
        old_ref = build_original_index_ref(old_pointer)
        old_json = json.dumps(old_pointer, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        connection = sqlite3.connect(str(v1_path))
        try:
            connection.execute(
                "CREATE TABLE log_index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE log_segments ("
                "ref_id TEXT PRIMARY KEY, pointer TEXT NOT NULL, scene_id TEXT, ts REAL, "
                "source TEXT NOT NULL DEFAULT 'dsh', sha256 TEXT NOT NULL, char_len INTEGER NOT NULL, "
                "model_id TEXT, model_revision TEXT, model_precision TEXT, dim INTEGER, "
                "vector TEXT, updated_at TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE log_terms (ref_id TEXT NOT NULL, term_hash TEXT NOT NULL, "
                "PRIMARY KEY (ref_id, term_hash))"
            )
            connection.execute(
                "INSERT INTO log_index_meta(key, value) VALUES ('schema_version', '1')"
            )
            connection.execute(
                "INSERT INTO log_index_meta(key, value) VALUES ('index_instance_id', 'v1-instance')"
            )
            connection.execute(
                "INSERT INTO log_segments(ref_id, pointer, scene_id, ts, source, sha256, char_len, "
                "updated_at) VALUES (?, ?, 'sc', 1.0, 'dsh', ?, ?, '2026-01-01T00:00:00+00:00')",
                (old_ref, old_json, old_pointer["sha256"], len(marker_fragment)),
            )
            connection.commit()
        finally:
            connection.close()
        # Opening must move the v1 cache aside (not delete it) and create v2.
        stats_before_open = index.peek_stats()
        self.assertEqual(stats_before_open["schema_version"], 1)
        self.assertEqual(stats_before_open["segments"], 1)
        connection = index.connect()
        try:
            meta = {
                str(row[0]): str(row[1])
                for row in connection.execute("SELECT key, value FROM log_index_meta").fetchall()
            }
            segments = connection.execute("SELECT COUNT(*) FROM log_segments").fetchone()[0]
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        finally:
            connection.close()
        self.assertEqual(meta["schema_version"], "2")
        self.assertNotEqual(meta["index_instance_id"], "v1-instance")
        self.assertEqual(int(segments), 0)
        self.assertIn("log_turns", tables)
        backup = v1_path.with_name(v1_path.name + ".v1.bak")
        self.assertTrue(backup.exists())
        backup_bytes = backup.read_bytes()
        self.assertIn(old_ref.encode("utf-8"), backup_bytes)
        self.assertNotIn(marker_fragment.encode("utf-8"), backup_bytes)
        # The rebuilt v2 file has no stale rows and its own instance id.
        self.assertEqual(index.instance_id, meta["index_instance_id"])
        self.assertEqual(index.count(), 0)

    # ---------------------------------------------------------------- upsert compatibility
    def test_upsert_keeps_legacy_shape_and_updates_turn_row(self) -> None:
        index = self._index()
        fragment = "唯一原文标记乙 LEGACY_UPSERT_93847"
        pointer = make_log_pointer(
            fragment,
            session="sess-meta",
            turn="7",
            start=5,
            extra={"message_id": "msg-ext-1", "ts": 1798588800.0},
        )
        result = index.upsert(
            pointer,
            fragment,
            scene_id="scene-a",
            ts=1798588800.0,
            vector=[1.0, 0.0],
            model_meta={
                "model_id": "fake",
                "model_revision": "r1",
                "model_precision": "fp32",
                "dim": 2,
            },
        )
        self.assertEqual(result["ref_id"], build_original_index_ref(pointer))
        self.assertTrue(result["has_vector"])
        entry = index.get(result["ref_id"])
        self.assertIsNotNone(entry)
        self.assertEqual(entry["pointer"]["message_id"], "msg-ext-1")
        self.assertEqual(entry["pointer"]["offset"], {"start": 5, "end": 5 + len(fragment)})
        self.assertEqual(entry["host"], "dsh")
        self.assertEqual(entry["session_id"], "sess-meta")
        self.assertEqual(entry["turn_id"], "7")
        turn = index.get_turn("dsh", "sess-meta", "7")
        self.assertIsNotNone(turn)
        self.assertEqual(turn["ref_ids"], [result["ref_id"]])
        self.assertEqual(turn["scene_id"], "scene-a")
        # Re-upserting the same pointer never duplicates segment/term rows.
        index.upsert(pointer, fragment, scene_id="scene-a", ts=1798588800.0, vector=[1.0, 0.0])
        self.assertEqual(index.count(), 1)
        terms = self._fetch(index.path, "SELECT COUNT(*) FROM log_terms")[0][0]
        self.assertEqual(terms, len(set(keyword_token_hashes(fragment))))
        self.assertEqual(
            self._fetch(index.path, "SELECT COUNT(*) FROM log_turns")[0][0], 1
        )
        data = index.path.read_bytes()
        self.assertNotIn(b"LEGACY_UPSERT_93847", data)
        self.assertNotIn("唯一原文标记乙".encode("utf-8"), data)
        hashes = [row[0] for row in self._fetch(index.path, "SELECT term_hash FROM log_terms")]
        self.assertTrue(hashes)
        self.assertTrue(all(len(item) == 64 for item in hashes))

    def test_keyword_semantic_time_queries_unchanged(self) -> None:
        index = self._index()
        now = 1798588800.0
        f1 = "量子记忆的原理说明"
        f2 = "无关的烹饪菜谱"
        f3 = "较早的量子记录"
        p1 = make_log_pointer(f1, session="s", turn="1")
        p2 = make_log_pointer(f2, session="s", turn="2")
        p3 = make_log_pointer(f3, session="s", turn="3")
        index.upsert(p1, f1, scene_id="sc", ts=now, vector=[1.0, 0.0])
        index.upsert(p2, f2, scene_id="sc", ts=now - 5 * 86400, vector=[0.0, 1.0])
        index.upsert(p3, f3, scene_id="sc", ts=now - 40 * 86400, vector=[0.9, 0.1])
        keyword = index.search_keyword("量子记忆", scene_ids=["sc"])
        self.assertEqual([hit["ref_id"] for hit in keyword], [build_original_index_ref(p1)])
        self.assertGreater(keyword[0]["keyword_score"], 0.9)
        semantic = index.search_semantic([1.0, 0.0], scene_ids=["sc"], min_similarity=0.5)
        self.assertEqual(
            [hit["ref_id"] for hit in semantic],
            [build_original_index_ref(p1), build_original_index_ref(p3)],
        )
        time_hits = index.search_time(
            scene_ids=["sc"], after=now - 10 * 86400, before=now
        )
        self.assertEqual(
            [hit["ref_id"] for hit in time_hits],
            [build_original_index_ref(p1), build_original_index_ref(p2)],
        )
        self.assertEqual(index.search_keyword("量子", scene_ids=["other"]), [])
        self.assertEqual(
            [entry["ref_id"] for entry in index.list_entries(scene_ids=["sc"])],
            sorted(build_original_index_ref(p) for p in (p1, p2, p3)),
        )

    def test_upsert_rejects_hash_and_span_mismatch(self) -> None:
        index = self._index()
        fragment = "原始片段"
        pointer = make_log_pointer(fragment, session="s", turn="t")
        with self.assertRaises(RetrievalError) as ctx:
            index.upsert(pointer, "原始片断")
        self.assertEqual(ctx.exception.code, "reference_hash_mismatch")
        with self.assertRaises(RetrievalError) as ctx:
            index.upsert({**pointer, "sha256": "0" * 64}, "原始片段")
        self.assertEqual(ctx.exception.code, "reference_hash_mismatch")
        with self.assertRaises(RetrievalError) as ctx:
            index.upsert(pointer, "原始片段多出来的")
        self.assertEqual(ctx.exception.code, "reference_pointer_out_of_range")
        self.assertEqual(index.count(), 0)

    # ---------------------------------------------------------------- replace_turn
    def test_replace_turn_replaces_all_old_rows_atomically(self) -> None:
        index = self._index()
        old_text = "旧的整轮原文片段 旧标记"
        new_text = "新的整轮原文片段 新标记"
        old_pointer = make_log_pointer(old_text, session="s", turn="1")
        new_pointer = make_log_pointer(new_text, session="s", turn="1")
        old_ref = build_original_index_ref(old_pointer)
        new_ref = build_original_index_ref(new_pointer)
        first = index.replace_turn(
            "dsh", "s", "1", scene_id="sc", rows=_rows((old_pointer, old_text)), ts=10.0
        )
        self.assertEqual(first["segments"], 1)
        self.assertEqual(first["removed"], 0)
        self.assertEqual(first["ref_ids"], [old_ref])
        self.assertEqual([h["ref_id"] for h in index.search_keyword("旧的", scene_ids=["sc"])], [old_ref])
        old_terms = self._fetch(
            index.path, "SELECT COUNT(*) FROM log_terms WHERE ref_id = ?", (old_ref,)
        )[0][0]
        self.assertGreater(old_terms, 0)
        second = index.replace_turn(
            "dsh", "s", "1", scene_id="sc", rows=_rows((new_pointer, new_text)), ts=20.0
        )
        self.assertEqual(second["segments"], 1)
        self.assertEqual(second["removed"], 1)
        self.assertEqual(second["ref_ids"], [new_ref])
        self.assertIsNone(index.get(old_ref))
        self.assertIsNotNone(index.get(new_ref))
        self.assertEqual(
            self._fetch(index.path, "SELECT COUNT(*) FROM log_terms WHERE ref_id = ?", (old_ref,))[0][0],
            0,
        )
        self.assertEqual(
            self._fetch(index.path, "SELECT COUNT(*) FROM log_segments WHERE ref_id = ?", (old_ref,))[0][0],
            0,
        )
        self.assertEqual(index.search_keyword("旧的", scene_ids=["sc"]), [])
        self.assertEqual(
            [h["ref_id"] for h in index.search_keyword("新的", scene_ids=["sc"])], [new_ref]
        )
        turn = index.get_turn("dsh", "s", "1")
        self.assertEqual(turn["ref_ids"], [new_ref])
        self.assertEqual(index.count(), 1)

    def test_replace_turn_dedupes_repeated_pointer_segment_and_terms(self) -> None:
        index = self._index()
        text = "重复指针合成片段"
        pointer = make_log_pointer(text, session="s", turn="1")
        row = _rows((pointer, text))[0]
        result = index.replace_turn("dsh", "s", "1", scene_id="sc", rows=[row, dict(row), dict(row)])
        ref = build_original_index_ref(pointer)
        self.assertEqual(result["segments"], 1)
        self.assertEqual(result["ref_ids"], [ref])
        self.assertEqual(index.count(), 1)
        self.assertEqual(
            self._fetch(index.path, "SELECT COUNT(*) FROM log_terms WHERE ref_id = ?", (ref,))[0][0],
            len(set(keyword_token_hashes(text))),
        )

    def test_replace_turn_failure_rolls_back_everything(self) -> None:
        index = self._index()
        old_text = "回滚前整轮原文"
        old_pointer = make_log_pointer(old_text, session="s", turn="1")
        old_ref = build_original_index_ref(old_pointer)
        index.replace_turn(
            "dsh", "s", "1", scene_id="sc", rows=_rows((old_pointer, old_text)), ts=1.0
        )
        old_terms = self._fetch(
            index.path, "SELECT COUNT(*) FROM log_terms WHERE ref_id = ?", (old_ref,)
        )[0][0]
        new_ok_text = "回滚事务中第一条"
        new_bad_text = "回滚事务中第二条"
        p_ok = make_log_pointer(new_ok_text, session="s", turn="1")
        p_bad = make_log_pointer(new_bad_text, session="s", turn="1")
        bad_ref = build_original_index_ref(p_bad)
        rows = _rows((p_ok, new_ok_text), (p_bad, new_bad_text))
        # Inject a mid-transaction SQLite failure after the first new row has
        # been written; the whole turn replacement must roll back.
        connection = sqlite3.connect(str(index.path))
        try:
            connection.execute(
                "CREATE TRIGGER t1855_fail_second_term BEFORE INSERT ON log_terms "
                "WHEN NEW.ref_id = '%s' BEGIN SELECT RAISE(ABORT, 'injected term failure'); END"
                % bad_ref
            )
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(sqlite3.IntegrityError):
            index.replace_turn("dsh", "s", "1", scene_id="sc", rows=rows, ts=2.0)
        # Old segment, terms and log_turns row survive untouched; new rows never appear.
        self.assertIsNotNone(index.get(old_ref))
        self.assertIsNone(index.get(build_original_index_ref(p_ok)))
        self.assertIsNone(index.get(build_original_index_ref(p_bad)))
        self.assertEqual(
            self._fetch(index.path, "SELECT COUNT(*) FROM log_terms WHERE ref_id = ?", (old_ref,))[0][0],
            old_terms,
        )
        self.assertEqual(index.get_turn("dsh", "s", "1")["ref_ids"], [old_ref])
        self.assertEqual(index.count(), 1)

    def test_replace_turn_refuses_to_overwrite_another_turn(self) -> None:
        index = self._index()
        text = "跨轮冲突合成片段"
        pointer = make_log_pointer(text, session="s", turn="1")
        ref = build_original_index_ref(pointer)
        index.connect().close()
        connection = sqlite3.connect(str(index.path))
        try:
            connection.execute(
                "INSERT INTO log_segments(ref_id, pointer, host, session_id, turn_id, scene_id, ts, "
                "source, sha256, char_len, updated_at) VALUES (?, ?, 'dsh', 's', '9', 'sc', 1.0, "
                "'dsh', ?, ?, '2026-01-01T00:00:00+00:00')",
                (
                    ref,
                    json.dumps(pointer, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    pointer["sha256"],
                    len(text),
                ),
            )
            connection.execute(
                "INSERT INTO log_turns(host, session_id, turn_id, scene_id, ref_ids, updated_at) "
                "VALUES ('dsh', 's', '9', 'sc', ?, '2026-01-01T00:00:00+00:00')",
                (json.dumps([ref]),),
            )
            connection.commit()
        finally:
            connection.close()
        result = index.replace_turn(
            "dsh", "s", "1", scene_id="sc", rows=_rows((pointer, text))
        )
        self.assertEqual(result["segments"], 0)
        self.assertEqual(
            [item["code"] for item in result["failed"]], ["log_reference_conflict"]
        )
        self.assertEqual(result["ref_ids"], [])
        self.assertEqual(index.get_turn("dsh", "s", "9")["ref_ids"], [ref])
        self.assertIsNotNone(index.get(ref))
        self.assertEqual(index.get_turn("dsh", "s", "1")["ref_ids"], [])

    # ---------------------------------------------------------------- delete/list/stats
    def test_delete_session_only_derives_and_is_idempotent(self) -> None:
        index = self._index()
        text1 = "会话一合成原文"
        text2 = "会话二合成原文"
        p1 = make_log_pointer(text1, session="sess-a", turn="1")
        p2 = make_log_pointer(text2, session="sess-b", turn="1")
        index.replace_turn("dsh", "sess-a", "1", scene_id="sc", rows=_rows((p1, text1)))
        index.replace_turn("dsh", "sess-b", "1", scene_id="sc", rows=_rows((p2, text2)))
        terms_a = self._fetch(
            index.path,
            "SELECT COUNT(*) FROM log_terms WHERE ref_id = ?",
            (build_original_index_ref(p1),),
        )[0][0]
        removed = index.delete_session("dsh", "sess-a")
        self.assertEqual(removed["removed_segments"], 1)
        self.assertEqual(removed["removed_turns"], 1)
        self.assertEqual(removed["removed_terms"], terms_a)
        self.assertIsNone(index.get(build_original_index_ref(p1)))
        self.assertIsNone(index.get_turn("dsh", "sess-a", "1"))
        self.assertIsNotNone(index.get(build_original_index_ref(p2)))
        self.assertEqual(index.get_turn("dsh", "sess-b", "1")["ref_ids"], [build_original_index_ref(p2)])
        self.assertEqual(index.count(), 1)
        again = index.delete_session("dsh", "sess-a")
        self.assertEqual(
            again, {"removed_segments": 0, "removed_turns": 0, "removed_terms": 0}
        )
        self.assertEqual(
            index.delete_session("dsh", "never-existed"),
            {"removed_segments": 0, "removed_turns": 0, "removed_terms": 0},
        )
        # Purging a session on a non-existent index never creates a file.
        fresh = self._index()
        self.assertEqual(
            fresh.delete_session("dsh", "sess-a"),
            {"removed_segments": 0, "removed_turns": 0, "removed_terms": 0},
        )
        self.assertFalse(fresh.path.exists())

    def test_list_sessions_and_get_turn_summaries(self) -> None:
        index = self._index()
        self.assertEqual(index.list_sessions(), [])
        self.assertIsNone(index.get_turn("dsh", "s", "1"))
        text1 = "会话列表甲"
        text2 = "会话列表乙"
        p1 = make_log_pointer(text1, session="sess-a", turn="1")
        p2 = make_log_pointer(text2, session="sess-b", turn="2")
        index.replace_turn("dsh", "sess-a", "1", scene_id="sc-a", rows=_rows((p1, text1)))
        index.replace_turn("dsh", "sess-b", "2", scene_id="sc-b", rows=_rows((p2, text2)))
        sessions = index.list_sessions()
        self.assertEqual([item["session"] for item in sessions], ["sess-a", "sess-b"])
        self.assertEqual(sessions[0]["segments"], 1)
        self.assertEqual(sessions[0]["turns"], 1)
        self.assertEqual(sessions[0]["scene_ids"], ["sc-a"])
        self.assertGreater(sessions[0]["terms"], 0)
        self.assertEqual(index.list_sessions(host="other"), [])
        turn = index.get_turn("dsh", "sess-a", "1")
        self.assertEqual(turn["scene_id"], "sc-a")
        self.assertEqual(turn["ref_ids"], [build_original_index_ref(p1)])

    def test_peek_stats_is_read_only_and_replace_all_rotates_instance(self) -> None:
        index = self._index()
        stats = index.peek_stats()
        self.assertEqual(stats["schema_version"], 2)
        self.assertIsNone(stats["instance_id"])
        self.assertEqual(stats["segments"], 0)
        self.assertFalse(index.path.exists())
        text = "重建轮换实例合成片段"
        pointer = make_log_pointer(text, session="s", turn="1")
        index.replace_turn("dsh", "s", "1", scene_id="sc", rows=_rows((pointer, text)))
        instance1 = index.instance_id
        stats = index.peek_stats()
        self.assertEqual(stats["instance_id"], instance1)
        self.assertEqual(stats["segments"], 1)
        self.assertEqual(stats["sessions"], 1)
        self.assertEqual(stats["turns"], 1)
        rebuilt = index.replace_all(
            [{"pointer": pointer, "scene_id": "sc", "ts": 1.0, "source": "dsh"}],
            read_text=lambda p: text,
        )
        instance2 = index.instance_id
        self.assertNotEqual(instance1, instance2)
        self.assertEqual(rebuilt["instance_id"], instance2)
        self.assertEqual(rebuilt["indexed"], 1)
        self.assertEqual(rebuilt["failed"], [])
        self.assertEqual(rebuilt["count"], 1)
        self.assertEqual(index.get_turn("dsh", "s", "1")["ref_ids"], [build_original_index_ref(pointer)])
        # replace_all reports readback failures and never fakes rows.
        bad_pointer = make_log_pointer(text, session="s", turn="2")
        rebuilt_bad = index.replace_all(
            [{"pointer": bad_pointer, "scene_id": "sc", "source": "dsh"}],
            read_text=lambda p: "不匹配的回读文本",
        )
        self.assertEqual(rebuilt_bad["indexed"], 0)
        self.assertEqual(rebuilt_bad["failed"][0]["code"], "reference_pointer_out_of_range")
        self.assertEqual(index.count(), 0)

    # ---------------------------------------------------------------- shared fixture / privacy
    def test_shared_lc_fixture_ref_and_codepoint_offsets_match_python(self) -> None:
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(fixture["host"], "dsh")
        fragments = 0
        for case in fixture["fragment_cases"]:
            turn_text = case["turnText"]
            for expected in case["expected"]:
                pointer = expected["pointer"]
                text = expected["text"]
                start = pointer["offset"]["start"]
                end = pointer["offset"]["end"]
                self.assertEqual(len(text), end - start, case["name"])
                self.assertEqual(turn_text[start:end], text, case["name"])
                # Python str indices are Unicode code points; SHA covers UTF-8 bytes.
                self.assertEqual(sha256_hex(text), pointer["sha256"], case["name"])
                self.assertEqual(build_original_index_ref(pointer), expected["ref_id"], case["name"])
                built = make_log_pointer(
                    text,
                    host=pointer["host"],
                    session=pointer["session"],
                    turn=pointer["turn"],
                    start=start,
                )
                self.assertEqual(built["sha256"], pointer["sha256"], case["name"])
                self.assertEqual(built["offset"], pointer["offset"], case["name"])
                self.assertEqual(build_original_index_ref(built), expected["ref_id"], case["name"])
                fragments += 1
        self.assertEqual(fragments, 25)
        ref_id_cases = fixture["ref_id"]
        self.assertEqual(
            build_original_index_ref(ref_id_cases["base_pointer"]),
            ref_id_cases["base_ref_id"],
        )
        for variant in ref_id_cases["independence_variants"]:
            self.assertEqual(
                build_original_index_ref(variant["pointer"]), variant["expected_ref_id"]
            )
        for variant in ref_id_cases["sensitive_variants"]:
            self.assertEqual(
                build_original_index_ref(variant["pointer"]), variant["expected_ref_id"]
            )

    def test_no_original_fulltext_sentinel_in_index(self) -> None:
        index = self._index()
        marker = "PRIVACY_SENTINEL_T1855_ORIGINAL_ONLY_5521"
        text = f"中文原文标记 {marker} 尾"
        pointer = make_log_pointer(text, session="s", turn="1")
        index.replace_turn(
            "dsh", "s", "1", scene_id="sc", rows=_rows((pointer, text)), ts=1.0
        )
        self.assertEqual(index.count(), 1)
        data = index.path.read_bytes()
        self.assertNotIn(marker.encode("utf-8"), data)
        self.assertNotIn("中文原文标记".encode("utf-8"), data)
        self.assertNotIn("原 文 标 记".encode("utf-8"), data)
        meta = self._fetch(index.path, "SELECT key, value FROM log_index_meta")
        for key, value in meta:
            self.assertNotIn(marker, str(value))
            self.assertNotIn("中文原文标记", str(value))
            self.assertNotIn("/", str(key))
        all_columns = (
            self._columns(index.path, "log_segments")
            + self._columns(index.path, "log_turns")
            + self._columns(index.path, "log_terms")
            + self._columns(index.path, "log_index_meta")
        )
        for forbidden in ("content", "text", "body", "raw_text", "original_text"):
            self.assertNotIn(forbidden, all_columns)


if __name__ == "__main__":
    unittest.main()
