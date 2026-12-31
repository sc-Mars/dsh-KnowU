"""T-1833: derived original-log index, readback verification, double-layer log_search."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from m1_memory_core.retrieval import (
    LogReferenceIndex,
    LogSearchService,
    RetrievalError,
    RetrievalService,
    build_original_index_ref,
    make_log_pointer,
)
from m1_memory_core.storage import Actor, sha256_hex
from m2_memory_policy.parameters import ParameterStore
from m2_memory_policy.retrieval import load_retrieval_settings
from m2_memory_policy.terms import TermWritebackPort
from m2_memory_policy.write import WritePolicyService
from tests.m1_memory_core.retrieval_test_support import (
    FakeEmbedder,
    FakeHostReader,
    new_context,
)
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    context,
    make_engine,
    make_node,
)


def make_parameter_store(testcase, overrides: dict | None = None) -> ParameterStore:
    root = Path(tempfile.mkdtemp(prefix="knowu-t1833-params-"))
    testcase.addCleanup(shutil.rmtree, root, True)
    merged = {"model.embedding.dim": 2}
    merged.update(overrides or {})
    path = root / "overrides.json"
    path.write_text(
        json.dumps({"schema_version": 1, "overrides": merged}), encoding="utf-8"
    )
    store = ParameterStore(path)
    testcase.addCleanup(store.close)
    return store


def make_log_stack(
    testcase,
    *,
    capture: bool = False,
    host: str = "dsh",
    host_reader=None,
    embedder=None,
    with_terms: bool = False,
    extra_overrides: dict | None = None,
):
    root = Path(tempfile.mkdtemp(prefix="knowu-t1833-log-"))
    testcase.addCleanup(shutil.rmtree, root, True)
    clock = MutableClock()
    engine = make_engine(root, clock=clock)
    testcase.addCleanup(engine.close)
    overrides = {"capture.log_layer": capture}
    if extra_overrides:
        overrides.update(extra_overrides)
    store = make_parameter_store(testcase, overrides)
    settings = load_retrieval_settings(store)
    write = None
    terms_port = None
    actor = Actor("agent", "test:log-search")
    if with_terms:
        write = WritePolicyService(engine, store)
        terms_port = TermWritebackPort(write, actor)
    retrieval = RetrievalService(
        engine,
        settings,
        embedder=embedder,
        host_reader=host_reader,
        terms_port=terms_port,
        clock=clock,
    )
    log_service = LogSearchService(
        engine,
        settings,
        retrieval,
        host_reader=host_reader,
        embedder=embedder,
        parameter_source=store,
        clock=clock,
        host=host,
    )
    scene = engine.scenes.bind_workspace(
        str(root / "ws"), context(engine, "op:scene:log")
    )
    return SimpleNamespace(
        root=root,
        engine=engine,
        clock=clock,
        store=store,
        settings=settings,
        retrieval=retrieval,
        log=log_service,
        scene_id=scene.scene_id,
        write=write,
        terms_port=terms_port,
        actor=actor,
    )


def scalar(engine, sql: str, params: tuple = ()) -> int:
    connection = sqlite3.connect(str(engine.db_path))
    try:
        return int(connection.execute(sql, params).fetchone()[0])
    finally:
        connection.close()


class LogReferenceIndexTests(unittest.TestCase):
    def _index(self) -> LogReferenceIndex:
        root = Path(tempfile.mkdtemp(prefix="knowu-t1833-index-"))
        self.addCleanup(shutil.rmtree, root, True)
        return LogReferenceIndex(root / "original_log_index.sqlite3")

    def test_derived_index_stores_pointer_hashes_vectors_only(self) -> None:
        index = self._index()
        fragment = "独一无二原文标记甲 SENTINEL_ORIGINAL_ONLY_93847"
        pointer = make_log_pointer(
            fragment,
            session="sess-meta",
            turn="turn-7",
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
        connection = sqlite3.connect(str(index.path))
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            columns = [row[1] for row in connection.execute("PRAGMA table_info(log_segments)")]
        finally:
            connection.close()
        self.assertIn("log_segments", tables)
        self.assertIn("log_terms", tables)
        for forbidden in ("content", "text", "body", "reference_text", "full_text"):
            self.assertNotIn(forbidden, columns)
        data = index.path.read_bytes()
        self.assertNotIn(b"SENTINEL_ORIGINAL_ONLY_93847", data)
        self.assertNotIn("独一无二原文标记甲".encode("utf-8"), data)
        # term hashes are sha256 hex, no raw token is stored
        connection = sqlite3.connect(str(index.path))
        try:
            hashes = [
                row[0]
                for row in connection.execute("SELECT term_hash FROM log_terms").fetchall()
            ]
        finally:
            connection.close()
        self.assertTrue(hashes)
        self.assertTrue(all(len(item) == 64 for item in hashes))

    def test_keyword_semantic_time_queries(self) -> None:
        index = self._index()
        now = 1798588800.0  # 2026-12-30T00:00:00Z
        f1 = "量子记忆的原理说明"
        f2 = "无关的烹饪菜谱"
        f3 = "较早的量子记录"
        p1 = make_log_pointer(f1, session="s", turn="t1")
        p2 = make_log_pointer(f2, session="s", turn="t2")
        p3 = make_log_pointer(f3, session="s", turn="t3")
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
        all_time = index.search_time(scene_ids=["sc"])
        self.assertEqual(
            [hit["ref_id"] for hit in all_time],
            [
                build_original_index_ref(p1),
                build_original_index_ref(p2),
                build_original_index_ref(p3),
            ],
        )
        self.assertEqual(index.search_keyword("量子", scene_ids=["other"]), [])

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


class LogSearchServiceTests(unittest.TestCase):
    def test_default_disabled_degrades_memory_only_and_never_indexes(self) -> None:
        reader = FakeHostReader()
        reader.put("s1", "t1", "原始日志片段")
        stack = make_log_stack(self, capture=False, host_reader=reader)
        pointer = make_log_pointer("原始日志片段", session="s1", turn="t1")
        # stale derived entry exists but the layer switch is off
        stack.log.index.upsert(pointer, "原始日志片段", scene_id=stack.scene_id, ts=100.0)
        make_node(
            stack.engine,
            title="量子记忆",
            body="固化记忆正文",
            scene_id=stack.scene_id,
        )
        result = stack.log.query(stack.scene_id, "量子记忆")
        self.assertNotIn("query_id", result)
        self.assertEqual(result["log_count"], 0)
        self.assertGreaterEqual(result["memory_count"], 1)
        self.assertTrue(all(item["source_layer"] == "memory" for item in result["results"]))
        self.assertTrue(result["degraded"])
        self.assertIn("log_layer_disabled", result["degraded_reasons"])
        self.assertTrue(result["retrieval"]["read_only"])
        self.assertFalse(result["retrieval"]["query_id_issued"])
        with self.assertRaises(RetrievalError) as ctx:
            stack.log.index_text("原始日志片段", session="s1", turn="t1", scene_id=stack.scene_id)
        self.assertEqual(ctx.exception.code, "E_LOG_LAYER_DISABLED")
        self.assertEqual(stack.log.log_layer_status()["reason"], "log_layer_disabled")
        with self.assertRaises(RetrievalError) as ctx:
            stack.log.drill(build_original_index_ref(pointer))
        self.assertEqual(ctx.exception.code, "E_LOG_LAYER_DISABLED")

    def test_enabled_keyword_hit_simple_full_tiers_and_readback(self) -> None:
        reader = FakeHostReader()
        fragment = "量子记忆的原始日志片段"
        reader.put("s1", "t1", fragment)
        stack = make_log_stack(self, capture=True, host_reader=reader)
        indexed = stack.log.index_text(
            fragment, session="s1", turn="t1", scene_id=stack.scene_id, ts=100.0
        )
        self.assertEqual(indexed["pointer"]["host"], "dsh")
        simple = stack.log.query(
            stack.scene_id, "量子记忆", source_layer="log", modes=("keyword",), include_content=False
        )
        self.assertEqual(simple["log_count"], 1)
        self.assertEqual(simple["memory_count"], 0)
        item = simple["results"][0]
        self.assertEqual(item["source_layer"], "log")
        self.assertEqual(item["readback_status"], "verified")
        self.assertIn("量子记忆", item["snippet"])
        self.assertNotIn("content", item)
        self.assertEqual(item["reference_pointers"][0]["session"], "s1")
        full = stack.log.query(
            stack.scene_id, "量子记忆", source_layer="log", modes=("keyword",), include_content=True
        )
        self.assertEqual(full["results"][0]["content"], fragment)
        self.assertFalse(full["degraded"])
        self.assertEqual(full["results"][0]["reference_pointers"][0]["sha256"], sha256_hex(fragment))

    def test_semantic_mode_uses_vectors_and_time_mode_filters(self) -> None:
        embedder = FakeEmbedder(
            dim=2,
            doc_vectors={
                "量子": [1.0, 0.0],
                "烹饪": [0.0, 1.0],
            },
            query_vector=[1.0, 0.0],
        )
        reader = FakeHostReader()
        now = stack_now = 1798588800.0
        f1 = "量子原始记录"
        f2 = "烹饪原始记录"
        reader.put("s", "t1", f1)
        reader.put("s", "t2", f2)
        stack = make_log_stack(self, capture=True, host_reader=reader, embedder=embedder)
        stack.log.index_text(f1, session="s", turn="t1", scene_id=stack.scene_id, ts=now)
        stack.log.index_text(
            f2, session="s", turn="t2", scene_id=stack.scene_id, ts=now - 5 * 86400
        )
        semantic = stack.log.query(
            stack.scene_id, "无关查询文本", source_layer="log", modes=("semantic",)
        )
        self.assertEqual(semantic["log_count"], 1)
        self.assertEqual(semantic["results"][0]["reference_pointers"][0]["turn"], "t1")
        self.assertEqual(semantic["results"][0]["readback_status"], "verified")
        time_result = stack.log.query(
            stack.scene_id,
            "任意",
            source_layer="log",
            modes=("time",),
            after=now - 86400,
            before=now,
        )
        self.assertEqual(time_result["log_count"], 1)
        self.assertEqual(time_result["results"][0]["reference_pointers"][0]["turn"], "t1")
        time_all = stack.log.query(
            stack.scene_id, "任意", source_layer="log", modes=("time",), top_k=5
        )
        self.assertEqual(
            [item["reference_pointers"][0]["turn"] for item in time_all["results"]],
            ["t1", "t2"],
        )

    def test_double_layer_labels_and_memory_first_dedup(self) -> None:
        reader = FakeHostReader()
        fragment = "量子记忆的原始片段"
        other = "另一段量子记忆的原始记录"
        reader.put("s", "t1", fragment)
        reader.put("s", "t2", other)
        stack = make_log_stack(self, capture=True, host_reader=reader)
        pointer = make_log_pointer(fragment, session="s", turn="t1")
        make_node(
            stack.engine,
            title="量子记忆",
            body="固化记忆正文",
            scene_id=stack.scene_id,
            reference_text=fragment,
            reference_pointers=[pointer],
            original_index_refs=[build_original_index_ref(pointer)],
        )
        stack.log.index_text(fragment, session="s", turn="t1", scene_id=stack.scene_id, ts=10.0)
        stack.log.index_text(other, session="s", turn="t2", scene_id=stack.scene_id, ts=20.0)
        result = stack.log.query(
            stack.scene_id, "量子记忆", source_layer="all", modes=("keyword",), top_k=10
        )
        layers = [item["source_layer"] for item in result["results"]]
        self.assertIn("memory", layers)
        self.assertIn("log", layers)
        self.assertEqual(result["memory_count"], 1)
        self.assertEqual(result["log_count"], 1)
        log_items = [item for item in result["results"] if item["source_layer"] == "log"]
        self.assertEqual(log_items[0]["reference_pointers"][0]["turn"], "t2")
        dedup_ref = build_original_index_ref(pointer)
        self.assertNotIn(
            dedup_ref,
            [item.get("ref_id") for item in result["results"] if item["source_layer"] == "log"],
        )
        self.assertEqual(result["retrieval"]["log_layer"]["deduped_log_hits"], 1)
        # source_layer=memory never returns log items or the log-layer degrade
        memory_only = stack.log.query(stack.scene_id, "量子记忆", source_layer="memory")
        self.assertTrue(all(item["source_layer"] == "memory" for item in memory_only["results"]))
        self.assertEqual(memory_only["log_count"], 0)
        self.assertNotIn("log_layer_disabled", memory_only["degraded_reasons"])

    def test_readback_tamper_offset_and_cleanup_fail_without_fabrication(self) -> None:
        reader = FakeHostReader()
        fragment = "宿主原文片段XYZ"
        reader.put("s", "t1", fragment)
        stack = make_log_stack(self, capture=True, host_reader=reader)
        stack.log.index_text(fragment, session="s", turn="t1", scene_id=stack.scene_id, ts=100.0)

        def query_full():
            return stack.log.query(
                stack.scene_id,
                "宿主原文",
                source_layer="log",
                modes=("keyword",),
                include_content=True,
            )

        reader.put("s", "t1", "宿主原文片断XYZ")  # same length, 1 char changed
        tampered = query_full()
        item = tampered["results"][0]
        self.assertEqual(item["readback_status"], "failed")
        self.assertEqual(item["reason"], "reference_hash_mismatch")
        self.assertNotIn("content", item)
        self.assertNotIn("snippet", item)
        self.assertIn("readback_failed", tampered["degraded_reasons"])

        reader.put("s", "t1", "宿主原文")  # truncated -> out of range
        truncated = query_full()
        self.assertEqual(truncated["results"][0]["reason"], "reference_pointer_out_of_range")
        self.assertNotIn("content", truncated["results"][0])

        reader.hosts.pop(("s", "t1"))  # host cleanup
        cleaned = query_full()
        self.assertEqual(cleaned["results"][0]["readback_status"], "failed")
        self.assertEqual(cleaned["results"][0]["reason"], "reference_pointer_not_found")
        self.assertNotIn("content", cleaned["results"][0])
        self.assertNotIn(fragment, json.dumps(cleaned, ensure_ascii=False))

    def test_unsupported_host_and_missing_reader_degrade(self) -> None:
        reader = FakeHostReader()
        reader.put("s", "t1", "原文")
        trae = make_log_stack(self, capture=True, host="trae", host_reader=reader)
        result = trae.log.query(trae.scene_id, "原文", source_layer="log")
        self.assertEqual(result["log_count"], 0)
        self.assertIn("host_not_supported", result["degraded_reasons"])
        with self.assertRaises(RetrievalError) as ctx:
            trae.log.index_text("原文", session="s", turn="t1", scene_id=trae.scene_id)
        self.assertEqual(ctx.exception.code, "host_not_supported")

        unavailable = make_log_stack(self, capture=True, host_reader=None)
        result = unavailable.log.query(unavailable.scene_id, "原文", source_layer="log")
        self.assertEqual(result["log_count"], 0)
        self.assertIn("host_reader_unavailable", result["degraded_reasons"])

    def test_index_rebuild_and_no_full_original_copy_anywhere(self) -> None:
        reader = FakeHostReader()
        frag1 = "原始日志甲 SENTINEL_ORIGINAL_ONLY_93847"
        frag2 = "原始日志乙 SECOND_UNIQUE_ORIGINAL_5521"
        reader.put("s", "t1", frag1)
        reader.put("s", "t2", frag2)
        stack = make_log_stack(self, capture=True, host_reader=reader)
        p1 = make_log_pointer(frag1, session="s", turn="t1")
        p2 = make_log_pointer(frag2, session="s", turn="t2")
        stack.log.index_text(frag1, session="s", turn="t1", scene_id=stack.scene_id, ts=1.0)
        stack.log.index_text(frag2, session="s", turn="t2", scene_id=stack.scene_id, ts=2.0)
        before = stack.log.query(
            stack.scene_id, "原始日志", source_layer="log", modes=("keyword",), top_k=10
        )
        before_ids = sorted(item["ref_id"] for item in before["results"])
        self.assertEqual(len(before_ids), 2)
        # no original text bytes in any bank file (main DB, cache, derived index, logs)
        for path in stack.root.rglob("*"):
            if not path.is_file():
                continue
            data = path.read_bytes()
            self.assertNotIn(b"SENTINEL_ORIGINAL_ONLY_93847", data, str(path))
            self.assertNotIn(b"SECOND_UNIQUE_ORIGINAL_5521", data, str(path))
        connection = sqlite3.connect(str(stack.engine.db_path))
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        finally:
            connection.close()
        self.assertNotIn("source_records", tables)
        self.assertNotIn("log_segments", tables)
        self.assertNotIn("reference_text", tables)
        # derived cache is disposable: removing it loses hits, rebuild restores them
        stack.log.index.path.unlink()
        after_delete = stack.log.query(
            stack.scene_id, "原始日志", source_layer="log", modes=("keyword",), top_k=10
        )
        self.assertEqual(after_delete["log_count"], 0)
        rebuilt = stack.log.rebuild(pointers=[p1, p2], scene_id=stack.scene_id)
        self.assertEqual(rebuilt["indexed"], 2)
        self.assertEqual(rebuilt["failed"], [])
        after = stack.log.query(
            stack.scene_id, "原始日志", source_layer="log", modes=("keyword",), top_k=10
        )
        self.assertEqual(sorted(item["ref_id"] for item in after["results"]), before_ids)
        # tampered host entry is reported as failed during rebuild, never faked
        reader.put("s", "t2", "原始日志乙 SECOND_UNIQUE_ORIGINAL_0000")
        rebuilt_bad = stack.log.rebuild(pointers=[p1, p2], scene_id=stack.scene_id)
        self.assertEqual(rebuilt_bad["indexed"], 1)
        self.assertEqual(len(rebuilt_bad["failed"]), 1)
        self.assertEqual(rebuilt_bad["failed"][0]["code"], "reference_hash_mismatch")

    def test_drill_by_ref_id_reads_full_and_never_creates_or_links(self) -> None:
        reader = FakeHostReader()
        fragment = "可钻取的原始片段"
        reader.put("s", "t1", fragment)
        stack = make_log_stack(self, capture=True, host_reader=reader)
        indexed = stack.log.index_text(
            fragment, session="s", turn="t1", scene_id=stack.scene_id, ts=5.0
        )
        ref_id = indexed["ref_id"]
        nodes_before = scalar(stack.engine, "SELECT COUNT(*) FROM nodes")
        edges_before = scalar(stack.engine, "SELECT COUNT(*) FROM edges")
        drilled = stack.log.drill(ref_id)
        self.assertEqual(drilled["content"], fragment)
        self.assertEqual(drilled["readback_status"], "verified")
        self.assertEqual(drilled["deposited_node_ids"], [])
        self.assertEqual(scalar(stack.engine, "SELECT COUNT(*) FROM nodes"), nodes_before)
        self.assertEqual(scalar(stack.engine, "SELECT COUNT(*) FROM edges"), edges_before)
        pointer = indexed["pointer"]
        node = make_node(
            stack.engine,
            title="沉淀节点",
            body="不同于片段的正文",
            scene_id=stack.scene_id,
            reference_text=fragment,
            reference_pointers=[pointer],
            original_index_refs=[ref_id],
        )
        drilled2 = stack.log.drill(ref_id)
        self.assertEqual(drilled2["deposited_node_ids"], [node.id])
        self.assertEqual(scalar(stack.engine, "SELECT COUNT(*) FROM nodes"), nodes_before + 1)
        self.assertEqual(scalar(stack.engine, "SELECT COUNT(*) FROM edges"), edges_before)
        # model may explicitly deposit the fragment on its own node (never automatic)
        plain = make_node(
            stack.engine,
            title="模型自建沉淀节点",
            body="模型写的结论正文",
            scene_id=stack.scene_id,
        )
        attached = stack.retrieval.attach_reference_text(
            plain.id,
            fragment,
            [pointer],
            plain.revision,
            new_context(stack.engine, "attach-log"),
        )
        self.assertEqual(attached.body, "模型写的结论正文")
        self.assertNotEqual(attached.body, attached.reference_text)
        self.assertEqual(attached.reference_text, fragment)
        self.assertEqual(attached.reference_pointers, (pointer,))
        self.assertEqual(attached.original_index_refs, (ref_id,))
        drilled3 = stack.log.drill(ref_id)
        self.assertEqual(set(drilled3["deposited_node_ids"]), {node.id, plain.id})
        same_text = make_node(
            stack.engine,
            title="正文等于片段会被拒",
            body=fragment,
            scene_id=stack.scene_id,
        )
        with self.assertRaises(RetrievalError) as ctx:
            stack.retrieval.attach_reference_text(
                same_text.id,
                fragment,
                [pointer],
                same_text.revision,
                new_context(stack.engine, "attach-equal"),
            )
        self.assertEqual(ctx.exception.code, "reference_text_equals_body")
        with self.assertRaises(RetrievalError) as ctx:
            stack.log.drill("orig:v1:" + "0" * 32)
        self.assertEqual(ctx.exception.code, "log_reference_not_found")
        with self.assertRaises(RetrievalError) as ctx:
            stack.log.drill(None)
        self.assertEqual(ctx.exception.code, "invalid_argument")

    def test_read_only_memory_query_is_zero_side_effect_and_default_unchanged(self) -> None:
        stack = make_log_stack(self, with_terms=True)
        node = make_node(
            stack.engine,
            title="量子记忆原理",
            body="固化记忆正文",
            scene_id=stack.scene_id,
        )

        def counts():
            cache_path = Path(stack.retrieval.cache_path)
            if not cache_path.exists():
                actions = 0
            else:
                cache = sqlite3.connect(str(cache_path))
                try:
                    actions = int(cache.execute("SELECT COUNT(*) FROM query_actions").fetchone()[0])
                finally:
                    cache.close()
            return {
                "nodes": scalar(stack.engine, "SELECT COUNT(*) FROM nodes"),
                "edges": scalar(stack.engine, "SELECT COUNT(*) FROM edges"),
                "edge_events": scalar(stack.engine, "SELECT COUNT(*) FROM edge_events"),
                "snapshots": scalar(stack.engine, "SELECT COUNT(*) FROM edge_snapshot"),
                "actions": actions,
            }

        baseline = counts()
        query_text = "量子记忆 原理"
        read_only = stack.retrieval.query(stack.scene_id, query_text, read_only=True)
        self.assertIsNone(read_only["query_id"])
        self.assertTrue(read_only["matches"])
        self.assertEqual(counts(), baseline)
        via_log = stack.log.query(stack.scene_id, query_text, source_layer="memory")
        self.assertNotIn("query_id", via_log)
        self.assertEqual(counts(), baseline)
        self.assertEqual(scalar(stack.engine, "SELECT COUNT(*) FROM term_keys"), 0)

        normal = stack.retrieval.query(stack.scene_id, query_text)
        self.assertIsInstance(normal["query_id"], str)
        self.assertTrue(normal["query_id"].startswith("qid_"))
        after_normal = counts()
        self.assertEqual(after_normal["actions"], baseline["actions"] + 1)
        self.assertGreater(after_normal["nodes"], baseline["nodes"])
        self.assertGreater(after_normal["edges"], baseline["edges"])
        self.assertGreaterEqual(scalar(stack.engine, "SELECT COUNT(*) FROM term_keys"), 1)
        # read_only is hot: a second read-only pass still changes nothing
        read_only_again = stack.retrieval.query(stack.scene_id, query_text, read_only=True)
        self.assertTrue(read_only_again["matches"])
        self.assertEqual(counts(), after_normal)
        # memory item in log_search reports the memory layer and node id
        item = via_log["results"][0]
        self.assertEqual(item["node_id"], node.id)
        self.assertEqual(item["source_layer"], "memory")


if __name__ == "__main__":
    unittest.main()
