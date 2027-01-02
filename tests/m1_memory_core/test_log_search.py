"""T-1833 + T-1855 (v5.1.2 L-A): derived original-log index, gate double-check,
whole-turn sync, readback verification, purge/status and double-layer log_search."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import time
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
from m1_memory_core.retrieval.log_reference_index import keyword_token_hashes
from m1_memory_core.retrieval.log_search import fingerprint_parameters_path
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

_UNSET = object()


class GatedHostReader(FakeHostReader):
    """Fake host bridge that also publishes the plugin double-ended capture gate."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        generation: int = 1,
        cause: str | None = None,
        hosts: dict | None = None,
    ) -> None:
        super().__init__(hosts)
        self.enabled = bool(enabled)
        self.generation = int(generation)
        self.cause = "user" if cause is None else cause
        self.capture_calls = 0
        self.on_read = None  # optional hook(pointer, text) to flip gate mid-flight

    def capture_state(self) -> dict:
        self.capture_calls += 1
        return {
            "enabled": self.enabled,
            "generation": self.generation,
            "cause": self.cause,
        }

    def read_slice(self, pointer: dict):
        text = super().read_slice(pointer)
        if self.on_read is not None:
            self.on_read(pointer, text)
        return text


def make_parameter_store(testcase, overrides: dict | None = None) -> ParameterStore:
    root = Path(tempfile.mkdtemp(prefix="knowu-t1855-params-"))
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
    gate: bool = True,
    generation: int = 1,
    cause: str | None = None,
    host: str = "dsh",
    reader=_UNSET,
    embedder=None,
    with_terms: bool = False,
    extra_overrides: dict | None = None,
):
    root = Path(tempfile.mkdtemp(prefix="knowu-t1855-log-"))
    testcase.addCleanup(shutil.rmtree, root, True)
    clock = MutableClock()
    engine = make_engine(root, clock=clock)
    testcase.addCleanup(engine.close)
    if reader is _UNSET:
        reader = GatedHostReader(
            enabled=gate, generation=generation, cause=cause
        )
    # capture.log_layer is only a migration input now: default it to false to
    # prove it never overrides the plugin gate.
    overrides = {"capture.log_layer": False}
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
        host_reader=reader,
        terms_port=terms_port,
        clock=clock,
    )
    log_service = LogSearchService(
        engine,
        settings,
        retrieval,
        host_reader=reader,
        embedder=embedder,
        parameter_source=store,
        clock=clock,
        host=host,
    )
    workspace = root / "ws"
    workspace.mkdir()
    scene = engine.scenes.bind_workspace(
        str(workspace), context(engine, "op:scene:log")
    )
    return SimpleNamespace(
        root=root,
        engine=engine,
        clock=clock,
        store=store,
        settings=settings,
        retrieval=retrieval,
        log=log_service,
        reader=reader,
        workspace=workspace,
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


class LogReferenceIndexCompatTests(unittest.TestCase):
    def _index(self) -> LogReferenceIndex:
        root = Path(tempfile.mkdtemp(prefix="knowu-t1855-idx-"))
        self.addCleanup(shutil.rmtree, root, True)
        return LogReferenceIndex(root / "original_log_index.sqlite3")

    def test_derived_index_stores_pointer_hashes_vectors_only(self) -> None:
        index = self._index()
        fragment = "独一无二原文标记甲 SENTINEL_ORIGINAL_ONLY_93847"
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
        columns = []
        connection = sqlite3.connect(str(index.path))
        try:
            columns = [row[1] for row in connection.execute("PRAGMA table_info(log_segments)")]
        finally:
            connection.close()
        for forbidden in ("content", "text", "body", "reference_text", "full_text"):
            self.assertNotIn(forbidden, columns)
        data = index.path.read_bytes()
        self.assertNotIn(b"SENTINEL_ORIGINAL_ONLY_93847", data)
        self.assertNotIn("独一无二原文标记甲".encode("utf-8"), data)


class LogSearchServiceGateTests(unittest.TestCase):
    def test_gate_off_no_new_reads_no_writes_and_explicit_degrade(self) -> None:
        reader = GatedHostReader(enabled=False, generation=4, cause="user")
        stack = make_log_stack(self, reader=reader)
        fragment = "量子记忆的原始日志片段"
        reader.put("s1", "1", fragment)
        pointer = make_log_pointer(fragment, session="s1", turn="1")
        # stale derived entry exists but the plugin gate is closed
        stack.log.index.upsert(
            pointer, fragment, scene_id=stack.scene_id, ts=100.0
        )
        make_node(
            stack.engine,
            title="量子记忆",
            body="固化记忆正文",
            scene_id=stack.scene_id,
        )
        index_path = stack.log.index.path
        index_bytes = index_path.read_bytes()
        main_before = scalar(stack.engine, "SELECT COUNT(*) FROM nodes")
        all_result = stack.log.query(stack.scene_id, "量子记忆")
        self.assertNotIn("query_id", all_result)
        self.assertEqual(all_result["log_count"], 0)
        self.assertGreaterEqual(all_result["memory_count"], 1)
        self.assertTrue(all(item["source_layer"] == "memory" for item in all_result["results"]))
        self.assertTrue(
            all(item["source_layer_label"] == "记忆层" for item in all_result["results"])
        )
        self.assertTrue(all_result["degraded"])
        self.assertEqual(all_result["degraded_reasons"], ["log_layer_disabled"])
        self.assertTrue(all_result["retrieval"]["read_only"])
        self.assertFalse(all_result["retrieval"]["query_id_issued"])
        log_meta = all_result["retrieval"]["log_layer"]
        self.assertFalse(log_meta["enabled"])
        self.assertFalse(log_meta["available"])
        self.assertEqual(log_meta["reason"], "log_layer_disabled")
        self.assertEqual(log_meta["disabled_cause"], "user")
        self.assertEqual(log_meta["source_layer_label"], "原文层")
        # gate off: no host slice reads at all, index bytes untouched
        self.assertEqual(reader.calls, [])
        self.assertEqual(index_path.read_bytes(), index_bytes)
        self.assertEqual(scalar(stack.engine, "SELECT COUNT(*) FROM nodes"), main_before)

        # log-only query is explicitly degraded, never silently "no results"
        log_only = stack.log.query(stack.scene_id, "量子记忆", source_layer="log")
        self.assertEqual(log_only["log_count"], 0)
        self.assertTrue(log_only["degraded"])
        self.assertEqual(log_only["degraded_reasons"], ["log_layer_disabled"])
        self.assertTrue(log_only["empty"])
        self.assertEqual(log_only["retrieval"]["log_layer"]["disabled_cause"], "user")
        self.assertEqual(reader.calls, [])

        # memory-only query is unaffected and reports no log-layer degradation
        memory_only = stack.log.query(stack.scene_id, "量子记忆", source_layer="memory")
        self.assertFalse(memory_only["degraded"])
        self.assertEqual(memory_only["degraded_reasons"], [])
        self.assertTrue(
            all(item["source_layer"] == "memory" for item in memory_only["results"])
        )
        self.assertTrue(
            all(item["source_layer_label"] == "记忆层" for item in memory_only["results"])
        )
        self.assertEqual(memory_only["log_count"], 0)

        with self.assertRaises(RetrievalError) as ctx:
            stack.log.index_text(
                "原始日志片段", session="s1", turn="1", scene_id=stack.scene_id
            )
        self.assertEqual(ctx.exception.code, "log_layer_disabled")
        self.assertEqual(stack.log.log_layer_status()["reason"], "log_layer_disabled")
        self.assertEqual(stack.log.log_layer_status()["disabled_cause"], "user")
        with self.assertRaises(RetrievalError) as ctx:
            stack.log.drill(build_original_index_ref(pointer))
        self.assertEqual(ctx.exception.code, "log_layer_disabled")
        self.assertEqual(reader.calls, [])
        self.assertEqual(index_path.read_bytes(), index_bytes)

    def test_legacy_capture_log_layer_flag_is_not_authoritative(self) -> None:
        # Old key true but the plugin gate is off (migrated explicit false) → closed.
        reader_off = GatedHostReader(enabled=False, generation=2, cause="legacy_migrated")
        stack_off = make_log_stack(
            self, reader=reader_off, extra_overrides={"capture.log_layer": True}
        )
        result = stack_off.log.query(stack_off.scene_id, "量子", source_layer="log")
        self.assertIn("log_layer_disabled", result["degraded_reasons"])
        self.assertEqual(
            result["retrieval"]["log_layer"]["disabled_cause"], "legacy_migrated"
        )
        # Old key false but the plugin gate is on → works.
        reader_on = GatedHostReader(enabled=True, generation=1, cause="default")
        stack_on = make_log_stack(
            self, reader=reader_on, extra_overrides={"capture.log_layer": False}
        )
        fragment = "量子旧键不再决定门控"
        reader_on.put("s1", "1", fragment)
        indexed = stack_on.log.index_text(
            fragment, session="s1", turn="1", scene_id=stack_on.scene_id, ts=1.0
        )
        self.assertEqual(indexed["pointer"]["host"], "dsh")
        hit = stack_on.log.query(
            stack_on.scene_id, "量子", source_layer="log", modes=("keyword",)
        )
        self.assertEqual(hit["log_count"], 1)
        self.assertEqual(hit["results"][0]["source_layer_label"], "原文层")

    def test_gate_provider_injection_and_missing_capture_state_fail_closed(self) -> None:
        # A legacy reader without capture_state must not silently default to open.
        plain = FakeHostReader()
        fragment = "旧描述没有 originals"
        plain.put("s1", "1", fragment)
        stack = make_log_stack(self, reader=plain)
        result = stack.log.query(stack.scene_id, "旧描述", source_layer="log")
        self.assertEqual(result["log_count"], 0)
        self.assertTrue(result["degraded"])
        self.assertEqual(result["degraded_reasons"], ["host_reader_unavailable"])
        log_meta = result["retrieval"]["log_layer"]
        self.assertFalse(log_meta["enabled"])
        self.assertEqual(log_meta["disabled_cause"], "capture_state_missing")
        with self.assertRaises(RetrievalError) as ctx:
            stack.log.index_text(
                fragment, session="s1", turn="1", scene_id=stack.scene_id
            )
        self.assertEqual(ctx.exception.code, "host_reader_unavailable")

        # Injected gate_provider works with the same host reader (no second reader).
        reader = FakeHostReader()
        reader.put("s1", "1", fragment)
        state = {"enabled": True, "generation": 3, "cause": "user"}
        stack3 = make_log_stack(self, reader=reader)
        stack3.log._gate_provider = lambda: dict(state)
        indexed = stack3.log.index_text(
            fragment, session="s1", turn="1", scene_id=stack3.scene_id
        )
        self.assertEqual(indexed["ref_id"], build_original_index_ref(
            make_log_pointer(fragment, session="s1", turn="1")
        ))
        self.assertTrue(stack3.log.log_layer_status()["enabled"])
        # generation change is detected through the injected provider before commit
        state["generation"] = 4
        pointer = make_log_pointer(fragment, session="s1", turn="1")
        with self.assertRaises(RetrievalError) as ctx:
            stack3.log.sync_turns(
                "s1",
                str(stack3.workspace),
                [{"turn": "1", "pointers": [pointer]}],
                3,
            )
        self.assertEqual(ctx.exception.code, "log_layer_gate_changed")

    def test_unsupported_host_and_missing_reader_degrade(self) -> None:
        reader = GatedHostReader(enabled=True, generation=1)
        reader.put("s", "1", "原文")
        trae = make_log_stack(self, host="trae", reader=reader)
        result = trae.log.query(trae.scene_id, "原文", source_layer="log")
        self.assertEqual(result["log_count"], 0)
        self.assertIn("host_not_supported", result["degraded_reasons"])
        with self.assertRaises(RetrievalError) as ctx:
            trae.log.index_text("原文", session="s", turn="1", scene_id=trae.scene_id)
        self.assertEqual(ctx.exception.code, "host_not_supported")

        unavailable = make_log_stack(self, reader=None)
        result = unavailable.log.query(unavailable.scene_id, "原文", source_layer="log")
        self.assertEqual(result["log_count"], 0)
        self.assertIn("host_reader_unavailable", result["degraded_reasons"])
        with self.assertRaises(RetrievalError) as ctx:
            unavailable.log.index_text(
                "原文", session="s", turn="1", scene_id=unavailable.scene_id
            )
        self.assertEqual(ctx.exception.code, "host_reader_unavailable")


class LogSearchSyncTests(unittest.TestCase):
    def _sync(self, stack, session, turns, generation, *, cwd=None, host=None):
        kwargs = {}
        if host is not None:
            kwargs["host"] = host
        return stack.log.sync_turns(
            session,
            str(cwd if cwd is not None else stack.workspace),
            turns,
            generation,
            **kwargs,
        )

    def test_sync_unchanged_skip_and_changed_turn_replaces_old_rows(self) -> None:
        reader = GatedHostReader(enabled=True, generation=7, cause="user")
        stack = make_log_stack(self, reader=reader)
        first = "量子同步原文第一版"
        reader.put("s1", "1", first)
        pointer = make_log_pointer(first, session="s1", turn="1")
        result = self._sync(
            stack,
            "s1",
            [{"turn": "1", "ts": 100.0, "pointers": [pointer]}],
            7,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["scene_id"], stack.scene_id)
        turn_result = result["turns"][0]
        self.assertEqual(turn_result["status"], "indexed")
        self.assertEqual(turn_result["indexed"], 1)
        self.assertFalse(turn_result["unchanged"])
        self.assertEqual(turn_result["removed"], 0)
        self.assertEqual(turn_result["failed"], [])
        ref1 = build_original_index_ref(pointer)
        self.assertIsNotNone(stack.log.index.get(ref1))
        self.assertEqual(stack.log.index.get_turn("dsh", "s1", "1")["ref_ids"], [ref1])
        self.assertEqual(len(reader.calls), 1)

        # Same pointers + same scene → unchanged, no readback, no new rows.
        replay = self._sync(
            stack,
            "s1",
            [{"turn": "1", "ts": 100.0, "pointers": [pointer]}],
            7,
        )
        self.assertEqual(replay["turns"][0]["status"], "unchanged")
        self.assertTrue(replay["turns"][0]["unchanged"])
        self.assertEqual(replay["turns"][0]["indexed"], 0)
        self.assertEqual(replay["turns"][0]["removed"], 0)
        self.assertEqual(len(reader.calls), 1)
        self.assertEqual(stack.log.index.count(), 1)

        hit = stack.log.query(
            stack.scene_id,
            "量子同步",
            source_layer="log",
            modes=("keyword",),
            include_content=True,
        )
        self.assertEqual(hit["log_count"], 1)
        self.assertEqual(hit["results"][0]["content"], first)
        self.assertEqual(hit["results"][0]["readback_status"], "verified")

        # Same turn, offset/hash changed → old ref gone, new ref indexed atomically.
        second = "量子同步原文第二版"
        reader.put("s1", "1", second)
        pointer2 = make_log_pointer(second, session="s1", turn="1")
        replaced = self._sync(
            stack,
            "s1",
            [{"turn": "1", "ts": 200.0, "pointers": [pointer2]}],
            7,
        )
        turn_result = replaced["turns"][0]
        self.assertEqual(turn_result["status"], "indexed")
        self.assertEqual(turn_result["indexed"], 1)
        self.assertEqual(turn_result["removed"], 1)
        ref2 = build_original_index_ref(pointer2)
        self.assertIsNone(stack.log.index.get(ref1))
        self.assertIsNotNone(stack.log.index.get(ref2))
        self.assertEqual(stack.log.index.count(), 1)
        self.assertEqual(stack.log.index.get_turn("dsh", "s1", "1")["ref_ids"], [ref2])
        hit2 = stack.log.query(
            stack.scene_id,
            "量子同步",
            source_layer="log",
            modes=("keyword",),
            include_content=True,
        )
        self.assertEqual(
            [item["content"] for item in hit2["results"]], [second]
        )
        old_hit = stack.log.query(
            stack.scene_id,
            "第一版",
            source_layer="log",
            modes=("keyword",),
        )
        self.assertEqual(old_hit["log_count"], 0)

    def test_sync_failed_and_vanished_pointers_remove_old_rows(self) -> None:
        reader = GatedHostReader(enabled=True, generation=1, cause="user")
        stack = make_log_stack(self, reader=reader)
        f1, f2, f3 = "第一段稳定原文", "第二段可篡改原文", "第三段新增原文"
        host_text = f1 + "\n" + f2 + "\n" + f3
        reader.put("s1", "1", host_text)
        p1 = make_log_pointer(f1, session="s1", turn="1", start=0)
        start2 = len(f1) + 1
        p2 = make_log_pointer(f2, session="s1", turn="1", start=start2)
        start3 = start2 + len(f2) + 1
        p3 = make_log_pointer(f3, session="s1", turn="1", start=start3)
        self.assertEqual(p1["offset"]["start"], 0)
        self.assertEqual(p2["offset"]["start"], len(f1) + 1)
        self.assertEqual(p3["offset"]["start"], len(f1) + 1 + len(f2) + 1)
        result = self._sync(
            stack, "s1", [{"turn": "1", "pointers": [p1, p2]}], 1
        )
        self.assertEqual(result["turns"][0]["indexed"], 2)
        ref1, ref2, ref3 = (
            build_original_index_ref(p1),
            build_original_index_ref(p2),
            build_original_index_ref(p3),
        )
        self.assertEqual(stack.log.index.count(), 2)
        # Tamper the second fragment (same length, one char changed) and add a new pointer.
        tampered = "第二段可篡改原文".replace("篡改", "置坏")
        reader.put("s1", "1", host_text.replace(f2, tampered, 1))
        result2 = self._sync(
            stack, "s1", [{"turn": "1", "pointers": [p1, p2, p3]}], 1
        )
        turn_result = result2["turns"][0]
        self.assertEqual(turn_result["status"], "indexed")
        self.assertEqual(turn_result["indexed"], 2)  # p1 + p3
        self.assertEqual(turn_result["removed"], 2)  # old p1 + p2 replaced
        failed = {item["ref_id"]: item["code"] for item in turn_result["failed"]}
        self.assertEqual(failed, {ref2: "reference_hash_mismatch"})
        self.assertIsNotNone(stack.log.index.get(ref1))
        self.assertIsNone(stack.log.index.get(ref2))
        self.assertIsNotNone(stack.log.index.get(ref3))
        self.assertEqual(
            stack.log.index.get_turn("dsh", "s1", "1")["ref_ids"], sorted([ref1, ref3])
        )
        self.assertEqual(stack.log.index.count(), 2)
        # Vanished old pointer: request shrinks to p1 only → p3 row removed too.
        result3 = self._sync(
            stack, "s1", [{"turn": "1", "pointers": [p1]}], 1
        )
        self.assertEqual(result3["turns"][0]["indexed"], 1)
        self.assertEqual(result3["turns"][0]["removed"], 2)
        self.assertEqual(result3["turns"][0]["failed"], [])
        self.assertIsNone(stack.log.index.get(ref3))
        self.assertEqual(
            stack.log.index.get_turn("dsh", "s1", "1")["ref_ids"], [ref1]
        )
        # Host location deleted → explicit not_found, old row removed, never faked.
        ws2 = stack.root / "ws2"
        ws2.mkdir()
        reader.hosts.pop(("s1", "1"))
        result4 = self._sync(
            stack, "s1", [{"turn": "1", "pointers": [p1]}], 1, cwd=ws2
        )
        turn_result = result4["turns"][0]
        self.assertEqual(turn_result["indexed"], 0)
        self.assertEqual(turn_result["removed"], 1)
        self.assertEqual(turn_result["failed"][0]["code"], "reference_pointer_not_found")
        self.assertEqual(stack.log.index.count(), 0)
        turn = stack.log.index.get_turn("dsh", "s1", "1")
        self.assertEqual(turn["ref_ids"], [])
        self.assertIsNotNone(turn["scene_id"])
        self.assertNotEqual(turn["scene_id"], stack.scene_id)

    def test_inflight_generation_change_rejected_zero_writes(self) -> None:
        reader = GatedHostReader(enabled=True, generation=1, cause="user")
        stack = make_log_stack(self, reader=reader)
        seed = "门控在途生成种子片段"
        reader.put("s1", "1", seed)
        seed_pointer = make_log_pointer(seed, session="s1", turn="1")
        self._sync(stack, "s1", [{"turn": "1", "pointers": [seed_pointer]}], 1)
        index_path = stack.log.index.path
        bytes_before = index_path.read_bytes()
        calls_before = len(reader.calls)

        fragment = "门控在途生成变化片段"
        reader.put("s1", "2", fragment)
        pointer = make_log_pointer(fragment, session="s1", turn="2")
        flipped = {"done": False}

        def flip(pointer_arg, text):
            if not flipped["done"]:
                flipped["done"] = True
                reader.generation = 2

        reader.on_read = flip
        with self.assertRaises(RetrievalError) as ctx:
            self._sync(stack, "s1", [{"turn": "2", "pointers": [pointer]}], 1)
        self.assertEqual(ctx.exception.code, "log_layer_gate_changed")
        self.assertTrue(flipped["done"])
        self.assertEqual(index_path.read_bytes(), bytes_before)
        self.assertIsNone(stack.log.index.get_turn("dsh", "s1", "2"))
        self.assertIsNone(
            stack.log.index.get(build_original_index_ref(pointer))
        )
        self.assertEqual(len(reader.calls), calls_before + 1)

        # Gate closed during readback → log_layer_disabled, still zero writes.
        reader2 = GatedHostReader(enabled=True, generation=5, cause="user")
        stack2 = make_log_stack(self, reader=reader2)

        def close_gate(pointer_arg, text):
            reader2.enabled = False
            reader2.cause = "user"

        fragment2 = "门控在途关闭片段"
        reader2.put("s9", "1", fragment2)
        reader2.on_read = close_gate
        pointer2 = make_log_pointer(fragment2, session="s9", turn="1")
        with self.assertRaises(RetrievalError) as ctx:
            self._sync(stack2, "s9", [{"turn": "1", "pointers": [pointer2]}], 5)
        self.assertEqual(ctx.exception.code, "log_layer_disabled")
        self.assertFalse(stack2.log.index.path.exists())

        # Gate already closed before sync: no host read, no scene/index write.
        reader3 = GatedHostReader(enabled=False, generation=3, cause="user")
        stack3 = make_log_stack(self, reader=reader3)
        reader3.put("s1", "1", "关闭时不应读取")
        pointer3 = make_log_pointer("关闭时不应读取", session="s1", turn="1")
        with self.assertRaises(RetrievalError) as ctx:
            self._sync(stack3, "s1", [{"turn": "1", "pointers": [pointer3]}], 3)
        self.assertEqual(ctx.exception.code, "log_layer_disabled")
        self.assertEqual(reader3.calls, [])
        self.assertFalse(stack3.log.index.path.exists())

    def test_sync_validation_errors_zero_write(self) -> None:
        reader = GatedHostReader(enabled=True, generation=3, cause="user")
        stack = make_log_stack(self, reader=reader)
        fragment = "校验用原文"
        reader.put("s1", "1", fragment)
        pointer = make_log_pointer(fragment, session="s1", turn="1")
        scenes_before = scalar(stack.engine, "SELECT COUNT(*) FROM scenes")
        nodes_before = scalar(stack.engine, "SELECT COUNT(*) FROM nodes")

        def expect(code, *args, **kwargs):
            with self.assertRaises(RetrievalError) as ctx:
                stack.log.sync_turns(*args, **kwargs)
            self.assertEqual(ctx.exception.code, code)

        # unknown host
        expect(
            "host_not_supported",
            "s1", str(stack.workspace),
            [{"turn": "1", "pointers": [pointer]}], 3, host="trae",
        )
        # empty turns
        expect("invalid_argument", "s1", str(stack.workspace), [], 3)
        # too many turns (17 > 16)
        many_turns = [
            {"turn": str(i), "pointers": []} for i in range(17)
        ]
        expect("invalid_argument", "s1", str(stack.workspace), many_turns, 3)
        # too many pointers (15 * 9 = 135 > 128)
        many_pointers = [
            {
                "turn": str(i),
                "pointers": [
                    make_log_pointer(f"片段{j}", session="s1", turn=str(i), start=j)
                    for j in range(9)
                ],
            }
            for i in range(15)
        ]
        expect("invalid_argument", "s1", str(stack.workspace), many_pointers, 3)
        # non-canonical turn id / invalid generation / non-list pointers
        expect(
            "invalid_argument", "s1", str(stack.workspace),
            [{"turn": "01", "pointers": []}], 3,
        )
        expect(
            "invalid_argument", "s1", str(stack.workspace),
            [{"turn": "1", "pointers": [pointer]}], True,
        )
        expect(
            "invalid_argument", "s1", str(stack.workspace),
            [{"turn": "1", "pointers": "nope"}], 3,
        )
        # pointer session/turn mismatch
        p_wrong_session = make_log_pointer(fragment, session="other", turn="1")
        expect(
            "invalid_argument", "s1", str(stack.workspace),
            [{"turn": "1", "pointers": [p_wrong_session]}], 3,
        )
        p_wrong_turn = make_log_pointer(fragment, session="s1", turn="2")
        expect(
            "invalid_argument", "s1", str(stack.workspace),
            [{"turn": "1", "pointers": [p_wrong_turn]}], 3,
        )
        p_wrong_host = make_log_pointer(fragment, host="trae", session="s1", turn="1")
        expect(
            "host_not_supported", "s1", str(stack.workspace),
            [{"turn": "1", "pointers": [p_wrong_host]}], 3,
        )
        # span over 8192 codepoints
        big = "长" * 8193
        reader.put("s1", "9", big)
        p_big = make_log_pointer(big, session="s1", turn="9")
        expect(
            "reference_pointer_out_of_range", "s1", str(stack.workspace),
            [{"turn": "9", "pointers": [p_big]}], 3,
        )
        # body over 256 KiB
        p_padded = make_log_pointer(
            fragment, session="s1", turn="1", extra={"padding": "x" * (270 * 1024)}
        )
        expect(
            "invalid_argument", "s1", str(stack.workspace),
            [{"turn": "1", "pointers": [p_padded]}], 3,
        )
        # non-existent cwd → scene_unresolved, zero index writes
        expect(
            "scene_unresolved", "s1", str(stack.root / "missing-dir"),
            [{"turn": "1", "pointers": [pointer]}], 3,
        )
        # all of the above happen before any host slice read or index/scene write
        self.assertEqual(reader.calls, [])
        self.assertFalse(stack.log.index.path.exists())
        self.assertEqual(scalar(stack.engine, "SELECT COUNT(*) FROM scenes"), scenes_before)
        self.assertEqual(scalar(stack.engine, "SELECT COUNT(*) FROM nodes"), nodes_before)

    def test_sync_scene_change_and_duplicate_pointer_dedupe(self) -> None:
        reader = GatedHostReader(enabled=True, generation=2, cause="user")
        stack = make_log_stack(self, reader=reader)
        fragment = "场景切换与去重合成片段"
        fragment2 = "去重测试的独立片段"
        reader.put("s1", "1", fragment)
        reader.put("s1", "2", fragment2)
        pointer = make_log_pointer(fragment, session="s1", turn="1")
        pointer2 = make_log_pointer(fragment2, session="s1", turn="2")
        first = self._sync(stack, "s1", [{"turn": "1", "pointers": [pointer]}], 2)
        original_scene = first["scene_id"]
        # duplicate pointer in one request → one segment, one turn row, no dup terms
        dup = self._sync(
            stack, "s1",
            [{"turn": "2", "pointers": [pointer2, dict(pointer2), dict(pointer2)]}], 2,
        )
        self.assertEqual(dup["turns"][0]["indexed"], 1)
        ref2 = build_original_index_ref(pointer2)
        self.assertEqual(stack.log.index.get_turn("dsh", "s1", "2")["ref_ids"], [ref2])
        terms = stack.log.index.peek_stats()
        self.assertEqual(terms["segments"], 2)
        # same turn under a different cwd → scene changed → replaced, not unchanged
        ws2 = stack.root / "ws2"
        ws2.mkdir()
        moved = self._sync(
            stack, "s1", [{"turn": "1", "pointers": [pointer]}], 2, cwd=ws2
        )
        turn_result = moved["turns"][0]
        new_scene = moved["scene_id"]
        self.assertNotEqual(original_scene, new_scene)
        self.assertEqual(turn_result["status"], "indexed")
        self.assertEqual(turn_result["unchanged"], False)
        self.assertEqual(turn_result["removed"], 1)
        self.assertEqual(turn_result["indexed"], 1)
        entry = stack.log.index.get(build_original_index_ref(pointer))
        self.assertEqual(entry["scene_id"], new_scene)
        old_scene_hit = stack.log.query(
            original_scene, "场景切换", source_layer="log", modes=("keyword",)
        )
        self.assertEqual(old_scene_hit["log_count"], 0)
        new_scene_hit = stack.log.query(
            new_scene, "场景切换", source_layer="log", modes=("keyword",)
        )
        self.assertEqual(new_scene_hit["log_count"], 1)
        # second sync with the new scene is now unchanged
        replay = self._sync(
            stack, "s1", [{"turn": "1", "pointers": [pointer]}], 2, cwd=ws2
        )
        self.assertEqual(replay["turns"][0]["status"], "unchanged")

    def test_sync_embedding_unavailable_vector_null_keyword_still_indexed(self) -> None:
        embedder = FakeEmbedder(dim=2, state="unavailable")
        reader = GatedHostReader(enabled=True, generation=1, cause="user")
        stack = make_log_stack(self, reader=reader, embedder=embedder)
        fragment = "嵌入不可用但关键字可检索的原文"
        reader.put("s1", "1", fragment)
        pointer = make_log_pointer(fragment, session="s1", turn="1")
        result = self._sync(stack, "s1", [{"turn": "1", "pointers": [pointer]}], 1)
        self.assertEqual(result["turns"][0]["indexed"], 1)
        entry = stack.log.index.get(build_original_index_ref(pointer))
        self.assertIsNotNone(entry)
        self.assertIsNone(entry["vector"])
        keyword = stack.log.query(
            stack.scene_id, "嵌入不可用", source_layer="log", modes=("keyword",)
        )
        self.assertEqual(keyword["log_count"], 1)
        self.assertEqual(keyword["results"][0]["readback_status"], "verified")
        semantic = stack.log.query(
            stack.scene_id, "嵌入不可用", source_layer="log", modes=("semantic",)
        )
        self.assertEqual(semantic["log_count"], 0)
        self.assertIn("log_semantic_unavailable", semantic["degraded_reasons"])

        # Embedder ready but raising on documents: keyword indexing still succeeds.
        embedder2 = FakeEmbedder(dim=2, state="ready", docs_error=RuntimeError("embed down"))
        reader2 = GatedHostReader(enabled=True, generation=1, cause="user")
        stack2 = make_log_stack(self, reader=reader2, embedder=embedder2)
        fragment2 = "嵌入异常时关键字仍要索引"
        reader2.put("s1", "1", fragment2)
        pointer2 = make_log_pointer(fragment2, session="s1", turn="1")
        result2 = self._sync(stack2, "s1", [{"turn": "1", "pointers": [pointer2]}], 1)
        self.assertEqual(result2["turns"][0]["indexed"], 1)
        self.assertFalse(result2["turns"][0]["failed"])
        entry2 = stack2.log.index.get(build_original_index_ref(pointer2))
        self.assertIsNone(entry2["vector"])
        hit = stack2.log.query(
            stack2.scene_id, "关键字仍要索引", source_layer="log", modes=("keyword",)
        )
        self.assertEqual(hit["log_count"], 1)

    def test_purge_session_gate_off_idempotent_only_derived_rows(self) -> None:
        reader = GatedHostReader(enabled=True, generation=1, cause="user")
        stack = make_log_stack(self, reader=reader)
        fa, fb = "会话甲合成原文", "会话乙合成原文"
        reader.put("sess-a", "1", fa)
        reader.put("sess-b", "1", fb)
        pa = make_log_pointer(fa, session="sess-a", turn="1")
        pb = make_log_pointer(fb, session="sess-b", turn="1")
        self._sync(stack, "sess-a", [{"turn": "1", "pointers": [pa]}], 1)
        self._sync(stack, "sess-b", [{"turn": "1", "pointers": [pb]}], 1)
        node = make_node(
            stack.engine,
            title="保留的记忆节点",
            body="节点正文",
            scene_id=stack.scene_id,
        )
        nodes_before = scalar(stack.engine, "SELECT COUNT(*) FROM nodes")
        edges_before = scalar(stack.engine, "SELECT COUNT(*) FROM edges")
        ref_a = build_original_index_ref(pa)
        ref_b = build_original_index_ref(pb)

        # Close the gate: purge must still work and must not read host originals.
        reader.enabled = False
        reader.cause = "user"
        calls_before = len(reader.calls)
        purged = stack.log.purge_session("sess-a")
        self.assertTrue(purged["ok"])
        self.assertEqual(purged["removed_segments"], 1)
        self.assertEqual(purged["removed_turns"], 1)
        self.assertGreater(purged["removed_terms"], 0)
        self.assertEqual(len(reader.calls), calls_before)
        self.assertIsNone(stack.log.index.get(ref_a))
        self.assertIsNone(stack.log.index.get_turn("dsh", "sess-a", "1"))
        self.assertIsNotNone(stack.log.index.get(ref_b))
        self.assertEqual(stack.log.index.count(), 1)
        self.assertEqual(scalar(stack.engine, "SELECT COUNT(*) FROM nodes"), nodes_before)
        self.assertEqual(scalar(stack.engine, "SELECT COUNT(*) FROM edges"), edges_before)
        self.assertEqual(stack.engine.nodes.get(node.id).id, node.id)
        # Idempotent repeats / missing session return zero counts.
        self.assertEqual(
            stack.log.purge_session("sess-a"),
            {
                "ok": True,
                "host": "dsh",
                "session": "sess-a",
                "removed_segments": 0,
                "removed_turns": 0,
                "removed_terms": 0,
            },
        )
        self.assertEqual(stack.log.purge_session("no-such-session")["removed_segments"], 0)
        # Unknown host still rejected for purge.
        with self.assertRaises(RetrievalError) as ctx:
            stack.log.purge_session("sess-b", host="trae")
        self.assertEqual(ctx.exception.code, "host_not_supported")
        # Purging with no index file / gate closed creates nothing and needs no host read.
        fresh = make_log_stack(self, reader=GatedHostReader(enabled=False, generation=1))
        result = fresh.log.purge_session("sess-a")
        self.assertEqual(result["removed_segments"], 0)
        self.assertEqual(result["removed_turns"], 0)
        self.assertEqual(result["removed_terms"], 0)
        self.assertFalse(fresh.log.index.path.exists())

    def test_status_reports_gate_index_and_parameter_fingerprint(self) -> None:
        reader = GatedHostReader(enabled=False, generation=5, cause="legacy_migrated")
        stack = make_log_stack(self, reader=reader)
        status = stack.log.status()
        self.assertFalse(status["enabled"])
        self.assertFalse(status["available"])
        self.assertEqual(status["reason"], "log_layer_disabled")
        self.assertEqual(status["disabled_cause"], "legacy_migrated")
        self.assertEqual(status["generation"], 5)
        index = status["index"]
        self.assertEqual(index["schema_version"], 2)
        self.assertIsNone(index["instance_id"])
        self.assertEqual(index["path_kind"], "bank_derived")
        self.assertEqual((index["segments"], index["sessions"], index["turns"]), (0, 0, 0))
        self.assertNotIn("legacy_source", status)
        self.assertFalse(stack.log.index.path.exists())
        # Candidate fingerprint comparison (normalised path sha256); never leaks the path.
        candidate = fingerprint_parameters_path(stack.store.source_path)
        confirmed = stack.log.status(candidate_parameters_fingerprint=candidate)
        self.assertTrue(confirmed["legacy_source"]["parameters_file_confirmed"])
        self.assertEqual(confirmed["reason"], "log_layer_disabled")
        self.assertFalse(
            stack.log.status(candidate_parameters_fingerprint="0" * 64)["legacy_source"][
                "parameters_file_confirmed"
            ]
        )
        dumped = json.dumps(confirmed, ensure_ascii=False)
        self.assertNotIn(str(stack.root), dumped)
        self.assertNotIn("overrides.json", dumped)

        # Gate on: status reflects the live index/instance id.
        reader.enabled = True
        reader.generation = 6
        fragment = "状态实例串原文"
        reader.put("s1", "1", fragment)
        pointer = make_log_pointer(fragment, session="s1", turn="1")
        self._sync(stack, "s1", [{"turn": "1", "pointers": [pointer]}], 6)
        status_on = stack.log.status()
        self.assertTrue(status_on["enabled"])
        self.assertTrue(status_on["available"])
        self.assertIsNone(status_on["reason"])
        self.assertIsNone(status_on["disabled_cause"])
        self.assertEqual(status_on["generation"], 6)
        self.assertEqual(status_on["index"]["instance_id"], stack.log.index.instance_id)
        self.assertEqual(status_on["index"]["segments"], 1)
        self.assertEqual(status_on["index"]["sessions"], 1)
        self.assertEqual(status_on["index"]["turns"], 1)

        # Deleting the disposable index while the gate is open yields a NEW
        # instance id on status so the plugin drops its checkpoints and reconciles.
        old_instance = status_on["index"]["instance_id"]
        stack.log.index.path.unlink()
        fresh_status = stack.log.status()
        new_instance = fresh_status["index"]["instance_id"]
        self.assertIsInstance(new_instance, str)
        self.assertNotEqual(new_instance, old_instance)
        self.assertEqual(fresh_status["index"]["segments"], 0)

        # Generation change on the gate updates status (hot, never cached).
        reader.generation = 7
        self.assertEqual(stack.log.status()["generation"], 7)


class LogSearchDoubleLayerTests(unittest.TestCase):
    def test_semantic_mode_uses_vectors_and_time_mode_filters(self) -> None:
        embedder = FakeEmbedder(
            dim=2,
            doc_vectors={"量子": [1.0, 0.0], "烹饪": [0.0, 1.0]},
            query_vector=[1.0, 0.0],
        )
        reader = GatedHostReader(enabled=True, generation=1)
        now = 1798588800.0
        f1 = "量子原始记录"
        f2 = "烹饪原始记录"
        reader.put("s", "t1", f1)
        reader.put("s", "t2", f2)
        stack = make_log_stack(self, reader=reader, embedder=embedder)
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
            stack.scene_id, "任意", source_layer="log", modes=("time",),
            after=now - 86400, before=now,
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

    def test_double_layer_labels_memory_first_dedup_and_readonly(self) -> None:
        reader = GatedHostReader(enabled=True, generation=1)
        fragment = "量子记忆的原始片段"
        other = "另一段量子记忆的原始记录"
        reader.put("s", "t1", fragment)
        reader.put("s", "t2", other)
        stack = make_log_stack(self, reader=reader)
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

        def counts():
            return {
                "nodes": scalar(stack.engine, "SELECT COUNT(*) FROM nodes"),
                "edges": scalar(stack.engine, "SELECT COUNT(*) FROM edges"),
                "events": scalar(stack.engine, "SELECT COUNT(*) FROM edge_events"),
            }

        before = counts()
        result = stack.log.query(
            stack.scene_id, "量子记忆", source_layer="all", modes=("keyword",), top_k=10
        )
        self.assertEqual(counts(), before)
        self.assertFalse(result["retrieval"]["query_id_issued"])
        self.assertTrue(result["retrieval"]["read_only"])
        self.assertNotIn("query_id", result)
        layers = [item["source_layer"] for item in result["results"]]
        self.assertIn("memory", layers)
        self.assertIn("log", layers)
        self.assertEqual(result["memory_count"], 1)
        self.assertEqual(result["log_count"], 1)
        for item in result["results"]:
            if item["source_layer"] == "memory":
                self.assertEqual(item["source_layer_label"], "记忆层")
                self.assertIn("node_id", item)
            else:
                self.assertEqual(item["source_layer_label"], "原文层")
                self.assertIn("ref_id", item)
                self.assertIn("reference_pointers", item)
                self.assertEqual(item["readback_status"], "verified")
        log_meta = result["retrieval"]["log_layer"]
        self.assertEqual(log_meta["source_layer_label"], "原文层")
        self.assertIsNone(log_meta["reason"])
        self.assertIsNone(log_meta["disabled_cause"])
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
        self.assertFalse(memory_only["degraded"])
        self.assertEqual(counts(), before)
        # source_layer=log never pretends memory hits are original-layer hits
        log_only = stack.log.query(
            stack.scene_id, "量子记忆", source_layer="log", modes=("keyword",)
        )
        self.assertTrue(all(item["source_layer"] == "log" for item in log_only["results"]))
        self.assertEqual(log_only["memory_count"], 0)

    def test_enabled_keyword_hit_simple_full_tiers_and_readback(self) -> None:
        reader = GatedHostReader(enabled=True, generation=1)
        fragment = "量子记忆的原始日志片段"
        reader.put("s1", "t1", fragment)
        stack = make_log_stack(self, reader=reader)
        indexed = stack.log.index_text(
            fragment, session="s1", turn="t1", scene_id=stack.scene_id, ts=100.0
        )
        self.assertEqual(indexed["pointer"]["host"], "dsh")
        simple = stack.log.query(
            stack.scene_id, "量子记忆", source_layer="log", modes=("keyword",),
            include_content=False,
        )
        self.assertEqual(simple["log_count"], 1)
        self.assertEqual(simple["memory_count"], 0)
        item = simple["results"][0]
        self.assertEqual(item["source_layer"], "log")
        self.assertEqual(item["source_layer_label"], "原文层")
        self.assertEqual(item["readback_status"], "verified")
        self.assertIn("量子记忆", item["snippet"])
        self.assertNotIn("content", item)
        self.assertEqual(item["reference_pointers"][0]["session"], "s1")
        full = stack.log.query(
            stack.scene_id, "量子记忆", source_layer="log", modes=("keyword",),
            include_content=True,
        )
        self.assertEqual(full["results"][0]["content"], fragment)
        self.assertFalse(full["degraded"])
        self.assertEqual(full["results"][0]["reference_pointers"][0]["sha256"], sha256_hex(fragment))

    def test_codepoint_offsets_and_utf8_sha_on_emoji_combining_crlf(self) -> None:
        reader = GatedHostReader(enabled=True, generation=1)
        fragment = "中文🙂e\u0301\r\n第二行😀"
        reader.put("s1", "1", fragment)
        stack = make_log_stack(self, reader=reader)
        pointer = make_log_pointer(fragment, session="s1", turn="1")
        self.assertEqual(pointer["offset"], {"start": 0, "end": len(fragment)})
        self.assertEqual(pointer["sha256"], sha256_hex(fragment))
        stack.log.index_text(fragment, session="s1", turn="1", scene_id=stack.scene_id)
        hit = stack.log.query(
            stack.scene_id, "第二行", source_layer="log", modes=("keyword",),
            include_content=True,
        )
        self.assertEqual(hit["log_count"], 1)
        self.assertEqual(hit["results"][0]["content"], fragment)
        self.assertEqual(hit["results"][0]["readback_status"], "verified")
        # One changed byte (same length) → hash mismatch, no fabricated content.
        reader.put("s1", "1", fragment.replace("😀", "😁"))
        bad = stack.log.query(
            stack.scene_id, "第二行", source_layer="log", modes=("keyword",),
            include_content=True,
        )
        self.assertEqual(bad["results"][0]["readback_status"], "failed")
        self.assertEqual(bad["results"][0]["reason"], "reference_hash_mismatch")
        self.assertNotIn("content", bad["results"][0])
        self.assertNotIn("snippet", bad["results"][0])
        self.assertIn("readback_failed", bad["degraded_reasons"])

    def test_readback_tamper_offset_and_cleanup_fail_without_fabrication(self) -> None:
        reader = GatedHostReader(enabled=True, generation=1)
        fragment = "宿主原文片段XYZ"
        reader.put("s", "t1", fragment)
        stack = make_log_stack(self, reader=reader)
        stack.log.index_text(fragment, session="s", turn="t1", scene_id=stack.scene_id, ts=100.0)

        def query_full():
            return stack.log.query(
                stack.scene_id, "宿主原文", source_layer="log",
                modes=("keyword",), include_content=True,
            )

        reader.put("s", "t1", "宿主原文片断XYZ")  # same length, 1 char changed
        tampered = query_full()
        item = tampered["results"][0]
        self.assertEqual(item["readback_status"], "failed")
        self.assertEqual(item["reason"], "reference_hash_mismatch")
        self.assertNotIn("content", item)
        self.assertNotIn("snippet", item)
        self.assertIn("readback_failed", tampered["degraded_reasons"])

        reader.put("s", "t1", "宿主原文")  # truncated → out of range
        truncated = query_full()
        self.assertEqual(truncated["results"][0]["reason"], "reference_pointer_out_of_range")
        self.assertNotIn("content", truncated["results"][0])

        reader.hosts.pop(("s", "t1"))  # host cleanup
        cleaned = query_full()
        self.assertEqual(cleaned["results"][0]["readback_status"], "failed")
        self.assertEqual(cleaned["results"][0]["reason"], "reference_pointer_not_found")
        self.assertNotIn("content", cleaned["results"][0])
        self.assertNotIn(fragment, json.dumps(cleaned, ensure_ascii=False))

    def test_index_rebuild_and_no_full_original_copy_anywhere(self) -> None:
        reader = GatedHostReader(enabled=True, generation=1)
        frag1 = "原始日志甲 SENTINEL_ORIGINAL_ONLY_93847"
        frag2 = "原始日志乙 SECOND_UNIQUE_ORIGINAL_5521"
        reader.put("s", "t1", frag1)
        reader.put("s", "t2", frag2)
        stack = make_log_stack(self, reader=reader)
        p1 = make_log_pointer(frag1, session="s", turn="t1")
        p2 = make_log_pointer(frag2, session="s", turn="t2")
        stack.log.index_text(frag1, session="s", turn="t1", scene_id=stack.scene_id, ts=1.0)
        stack.log.index_text(frag2, session="s", turn="t2", scene_id=stack.scene_id, ts=2.0)
        before = stack.log.query(
            stack.scene_id, "原始日志", source_layer="log", modes=("keyword",), top_k=10
        )
        before_ids = sorted(item["ref_id"] for item in before["results"])
        self.assertEqual(len(before_ids), 2)
        # no original text bytes in any bank file (main DB, cache, derived index, params)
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
        instance_before = stack.log.index.instance_id
        stack.log.index.path.unlink()
        after_delete = stack.log.query(
            stack.scene_id, "原始日志", source_layer="log", modes=("keyword",), top_k=10
        )
        self.assertEqual(after_delete["log_count"], 0)
        self.assertFalse(stack.log.index.path.exists())  # query did not recreate it
        rebuilt = stack.log.rebuild(pointers=[p1, p2], scene_id=stack.scene_id)
        self.assertEqual(rebuilt["indexed"], 2)
        self.assertEqual(rebuilt["failed"], [])
        self.assertNotEqual(rebuilt["instance_id"], instance_before)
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
        reader = GatedHostReader(enabled=True, generation=1)
        fragment = "可钻取的原始片段"
        reader.put("s", "t1", fragment)
        stack = make_log_stack(self, reader=reader)
        indexed = stack.log.index_text(
            fragment, session="s", turn="t1", scene_id=stack.scene_id, ts=5.0
        )
        ref_id = indexed["ref_id"]
        nodes_before = scalar(stack.engine, "SELECT COUNT(*) FROM nodes")
        edges_before = scalar(stack.engine, "SELECT COUNT(*) FROM edges")
        drilled = stack.log.drill(ref_id)
        self.assertEqual(drilled["content"], fragment)
        self.assertEqual(drilled["readback_status"], "verified")
        self.assertEqual(drilled["source_layer_label"], "原文层")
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
        self.assertEqual(attached.reference_text, fragment)
        self.assertEqual(attached.reference_pointers, (pointer,))
        self.assertEqual(attached.original_index_refs, (ref_id,))
        drilled3 = stack.log.drill(ref_id)
        self.assertEqual(set(drilled3["deposited_node_ids"]), {node.id, plain.id})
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
        read_only_again = stack.retrieval.query(stack.scene_id, query_text, read_only=True)
        self.assertTrue(read_only_again["matches"])
        self.assertEqual(counts(), after_normal)
        item = via_log["results"][0]
        self.assertEqual(item["node_id"], node.id)
        self.assertEqual(item["source_layer"], "memory")
        self.assertEqual(item["source_layer_label"], "记忆层")


class LogSearchPerformanceAndPrivacyTests(unittest.TestCase):
    def test_2000_segment_keyword_query_under_one_second(self) -> None:
        reader = GatedHostReader(enabled=True, generation=1, cause="user")
        stack = make_log_stack(self, reader=reader)
        turn_count, per_turn = 40, 50
        total = turn_count * per_turn
        self.assertEqual(total, 2000)
        index = stack.log.index
        for turn_index in range(turn_count):
            turn_id = str(turn_index)
            fragments = [
                f"量子性能合成片段 轮次{turn_index:03d} 序号{part:03d} 填充文本"
                for part in range(per_turn)
            ]
            turn_text = "\n".join(fragments)
            reader.put("perf-session", turn_id, turn_text)
            rows = []
            cursor = 0
            for fragment in fragments:
                pointer = make_log_pointer(
                    fragment,
                    session="perf-session",
                    turn=turn_id,
                    start=cursor,
                )
                rows.append(
                    {
                        "pointer": pointer,
                        "text": fragment,
                        "term_hashes": sorted(set(keyword_token_hashes(fragment))),
                    }
                )
                cursor += len(fragment) + 1
            index.replace_turn(
                "dsh", "perf-session", turn_id, scene_id=stack.scene_id,
                rows=rows, ts=1000.0 + turn_index,
            )
        self.assertEqual(index.count(), total)
        started = time.perf_counter()
        result = stack.log.query(
            stack.scene_id,
            "量子性能",
            source_layer="log",
            modes=("keyword",),
            top_k=10,
        )
        elapsed = time.perf_counter() - started
        self.assertEqual(result["log_count"], 10)
        self.assertEqual(result["memory_count"], 0)
        self.assertTrue(
            all(item["readback_status"] == "verified" for item in result["results"])
        )
        self.assertFalse(result["degraded"])
        self.assertLess(
            elapsed, 1.0, f"2000-segment keyword query took {elapsed:.3f}s (>=1s)"
        )

    def test_200_turn_synthetic_sync_under_60s_and_unchanged_refresh(self) -> None:
        reader = GatedHostReader(enabled=True, generation=1, cause="user")
        stack = make_log_stack(self, reader=reader)
        session = "synthetic-200"
        turns = []
        for i in range(200):
            fragment = f"合成第{i:03d}轮 量子补齐测试 用户原文"
            turn_id = str(i)
            reader.put(session, turn_id, fragment)
            turns.append(
                {
                    "turn": turn_id,
                    "ts": 1798588800.0 + i,
                    "pointers": [
                        make_log_pointer(fragment, session=session, turn=turn_id)
                    ],
                }
            )
        batches = [turns[i : i + 16] for i in range(0, len(turns), 16)]
        self.assertEqual(len(batches), 13)
        started = time.perf_counter()
        for batch in batches:
            result = stack.log.sync_turns(
                session, str(stack.workspace), batch, 1
            )
            self.assertTrue(all(t["status"] == "indexed" for t in result["turns"]))
            self.assertTrue(all(t["indexed"] == 1 for t in result["turns"]))
        elapsed = time.perf_counter() - started
        self.assertEqual(stack.log.index.count(), 200)
        self.assertLess(elapsed, 60.0, f"200-turn sync took {elapsed:.3f}s (>=60s)")
        reads = len(reader.calls)
        self.assertEqual(reads, 200)
        # Unchanged refresh: no readback, no new rows, all turns skipped.
        started_refresh = time.perf_counter()
        for batch in batches:
            result = stack.log.sync_turns(
                session, str(stack.workspace), batch, 1
            )
            self.assertTrue(all(t["unchanged"] for t in result["turns"]))
        refresh_elapsed = time.perf_counter() - started_refresh
        self.assertEqual(len(reader.calls), reads)
        self.assertEqual(stack.log.index.count(), 200)
        self.assertLess(refresh_elapsed, 60.0)

    def test_no_original_marker_persisted_after_sync_and_query(self) -> None:
        reader = GatedHostReader(enabled=True, generation=1, cause="user")
        stack = make_log_stack(self, reader=reader)
        marker = "PRIVACY_SENTINEL_T1855_NO_RAW_COPY_8842"
        fragment = f"用户原文标记 {marker} 仅在宿主"
        reader.put("s1", "1", fragment)
        pointer = make_log_pointer(fragment, session="s1", turn="1")
        result = stack.log.sync_turns(
            "s1",
            str(stack.workspace),
            [{"turn": "1", "pointers": [pointer]}],
            1,
        )
        self.assertEqual(result["turns"][0]["indexed"], 1)
        hit = stack.log.query(
            stack.scene_id, "用户原文标记", source_layer="log",
            modes=("keyword",), include_content=True,
        )
        self.assertEqual(hit["log_count"], 1)
        self.assertEqual(hit["results"][0]["content"], fragment)
        for path in stack.root.rglob("*"):
            if not path.is_file():
                continue
            data = path.read_bytes()
            self.assertNotIn(marker.encode("utf-8"), data, str(path))
            self.assertNotIn(fragment.encode("utf-8"), data, str(path))
        # The derived index columns still have no original-text column.
        connection = sqlite3.connect(str(stack.log.index.path))
        try:
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(log_segments)")
            }
        finally:
            connection.close()
        for forbidden in ("content", "text", "body", "raw_text", "original_text"):
            self.assertNotIn(forbidden, columns)


if __name__ == "__main__":
    unittest.main()
