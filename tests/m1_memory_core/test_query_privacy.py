"""D3 privacy: retrieval query cache/observations never persist raw query text.

Covers new-write sanitization, process-local query context for same-process
T10/P-link drill side effects, explicit degradation after restart/LRU eviction,
read-only zero-side-effect queries, idempotent legacy migration (including WAL
and SQLite free pages), and untouched memory/index/feedback artifacts.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.retrieval import RetrievalError, RetrievalService, build_original_index_ref
from m1_memory_core.retrieval.cache import DerivedCache
from m1_memory_core.retrieval.cache import (
    ACTION_PAYLOAD_SCHEMA,
    OBSERVATION_SCHEMA_VERSION,
    element_fingerprint,
    migrate_query_privacy_artifacts,
    observation_term_fingerprint,
    query_fingerprint,
    rewrite_fingerprint,
    sanitize_action_payload,
    sanitize_query_observation,
    term_fingerprint,
)
from m1_memory_core.retrieval.text import extract_terms
from tests.m1_memory_core.retrieval_test_support import (
    FakeFeedbackPort,
    FakeHostReader,
    make_pointer,
    make_reference_node,
    make_stack,
)

BASE_OVERRIDES = {"search.semantic.enabled": False}


class RecordingTermsPort:
    def __init__(self) -> None:
        self.requests: list[dict] = []

    def request_writeback(self, request: dict) -> dict:
        self.requests.append(dict(request))
        return {
            "enabled": True,
            "skipped": False,
            "round_kind": request["round_kind"],
            "query_round_id": request["query_round_id"],
            "terms": [],
            "node_ids": [],
        }


class RecordingLinkPort:
    def __init__(self) -> None:
        self.requests: list = []

    def request_p_link(self, request) -> dict:
        self.requests.append(request)
        return {"ok": True}


def marker_hits(root: Path, marker: str) -> list[str]:
    raw = marker.encode("utf-8")
    hits: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if raw in data:
            hits.append(path.relative_to(root).as_posix())
    return hits


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def add_reference_node(stack, *, reader: FakeHostReader, reference_text: str):
    reader.put("dsh", "t1", reference_text)
    pointer = make_pointer(reference_text, session="dsh", turn="t1")
    return make_reference_node(
        stack.engine,
        title="量子记忆 隐私链路节点",
        body="量子记忆 的沉淀正文",
        reference_text=reference_text,
        pointer=pointer,
        scene_id=stack.scene_id,
    )


def install_service(stack, *, reader=None, terms_port=None, link_port=None, feedback_port=None):
    stack.service = RetrievalService(
        stack.engine,
        stack.settings,
        host_reader=reader,
        terms_port=terms_port,
        link_port=link_port,
        feedback_port=feedback_port,
        clock=stack.clock,
    )
    return stack


class NewWritePrivacyTests(unittest.TestCase):
    def test_new_query_persists_only_fingerprints_and_disk_has_no_marker(self) -> None:
        stack = make_stack(self, overrides=BASE_OVERRIDES)
        marker = "PRIVD3-NEW-WRITE-7f3a9b"
        query = f"{marker} 这是唯一原文全文片段 测试词"
        env = stack.service.query(stack.scene_id, query, session_id="sess-priv-1")
        self.assertIsInstance(env["query_id"], str)
        connection = sqlite3.connect(str(stack.service.cache_path))
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                "SELECT * FROM query_actions WHERE query_id = ?", (env["query_id"],)
            ).fetchone()
        finally:
            connection.close()
        self.assertIsNotNone(row)
        payload = json.loads(row["payload"])
        self.assertEqual(row["scene_id"], stack.scene_id)
        self.assertEqual(row["session_id"], "sess-priv-1")
        self.assertNotIn("query_text", payload)
        self.assertNotIn("query_terms", payload)
        self.assertEqual(payload["payload_schema"], ACTION_PAYLOAD_SCHEMA)
        self.assertEqual(payload["query_fingerprint"], query_fingerprint(query))
        self.assertEqual(
            payload["query_fingerprint"]["hash"],
            hashlib.sha256(
                b"knowu.retrieval.query.v1\x00" + query.encode("utf-8")
            ).hexdigest(),
        )
        self.assertEqual(payload["query_fingerprint"]["length"], len(query))
        self.assertEqual(
            payload["query_fingerprint"]["utf8_bytes"], len(query.encode("utf-8"))
        )
        terms = list(extract_terms(query))
        self.assertEqual(payload["query_terms_count"], len(terms))
        self.assertEqual(
            payload["query_terms_fingerprints"],
            [term_fingerprint(term) for term in terms],
        )
        for key in (
            "modes_requested",
            "modes_used",
            "degraded",
            "degraded_level",
            "degraded_from",
            "degraded_reason_code",
            "top_k",
            "matches",
            "exposure_ids",
            "p_link_requested",
        ):
            self.assertIn(key, payload)
        self.assertNotIn(marker, row["payload"])
        self.assertNotIn(marker, json.dumps(stack.service.query_opt_observations(), ensure_ascii=False))

        log_path = stack.engine.logs_dir / "query-opt-observations.jsonl"
        log_records = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(log_records), 1)
        record = log_records[0]
        self.assertEqual(record["schema_version"], OBSERVATION_SCHEMA_VERSION)
        self.assertEqual(record["query_id"], env["query_id"])
        self.assertEqual(record["query"]["hash"], query_fingerprint(query)["hash"])
        self.assertIn(observation_term_fingerprint(query)["hash"], record["terms"]["hashes"])
        self.assertTrue(any(item["present"] for item in record["elements"].values()))
        self.assertGreaterEqual(record["rewrites"]["count"], 0)
        self.assertNotIn(marker, json.dumps(record, ensure_ascii=False))
        self.assertEqual(marker_hits(stack.root, marker), [])

    def test_observation_metadata_matches_domain_separated_fingerprints(self) -> None:
        observation = sanitize_query_observation(
            {
                "query_id": "qid_test",
                "mode": "active",
                "observed_at": "2027-01-01T00:00:00+00:00",
                "elements": {"意图": "帮我检索", "动作": None, "风险": ""},
                "rewrites": ["帮我检索", "蓝色笔记本"],
                "terms": ["完整查询", "帮我检索"],
            },
            query="完整查询",
        )
        self.assertEqual(observation["schema_version"], 2)
        self.assertEqual(observation["query"], query_fingerprint("完整查询"))
        self.assertEqual(
            observation["elements"]["意图"],
            {
                "present": True,
                "hash": element_fingerprint("帮我检索")["hash"],
                "length": element_fingerprint("帮我检索")["length"],
            },
        )
        self.assertEqual(
            observation["elements"]["动作"],
            {"present": False, "hash": None, "length": 0},
        )
        self.assertFalse(observation["elements"]["风险"]["present"])
        self.assertEqual(observation["rewrites"]["count"], 2)
        self.assertEqual(
            observation["rewrites"]["hashes"],
            [rewrite_fingerprint("帮我检索")["hash"], rewrite_fingerprint("蓝色笔记本")["hash"]],
        )
        self.assertEqual(observation["terms"]["lengths"], [4, 4])
        self.assertEqual(
            observation["terms"]["hashes"],
            [observation_term_fingerprint("完整查询")["hash"], observation_term_fingerprint("帮我检索")["hash"]],
        )
        self.assertEqual(
            sanitize_query_observation(observation), observation
        )

    def test_same_process_read_node_keeps_t10_and_p_link(self) -> None:
        reader = FakeHostReader()
        terms_port = RecordingTermsPort()
        link_port = RecordingLinkPort()
        stack = make_stack(
            self,
            overrides=BASE_OVERRIDES,
            host_reader=reader,
        )
        install_service(stack, reader=reader, terms_port=terms_port, link_port=link_port)
        reference_text = "参考原文片段ABC"
        node = add_reference_node(stack, reader=reader, reference_text=reference_text)
        env = stack.service.query(stack.scene_id, "量子 记忆", session_id="sess-1")
        self.assertIn(node.id, [item["node_id"] for item in env["matches"]])
        self.assertEqual(len(terms_port.requests), 1)
        self.assertEqual(terms_port.requests[0]["query"], "量子 记忆")
        self.assertEqual(terms_port.requests[0]["round_kind"], "first")

        detail = stack.service.read_node(node.id, query_id=env["query_id"])
        self.assertEqual(detail["retrieval_tier"], "full")
        self.assertEqual(detail["content"]["reference_text"], reference_text)
        self.assertFalse(detail["term_writeback"]["skipped"])
        self.assertEqual(detail["term_writeback"]["round_kind"], "full")
        self.assertEqual(detail["term_writeback"]["query_round_id"], f"{env['query_id']}:full")
        self.assertEqual(len(link_port.requests), 1)
        self.assertEqual(
            tuple(link_port.requests[0].keyword_terms),
            tuple(extract_terms("量子 记忆")),
        )
        self.assertEqual(len(terms_port.requests), 2)
        self.assertEqual(terms_port.requests[1]["query"], "量子 记忆")
        self.assertEqual(terms_port.requests[1]["round_kind"], "full")
        self.assertNotIn("p_link", detail)
        # read_node updated the action payload; it must remain sanitized.
        connection = sqlite3.connect(str(stack.service.cache_path))
        try:
            raw = connection.execute(
                "SELECT payload FROM query_actions WHERE query_id = ?",
                (env["query_id"],),
            ).fetchone()[0]
        finally:
            connection.close()
        payload = json.loads(raw)
        self.assertEqual(payload["payload_schema"], ACTION_PAYLOAD_SCHEMA)
        self.assertEqual(payload["p_link_requested"], [node.id])
        self.assertNotIn("query_text", payload)
        self.assertNotIn("query_terms", payload)
        self.assertNotIn("量子 记忆", raw)

    def test_restart_degrades_explicitly_and_keeps_feedback_identity(self) -> None:
        reader = FakeHostReader()
        old_terms = RecordingTermsPort()
        old_link = RecordingLinkPort()
        stack = make_stack(
            self,
            overrides=BASE_OVERRIDES,
            host_reader=reader,
        )
        install_service(stack, reader=reader, terms_port=old_terms, link_port=old_link)
        reference_text = "重启降级参考片段"
        node = add_reference_node(stack, reader=reader, reference_text=reference_text)
        env = stack.service.query(stack.scene_id, "量子 记忆", session_id="sess-restart")
        self.assertEqual(len(old_terms.requests), 1)
        self.assertEqual(old_link.requests, [])

        new_terms = RecordingTermsPort()
        new_link = RecordingLinkPort()
        restarted = RetrievalService(
            stack.engine,
            stack.settings,
            host_reader=reader,
            terms_port=new_terms,
            link_port=new_link,
            feedback_port=FakeFeedbackPort(),
            clock=stack.clock,
        )
        self.assertEqual(restarted.query_opt_observations(), [])
        detail = restarted.read_node(node.id, query_id=env["query_id"])
        self.assertEqual(detail["retrieval_tier"], "full")
        self.assertEqual(detail["content"]["reference_text"], reference_text)
        self.assertEqual(detail["content"]["body"], "量子记忆 的沉淀正文")
        self.assertEqual(
            detail["term_writeback"],
            {"enabled": True, "skipped": True, "reason": "query_context_unavailable"},
        )
        self.assertEqual(
            detail["p_link"],
            {"enabled": True, "skipped": True, "reason": "query_context_unavailable"},
        )
        self.assertEqual(new_terms.requests, [])
        self.assertEqual(new_link.requests, [])
        observations = restarted.observations()
        self.assertEqual(observations["term_writeback_context_unavailable"], 1)
        self.assertEqual(observations["p_link_context_unavailable"], 1)
        self.assertEqual(observations["term_writeback_failures"], 0)
        self.assertEqual(observations["p_link_failures"], 0)
        pending = restarted.get_pending_feedback(query_id=env["query_id"])
        self.assertEqual(pending["query_id"], env["query_id"])
        self.assertIn(node.id, pending["shown_ids"])
        receipt = restarted.submit_feedback(
            {
                "scene_id": stack.scene_id,
                "query_id": env["query_id"],
                "used": [node.id],
                "evidence": "restart feedback attribution",
            }
        )
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["recorded"]["used"], 1)

    def test_lru_eviction_and_expiry_drop_context_without_faking_query(self) -> None:
        reader = FakeHostReader()
        terms_port = RecordingTermsPort()
        link_port = RecordingLinkPort()
        stack = make_stack(
            self,
            overrides=BASE_OVERRIDES,
            host_reader=reader,
        )
        install_service(stack, reader=reader, terms_port=terms_port, link_port=link_port)
        node = add_reference_node(stack, reader=reader, reference_text="LRU 参考原文")
        stack.service._query_context_limit = 2
        qids = [
            stack.service.query(stack.scene_id, "量子 记忆")["query_id"]
            for _ in range(3)
        ]
        self.assertIsNone(stack.service._query_context(qids[0]))
        self.assertIsNotNone(stack.service._query_context(qids[1]))
        self.assertIsNotNone(stack.service._query_context(qids[2]))
        first_read = stack.service.read_node(node.id, query_id=qids[0])
        self.assertEqual(first_read["term_writeback"]["reason"], "query_context_unavailable")
        self.assertEqual(first_read["p_link"]["reason"], "query_context_unavailable")
        self.assertEqual(link_port.requests, [])
        full_requests = [item for item in terms_port.requests if item["round_kind"] == "full"]
        self.assertEqual(full_requests, [])
        # The most recent context is still available for the same-process drill.
        recent_read = stack.service.read_node(node.id, query_id=qids[2])
        self.assertFalse(recent_read["term_writeback"]["skipped"])
        self.assertEqual(len(link_port.requests), 1)
        self.assertEqual(len([item for item in terms_port.requests if item["round_kind"] == "full"]), 1)
        # TTL: once the action window passes, the context is gone as well.
        stack.clock.advance(seconds=stack.settings.action_window_seconds + 1)
        self.assertIsNone(stack.service._query_context(qids[2]))
        with self.assertRaises(RetrievalError) as error:
            stack.service.read_node(node.id, query_id=qids[2])
        self.assertEqual(error.exception.code, "query_id_expired")

    def test_read_only_query_writes_no_action_or_observation(self) -> None:
        stack = make_stack(self, overrides=BASE_OVERRIDES)
        marker = "PRIVD3-READONLY-3b8c"
        result = stack.service.query(stack.scene_id, f"{marker} 只读查询", read_only=True)
        self.assertIsNone(result["query_id"])
        log_path = stack.engine.logs_dir / "query-opt-observations.jsonl"
        self.assertFalse(log_path.exists())
        connection = sqlite3.connect(str(stack.service.cache_path))
        try:
            actions = connection.execute("SELECT COUNT(*) FROM query_actions").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(actions, 0)
        self.assertEqual(marker_hits(stack.root, marker), [])
        self.assertEqual(stack.service.query_opt_observations(), [])
        normal = stack.service.query(stack.scene_id, f"{marker} 普通查询")
        self.assertIsNotNone(normal["query_id"])
        again = stack.service.query(stack.scene_id, f"{marker} 只读查询", read_only=True)
        self.assertIsNone(again["query_id"])
        connection = sqlite3.connect(str(stack.service.cache_path))
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM query_actions").fetchone()[0], 1)
        finally:
            connection.close()
        self.assertEqual(len(log_path.read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(marker_hits(stack.root, marker), [])

    def test_many_new_queries_stay_bounded_and_marker_free(self) -> None:
        stack = make_stack(self, overrides=BASE_OVERRIDES)
        marker = "PRIVD3-BULK-0c7e"
        for index in range(25):
            stack.service.query(
                stack.scene_id,
                f"{marker}-{index:03d} 查询原文片段 唯一标记 {index}",
                session_id=f"bulk-{index}",
            )
        self.assertEqual(marker_hits(stack.root, marker), [])
        log_path = stack.engine.logs_dir / "query-opt-observations.jsonl"
        lines = [line for line in log_path.read_text(encoding="utf-8").splitlines() if line]
        self.assertEqual(len(lines), 25)
        self.assertTrue(all(len(line.encode("utf-8")) < 4096 for line in lines))
        connection = sqlite3.connect(str(stack.service.cache_path))
        try:
            payloads = [
                row[0]
                for row in connection.execute("SELECT payload FROM query_actions").fetchall()
            ]
        finally:
            connection.close()
        self.assertEqual(len(payloads), 25)
        self.assertTrue(all(len(item) < 4096 for item in payloads))


class LegacyMigrationTests(unittest.TestCase):
    MARKER = "PRIVD3-LEGACY-MARKER-9c1f"

    def _legacy_payload(
        self,
        *,
        query: str,
        terms: list[str],
        exposure_ids: list[str],
        matches: dict,
    ) -> dict:
        return {
            "modes_requested": ["keyword"],
            "modes_used": ["keyword"],
            "degraded": False,
            "degraded_level": "L0",
            "degraded_from": [],
            "degraded_reason_code": None,
            "top_k": 5,
            "matches": matches,
            "exposure_ids": exposure_ids,
            "query_terms": terms,
            "query_text": query,
            "p_link_requested": [],
            "non_sensitive_extra": {"keep": [1, 2, 3], "label": "保留字段"},
        }

    def _build_fixture(self):
        reader = FakeHostReader()
        stack = make_stack(self, overrides=BASE_OVERRIDES, host_reader=reader)
        reference_text = "迁移保留参考原文片段"
        node = add_reference_node(stack, reader=reader, reference_text=reference_text)
        now = stack.clock.now().timestamp()
        connection = DerivedCache(stack.service.cache_path, 5000).connect()
        connection.close()
        valid_qid = "qid_" + "1" * 32
        big_qid = "qid_" + "2" * 32
        expired_qid = "qid_" + "3" * 32
        corrupt_qid = "qid_" + "4" * 32
        small_query = "量子 记忆"
        big_query = (self.MARKER + " 原文溢出页") * 2000
        matches = {
            node.id: {
                "score": 0.9,
                "hit_channels": ["keyword"],
                "hit_sources": ["fts"],
                "score_components": {"keyword": 0.9},
            }
        }
        valid_payload = self._legacy_payload(
            query=small_query,
            terms=["量子", "记忆"],
            exposure_ids=[node.id],
            matches=matches,
        )
        big_payload = self._legacy_payload(
            query=big_query,
            terms=[self.MARKER, "片段"],
            exposure_ids=[],
            matches={},
        )
        expired_payload = self._legacy_payload(
            query=self.MARKER + " 过期查询",
            terms=[self.MARKER],
            exposure_ids=[],
            matches={},
        )
        rows = [
            (valid_qid, stack.scene_id, "sess-legacy", now - 5, now + 900, json.dumps(valid_payload, ensure_ascii=False)),
            (big_qid, stack.scene_id, "sess-legacy", now - 5, now + 900, json.dumps(big_payload, ensure_ascii=False)),
            (expired_qid, stack.scene_id, "sess-legacy", now - 20, now - 1, json.dumps(expired_payload, ensure_ascii=False)),
            (corrupt_qid, stack.scene_id, "sess-legacy", now - 5, now + 900, '{"query_text": "' + self.MARKER + '" broken'),
        ]
        connection = sqlite3.connect(str(stack.service.cache_path))
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                connection.executemany(
                    "INSERT INTO query_actions(query_id, scene_id, session_id, created_at, expires_at, payload) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    rows,
                )
                connection.execute(
                    "INSERT INTO exposure_receipts(rcpt, query_id, scene_id, session_id, created_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    ("rcpt_legacy_1", valid_qid, stack.scene_id, "sess-legacy", now - 5, now + 900),
                )
                connection.execute(
                    "INSERT INTO query_pending(query_id, node_id, read_at) VALUES (?, ?, ?)",
                    (valid_qid, node.id, now - 1),
                )
                connection.execute(
                    "INSERT INTO feedback_receipts(idem_key, scene_key, created_at, expires_at, receipt) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        "idem_legacy_key_0001",
                        stack.scene_id,
                        now - 5,
                        now + 900,
                        json.dumps({"ok": True, "recorded": {"used": 1}}),
                    ),
                )
            original_rows = {
                str(row["query_id"]): {
                    key: row[key]
                    for key in ("query_id", "scene_id", "session_id", "created_at", "expires_at")
                }
                for row in connection.execute("SELECT * FROM query_actions").fetchall()
            }
            untouched_tables = {
                table: [dict(row) for row in connection.execute(f"SELECT * FROM {table}").fetchall()]
                for table in ("exposure_receipts", "query_pending", "feedback_receipts")
            }
        finally:
            connection.close()

        log_path = stack.engine.logs_dir / "query-opt-observations.jsonl"
        keep_v2 = sanitize_query_observation(
            {
                "query_id": "qid_" + "5" * 32,
                "mode": "active",
                "observed_at": "2027-01-01T00:00:00+00:00",
                "elements": {"意图": "保留的查询", "动作": None},
                "rewrites": ["保留的查询 改写"],
                "terms": ["保留的查询", "保留的查询 改写"],
            },
            query="保留的查询",
        )
        legacy_observation_lines = [
            {
                "query_id": valid_qid,
                "mode": "shadow",
                "observed_at": "2027-01-01T00:00:00+00:00",
                "elements": {
                    "意图": "量子",
                    "动作": "记忆",
                    "对象": None,
                    "约束": None,
                    "角色": None,
                    "风险": None,
                },
                "rewrites": ["量子 记忆", "量子 记忆 改写"],
                "terms": ["量子 记忆", "量子", "记忆"],
            },
            {
                "query_id": big_qid,
                "mode": "shadow",
                "observed_at": "2027-01-01T00:00:01+00:00",
                "elements": {"意图": big_query[:120], "动作": None},
                "rewrites": [big_query],
                "terms": [big_query, self.MARKER],
            },
            {
                "query_id": expired_qid,
                "mode": "shadow",
                "observed_at": "2027-01-01T00:00:02+00:00",
                "elements": {"意图": self.MARKER + " 过期查询"},
                "rewrites": [],
                "terms": [self.MARKER + " 过期查询"],
            },
        ]
        invalid_line = '{"terms": ["' + self.MARKER + '"'
        raw_log = (
            "\n".join(
                [
                    *(
                        json.dumps(line, ensure_ascii=False)
                        for line in legacy_observation_lines
                    ),
                    json.dumps(keep_v2, ensure_ascii=False, sort_keys=True),
                    invalid_line,
                ]
            )
            + "\n"
        )
        log_path.write_text(raw_log, encoding="utf-8")

        original_index = stack.engine.bank_dir / "original_log_index.sqlite3"
        original_index.write_bytes(b"original-log-index-fixture-untouched")
        exposures = stack.root / "feedback" / "exposures.jsonl"
        exposures.parent.mkdir(parents=True, exist_ok=True)
        exposures.write_text('{"rcpt":"rcpt_legacy_1","query_id":"' + valid_qid + '"}\n', encoding="utf-8")
        untouched_files = [
            stack.engine.db_path,
            Path(str(stack.engine.db_path) + "-wal"),
            original_index,
            exposures,
        ]
        untouched_hashes = {
            str(path): sha256_file(path) for path in untouched_files if path.is_file()
        }
        return {
            "stack": stack,
            "reader": reader,
            "node": node,
            "valid_qid": valid_qid,
            "big_qid": big_qid,
            "expired_qid": expired_qid,
            "corrupt_qid": corrupt_qid,
            "valid_payload": valid_payload,
            "big_payload": big_payload,
            "expired_payload": expired_payload,
            "original_rows": original_rows,
            "untouched_tables": untouched_tables,
            "log_path": log_path,
            "legacy_observation_lines": legacy_observation_lines,
            "keep_v2": keep_v2,
            "untouched_hashes": untouched_hashes,
            "exposures_path": exposures,
        }

    def test_legacy_cache_and_jsonl_migrate_idempotently_and_keep_non_sensitive_data(self) -> None:
        fixture = self._build_fixture()
        stack = fixture["stack"]
        cache_path = Path(stack.service.cache_path)
        log_path = fixture["log_path"]
        before_hits = marker_hits(stack.root, self.MARKER)
        self.assertIn(cache_path.relative_to(stack.root).as_posix(), before_hits)
        self.assertIn(log_path.relative_to(stack.root).as_posix(), before_hits)

        terms_port = RecordingTermsPort()
        link_port = RecordingLinkPort()
        migrated = RetrievalService(
            stack.engine,
            stack.settings,
            host_reader=fixture["reader"],
            terms_port=terms_port,
            link_port=link_port,
            feedback_port=FakeFeedbackPort(),
            clock=stack.clock,
        )
        self.assertEqual(marker_hits(stack.root, self.MARKER), [])
        observations = migrated.observations()
        self.assertEqual(observations["query_privacy_migration_failures"], 0)
        self.assertEqual(observations["query_privacy_migrated_actions"], 4)
        self.assertEqual(observations["query_privacy_migrated_observations"], 3)
        # Untouched stores/files stay byte-identical.
        for path_text, expected in fixture["untouched_hashes"].items():
            self.assertEqual(sha256_file(Path(path_text)), expected, path_text)

        connection = sqlite3.connect(str(cache_path))
        connection.row_factory = sqlite3.Row
        try:
            payloads = {
                str(row["query_id"]): json.loads(row["payload"])
                for row in connection.execute("SELECT query_id, payload FROM query_actions").fetchall()
            }
            rows_after = {
                str(row["query_id"]): {
                    key: row[key]
                    for key in ("query_id", "scene_id", "session_id", "created_at", "expires_at")
                }
                for row in connection.execute("SELECT * FROM query_actions").fetchall()
            }
            tables_after = {
                table: [dict(row) for row in connection.execute(f"SELECT * FROM {table}").fetchall()]
                for table in ("exposure_receipts", "query_pending", "feedback_receipts")
            }
            self.assertEqual(
                connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )
        finally:
            connection.close()
        self.assertEqual(rows_after, fixture["original_rows"])
        self.assertEqual(tables_after, fixture["untouched_tables"])
        self.assertEqual(
            payloads[fixture["valid_qid"]],
            sanitize_action_payload(fixture["valid_payload"]),
        )
        self.assertEqual(
            payloads[fixture["big_qid"]],
            sanitize_action_payload(fixture["big_payload"]),
        )
        self.assertEqual(
            payloads[fixture["expired_qid"]],
            sanitize_action_payload(fixture["expired_payload"]),
        )
        self.assertEqual(
            payloads[fixture["corrupt_qid"]],
            {"payload_schema": ACTION_PAYLOAD_SCHEMA, "payload_unreadable": True},
        )
        for payload in payloads.values():
            self.assertNotIn("query_text", payload)
            self.assertNotIn("query_terms", payload)
        valid_payload = payloads[fixture["valid_qid"]]
        self.assertEqual(valid_payload["query_fingerprint"], query_fingerprint("量子 记忆"))
        self.assertEqual(valid_payload["query_terms_count"], 2)
        self.assertEqual(
            valid_payload["query_terms_fingerprints"],
            [term_fingerprint("量子"), term_fingerprint("记忆")],
        )
        self.assertEqual(valid_payload["query_terms_fingerprints"][0]["hash"], hashlib.sha256(b"knowu.retrieval.term.v1\x00" + "量子".encode("utf-8")).hexdigest())
        self.assertEqual(valid_payload["exposure_ids"], [fixture["node"].id])
        self.assertEqual(valid_payload["non_sensitive_extra"], {"keep": [1, 2, 3], "label": "保留字段"})

        records = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        expected_records = [
            *(sanitize_query_observation(item) for item in fixture["legacy_observation_lines"]),
            fixture["keep_v2"],
        ]
        self.assertEqual(records, expected_records)
        self.assertTrue(all(item["schema_version"] == 2 for item in records))
        self.assertEqual(
            records[0]["elements"]["意图"],
            {
                "present": True,
                "hash": element_fingerprint("量子")["hash"],
                "length": element_fingerprint("量子")["length"],
            },
        )
        self.assertFalse(records[0]["elements"]["对象"]["present"])
        self.assertEqual(records[0]["mode"], "shadow")
        self.assertEqual(records[0]["observed_at"], "2027-01-01T00:00:00+00:00")
        self.assertEqual(
            records[0]["terms"]["hashes"][0],
            observation_term_fingerprint("量子 记忆")["hash"],
        )
        self.assertEqual(
            records[0]["rewrites"]["hashes"][1],
            rewrite_fingerprint("量子 记忆 改写")["hash"],
        )
        self.assertNotIn(self.MARKER, log_path.read_text(encoding="utf-8"))

        # Idempotency: a second open changes no bytes and reports no work.
        cache_sha = sha256_file(cache_path)
        log_sha = sha256_file(log_path)
        again = RetrievalService(stack.engine, stack.settings, clock=stack.clock)
        self.assertEqual(sha256_file(cache_path), cache_sha)
        self.assertEqual(sha256_file(log_path), log_sha)
        self.assertEqual(again.observations()["query_privacy_migrated_actions"], 0)
        self.assertEqual(again.observations()["query_privacy_migrated_observations"], 0)
        summary = migrate_query_privacy_artifacts(cache_path=cache_path, log_path=log_path)
        self.assertTrue(summary["complete"])
        self.assertTrue(summary["cache"]["already_clean"])
        self.assertFalse(summary["cache"]["vacuumed"])
        self.assertEqual(summary["cache"]["migrated_actions"], 0)
        self.assertTrue(summary["observations"]["already_clean"])
        self.assertFalse(summary["observations"]["rewritten"])
        self.assertEqual(marker_hits(stack.root, self.MARKER), [])

        # Unexpired legacy context is adopted in-process: same-open drill works
        # without ever re-reading raw text from the migrated payload.
        detail = migrated.read_node(fixture["node"].id, query_id=fixture["valid_qid"])
        self.assertEqual(detail["retrieval_tier"], "full")
        self.assertFalse(detail["term_writeback"]["skipped"])
        self.assertEqual(detail["term_writeback"]["round_kind"], "full")
        self.assertEqual(len(link_port.requests), 1)
        self.assertEqual(
            tuple(link_port.requests[0].keyword_terms),
            tuple(extract_terms("量子 记忆")),
        )
        self.assertEqual(len(terms_port.requests), 1)
        self.assertEqual(terms_port.requests[0]["query"], "量子 记忆")
        self.assertEqual(terms_port.requests[0]["round_kind"], "full")
        self.assertNotIn("p_link", detail)

        pending = migrated.get_pending_feedback(query_id=fixture["valid_qid"])
        self.assertEqual(pending["query_id"], fixture["valid_qid"])
        self.assertIn(fixture["node"].id, pending["shown_ids"])
        receipt = migrated.submit_feedback(
            {
                "scene_id": stack.scene_id,
                "query_id": fixture["valid_qid"],
                "used": [fixture["node"].id],
                "evidence": "legacy feedback receipt preserved",
            }
        )
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["recorded"]["used"], 1)
        with self.assertRaises(RetrievalError) as error:
            migrated.read_node(fixture["node"].id, query_id=fixture["expired_qid"])
        self.assertEqual(error.exception.code, "query_id_expired")

        # New writes after migration remain sanitized and marker-free.
        migrated.query(stack.scene_id, self.MARKER + " 迁移后新查询", session_id="sess-new")
        self.assertEqual(marker_hits(stack.root, self.MARKER), [])
        self.assertEqual(sha256_file(fixture["exposures_path"]), fixture["untouched_hashes"][str(fixture["exposures_path"])])

    def test_wal_snapshot_with_legacy_payload_is_scrubbed(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="knowu-priv-wal-"))
        self.addCleanup(shutil.rmtree, root, True)
        cache_path = root / "retrieval_cache.sqlite3"
        connection = DerivedCache(cache_path, 5000).connect()
        connection.close()
        marker = "PRIVD3-WAL-MARKER-5e2d"
        big_query = (marker + " 溢出页内容") * 2000
        writer = sqlite3.connect(str(cache_path))
        try:
            writer.execute("PRAGMA journal_mode = WAL")
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            payload = self._legacy_payload(
                query=big_query,
                terms=[marker, "溢出页"],
                exposure_ids=[],
                matches={},
            )
            with writer:
                writer.execute(
                    "INSERT INTO query_actions(query_id, scene_id, session_id, created_at, expires_at, payload) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        "qid_" + "6" * 32,
                        "scene:wal",
                        "sess-wal",
                        100.0,
                        1000.0,
                        json.dumps(payload, ensure_ascii=False),
                    ),
                )
                writer.execute(
                    "INSERT INTO exposure_receipts(rcpt, query_id, scene_id, session_id, created_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    ("rcpt_wal_1", "qid_" + "6" * 32, "scene:wal", "sess-wal", 100.0, 1000.0),
                )
            wal_path = Path(str(cache_path) + "-wal")
            self.assertTrue(wal_path.is_file())
            self.assertGreater(wal_path.stat().st_size, 0)
            # Copy a valid snapshot of main + WAL + SHM while the writer is idle.
            snapshot = root / "snapshot"
            snapshot.mkdir()
            for suffix in ("", "-wal", "-shm"):
                source = Path(str(cache_path) + suffix)
                if source.is_file():
                    shutil.copy2(source, snapshot / (cache_path.name + suffix))
            self.assertTrue(marker_hits(snapshot, marker))
        finally:
            writer.close()

        summary = migrate_query_privacy_artifacts(
            cache_path=snapshot / cache_path.name,
            log_path=snapshot / "query-opt-observations.jsonl",
        )
        self.assertTrue(summary["complete"], summary)
        self.assertEqual(summary["cache"]["migrated_actions"], 1)
        self.assertTrue(summary["cache"]["vacuumed"])
        self.assertEqual(marker_hits(snapshot, marker), [])
        snapshot_cache = snapshot / cache_path.name
        check = sqlite3.connect(str(snapshot_cache))
        check.row_factory = sqlite3.Row
        try:
            row = check.execute(
                "SELECT payload FROM query_actions WHERE query_id = ?",
                ("qid_" + "6" * 32,),
            ).fetchone()
            self.assertEqual(json.loads(row["payload"])["query_fingerprint"], query_fingerprint(big_query))
            self.assertEqual(
                check.execute("SELECT COUNT(*) FROM exposure_receipts").fetchone()[0], 1
            )
            self.assertEqual(
                check.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )
        finally:
            check.close()

    def test_clean_v2_rows_without_marker_still_scrub_free_pages(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="knowu-priv-recovery-"))
        self.addCleanup(shutil.rmtree, root, True)
        cache_path = root / "retrieval_cache.sqlite3"
        DerivedCache(cache_path, 5000).connect().close()
        marker = "PRIVD3-FREE-PAGE-8d41"
        big_query = (marker + " 空闲页旧数据") * 2000
        qid = "qid_" + "7" * 32
        payload = self._legacy_payload(
            query=big_query,
            terms=[marker],
            exposure_ids=[],
            matches={},
        )
        writer = sqlite3.connect(str(cache_path))
        try:
            # Some SQLite builds (e.g. Debian/Ubuntu's libsqlite3) default
            # secure_delete to ON, which zeroes the freed payload on UPDATE and
            # leaves no pre-migration residue to recover. Pin the legacy state
            # this test is about on every platform, and verify it explicitly.
            writer.execute("PRAGMA secure_delete = OFF")
            self.assertEqual(
                writer.execute("PRAGMA secure_delete").fetchone()[0], 0
            )
            with writer:
                writer.execute(
                    "INSERT INTO query_actions(query_id, scene_id, session_id, created_at, expires_at, payload) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (qid, "scene:free", "sess-free", 100.0, 1000.0, json.dumps(payload, ensure_ascii=False)),
                )
            # Simulate an interrupted migration: the row was rewritten to v2 but
            # the vacuum/marker step never ran, so old bytes may sit in free pages.
            with writer:
                writer.execute(
                    "UPDATE query_actions SET payload = ? WHERE query_id = ?",
                    (json.dumps(sanitize_action_payload(payload), ensure_ascii=False), qid),
                )
        finally:
            writer.close()
        # Precondition: the sanitized v2 row is already in place (so migration
        # sees "clean" rows) while old raw bytes still sit in free pages.
        probe = sqlite3.connect(str(cache_path))
        try:
            stored = probe.execute(
                "SELECT payload FROM query_actions WHERE query_id = ?", (qid,)
            ).fetchone()[0]
            self.assertEqual(json.loads(stored), sanitize_action_payload(payload))
        finally:
            probe.close()
        hits_before = marker_hits(root, marker)
        self.assertTrue(hits_before, "precondition: free-page marker must be present before migration")
        summary = migrate_query_privacy_artifacts(cache_path=cache_path)
        self.assertTrue(summary["complete"], summary)
        self.assertEqual(summary["cache"]["migrated_actions"], 0)
        self.assertTrue(summary["cache"]["vacuumed"])
        self.assertFalse(summary["cache"]["already_clean"])
        self.assertEqual(marker_hits(root, marker), [])
        check = sqlite3.connect(str(cache_path))
        try:
            raw = check.execute(
                "SELECT payload FROM query_actions WHERE query_id = ?", (qid,)
            ).fetchone()[0]
            preserved = json.loads(raw)
            self.assertEqual(preserved, sanitize_action_payload(payload))
            self.assertEqual(preserved["query_fingerprint"], query_fingerprint(big_query))
            self.assertEqual(preserved["query_terms_count"], 1)
            self.assertEqual(preserved["query_terms_fingerprints"], [term_fingerprint(marker)])
            self.assertEqual(
                preserved["non_sensitive_extra"],
                {"keep": [1, 2, 3], "label": "保留字段"},
            )
            self.assertEqual(preserved["exposure_ids"], [])
            self.assertEqual(preserved["matches"], {})
            self.assertEqual(check.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            check.close()
        # Idempotent second pass: the completion marker is present and the row
        # is already v2, so nothing is vacuumed or rewritten again.
        cache_sha = sha256_file(cache_path)
        again = migrate_query_privacy_artifacts(cache_path=cache_path)
        self.assertTrue(again["complete"], again)
        self.assertEqual(again["cache"]["migrated_actions"], 0)
        self.assertTrue(again["cache"]["already_clean"])
        self.assertFalse(again["cache"]["vacuumed"])
        self.assertEqual(sha256_file(cache_path), cache_sha)
        self.assertEqual(marker_hits(root, marker), [])


if __name__ == "__main__":
    unittest.main()
