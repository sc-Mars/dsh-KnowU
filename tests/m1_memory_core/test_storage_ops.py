import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from m1_memory_core.storage import (
    Actor,
    BankSettings,
    EdgeMetaWrite,
    NodeCreate,
    NodeMetaWrite,
    StorageError,
    StorageRuntime,
    WriteContext,
)
from m1_memory_core.storage import (
    EdgeComposeParams,
    MemoryEngine,
    NodeLimits,
    StorageLimits,
)
from m1_memory_core.storage.coordinator import WriteCoordinator
from m1_memory_core.storage.operations import NodeCreateOp, StructuralCreateOp
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    SeqIdFactory,
    context,
    default_limits,
    default_node_limits,
    default_params,
    make_engine,
    make_node,
    observation_evidence,
    program_actor,
    uri_source,
    user_actor,
)


class StorageOperationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-ops-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = MutableClock()
        self.engine = make_engine(self.root, clock=self.clock)
        self.addCleanup(self.engine.close)
        self.actor = user_actor()

    def test_single_writer_serializes_concurrent_writes_without_lost_updates(self):
        a = make_node(self.engine, title="并发甲", body="正文甲")
        b = make_node(self.engine, title="并发乙", body="正文乙")
        edge = self.engine.edges.get_or_create_related(
            a.id, b.id, self.actor, context(self.engine, "op:conc-edge", self.actor)
        )
        barrier = threading.Barrier(8)

        def worker(index):
            barrier.wait(timeout=10)
            errors = []
            for attempt in range(2):
                try:
                    ctx = context(self.engine, f"op:conc:{index}:{attempt}", self.actor)
                    self.engine.edges.append_related_delta(
                        edge.id, "U", "+", 0.05, [], self.actor, self.engine.edge_params, ctx
                    )
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
            return errors

        with ThreadPoolExecutor(max_workers=8) as pool:
            all_errors = [error for result in pool.map(worker, range(8)) for error in result]
        self.assertEqual(all_errors, [])
        snapshot = self.engine.edges.get_snapshot(edge.id)
        self.assertAlmostEqual(snapshot.u, 0.8, places=9)
        events = self.engine.ledger.read_events(edge.id)
        self.assertEqual(len(events), 17)
        self.assertEqual(len({event.operation_id for event in events}), 17)
        self.assertTrue(self.engine.store_log.verify_chain().ok)

        def create_node(index):
            ctx = context(self.engine, f"op:conc-node:{index}", self.actor)
            return self.engine.nodes.insert(
                NodeCreate(
                    title=f"并发节点{index}",
                    body=f"并发正文{index}",
                    source_kind="user",
                    source_refs=uri_source(),
                    evidence=observation_evidence(),
                ),
                ctx,
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            created = list(pool.map(create_node, range(8)))
        self.assertEqual(len({record.id for record in created}), 8)
        self.assertTrue(all(self.engine.nodes.get(record.id) is not None for record in created))
        self.assertTrue(self.engine.store_log.verify_chain().ok)

    def test_batch_transaction_is_atomic_and_shares_transaction_id(self):
        existing = make_node(self.engine, title="批处理锚点", body="正文")
        log_before = len(list(self.engine.store_log.read_all()))
        node_count = self.engine.nodes.count()
        good = NodeCreate(
            id="node:batch-new",
            title="批内节点",
            body="批内正文",
            source_kind="user",
            source_refs=uri_source(),
            evidence=observation_evidence(),
        )
        ctx = context(self.engine, "op:batch-fail", self.actor)
        with self.assertRaises(StorageError) as err:
            self.engine.submit_batch(
                [
                    NodeCreateOp(good),
                    StructuralCreateOp("node:batch-new", "node:batch-new", observation_evidence(), "user:alice"),
                ],
                ctx,
            )
        self.assertEqual(err.exception.code, "E_EDGE_VALIDATION")
        self.assertIsNone(self.engine.nodes.get("node:batch-new"))
        self.assertEqual(self.engine.nodes.count(), node_count)
        self.assertEqual(len(list(self.engine.store_log.read_all())), log_before)
        ctx = context(self.engine, "op:batch-ok", self.actor)
        result = self.engine.submit_batch(
            [
                NodeCreateOp(good),
                StructuralCreateOp("node:batch-new", existing.id, observation_evidence(), "user:alice"),
            ],
            ctx,
        )
        self.assertEqual(len(result.results), 2)
        self.assertIsNotNone(self.engine.nodes.get("node:batch-new"))
        edge = result.results[1]
        self.assertEqual(self.engine.edges.get(edge.id).type, "structural")
        entries = [entry for entry in self.engine.store_log.read_all() if entry.op_id == "op:batch-ok"]
        self.assertEqual(len(entries), 2)
        self.assertEqual(len({entry.tx_id for entry in entries}), 1)
        self.assertEqual(entries[0].tx_id, result.tx_id)
        self.assertTrue(self.engine.store_log.verify_chain().ok)

    def test_write_context_is_required_single_use_and_batch_limited(self):
        node = NodeCreate(
            title="上下文节点",
            body="正文",
            source_kind="user",
            source_refs=uri_source(),
            evidence=observation_evidence(),
        )
        with self.assertRaises(StorageError) as err:
            self.engine.nodes.insert(node, None)
        self.assertEqual(err.exception.code, "E_WRITE_CONTEXT_REQUIRED")
        forged = WriteContext(operation_id="op:forged", actor=self.actor)
        with self.assertRaises(StorageError) as err:
            self.engine.nodes.insert(node, forged)
        self.assertEqual(err.exception.code, "E_WRITE_CONTEXT_INVALID")
        ctx = context(self.engine, "op:one-use", self.actor)
        self.engine.nodes.insert(node, ctx)
        with self.assertRaises(StorageError) as err:
            self.engine.nodes.insert(node, ctx)
        self.assertEqual(err.exception.code, "E_WRITE_CONTEXT_INVALID")
        limited_root = self.root / "limited"
        limited = make_engine(
            limited_root, clock=self.clock, limits=default_limits(tx_batch_max=1)
        )
        self.addCleanup(limited.close)
        ctx2 = context(limited, "op:batch-limit", self.actor)
        node2 = NodeCreate(
            title="超批节点",
            body="正文",
            source_kind="user",
            source_refs=uri_source(),
            evidence=observation_evidence(),
        )
        with self.assertRaises(StorageError) as err:
            limited.submit_batch([NodeCreateOp(node2), NodeCreateOp(node2)], ctx2)
        self.assertEqual(err.exception.code, "E_TX_BATCH_TOO_LARGE")
        # The context is not consumed when the batch size check fails before queueing.
        created = limited.submit(NodeCreateOp(node2), ctx2).first
        self.assertEqual(created.title, "超批节点")

    def test_write_queue_full_is_structured(self):
        started = threading.Event()
        release = threading.Event()

        def worker(job):
            started.set()
            release.wait(timeout=10)
            return job.token

        coordinator = WriteCoordinator(worker, max_queue=1)
        self.addCleanup(coordinator.close)
        from concurrent.futures import Future

        first = SimpleNamespace(token="first", future=Future())
        coordinator.enqueue(first)
        self.assertTrue(started.wait(timeout=5))
        second = SimpleNamespace(token="second", future=Future())
        coordinator.enqueue(second)
        third = SimpleNamespace(token="third", future=Future())
        with self.assertRaises(StorageError) as err:
            coordinator.enqueue(third)
        self.assertEqual(err.exception.code, "E_WRITE_QUEUE_FULL")
        release.set()
        self.assertEqual(first.future.result(timeout=5), "first")
        self.assertEqual(second.future.result(timeout=5), "second")
        coordinator.close()
        with self.assertRaises(StorageError) as err:
            coordinator.enqueue(SimpleNamespace(token="late", future=Future()))
        self.assertEqual(err.exception.code, "E_ENGINE_CLOSED")

    def test_sidecar_defaults_versioned_append_validation_and_corrupt_lines(self):
        node = make_node(self.engine, title="sidecar节点", body="正文")
        default_meta = self.engine.sidecar.read_node_meta(node.id)
        self.assertEqual(
            (
                default_meta.meta_version,
                default_meta.scope,
                default_meta.valid_from,
                default_meta.valid_until,
                default_meta.polarity,
                default_meta.anchor,
            ),
            (0, "general", None, None, "none", None),
        )
        ctx = context(self.engine, "op:meta1", self.actor)
        first = self.engine.sidecar.append_node_meta(
            NodeMetaWrite(
                object_id=node.id,
                scope="project",
                valid_from="2026-12-30T00:00:00.000Z",
                valid_until="2027-01-30T00:00:00.000Z",
                polarity="negative",
            ),
            ctx,
        )
        self.assertEqual(first.meta_version, 1)
        node_meta_path = self.engine.sidecar.node_meta_path
        raw_after_first = node_meta_path.read_bytes()
        second = self.engine.sidecar.append_node_meta(
            NodeMetaWrite(object_id=node.id, scope="task", polarity="positive"),
            context(self.engine, "op:meta2", self.actor),
        )
        self.assertEqual(second.meta_version, 2)
        self.assertTrue(node_meta_path.read_bytes().startswith(raw_after_first))
        resolved = self.engine.sidecar.read_node_meta(node.id)
        self.assertEqual((resolved.meta_version, resolved.scope, resolved.polarity), (2, "task", "positive"))
        self.assertIsNone(resolved.valid_from)
        line_count = len(node_meta_path.read_text(encoding="utf-8").splitlines())
        invalid_records = [
            NodeMetaWrite(object_id=node.id, scope=""),
            NodeMetaWrite(object_id=node.id, scope="x" * 65),
            NodeMetaWrite(object_id=node.id, polarity="mixed"),
            NodeMetaWrite(
                object_id=node.id,
                valid_from="2027-01-01T00:00:00.000Z",
                valid_until="2026-01-01T00:00:00.000Z",
            ),
            NodeMetaWrite(
                object_id=node.id,
                anchor={"kind": "scene", "bind_key": "/x", "binding": {}},
            ),
            NodeMetaWrite(object_id=node.id, valid_from="not-a-time"),
        ]
        for index, record in enumerate(invalid_records):
            with self.subTest(index=index):
                with self.assertRaises(StorageError) as err:
                    self.engine.sidecar.append_node_meta(
                        record, context(self.engine, f"op:bad-meta-{index}", self.actor)
                    )
                self.assertEqual(err.exception.code, "E_SIDECAR_INVALID")
        self.assertEqual(len(node_meta_path.read_text(encoding="utf-8").splitlines()), line_count)
        with self.assertRaises(StorageError) as err:
            self.engine.sidecar.append_node_meta(
                NodeMetaWrite(object_id="node:missing", scope="general"),
                context(self.engine, "op:meta-missing", self.actor),
            )
        self.assertEqual(err.exception.code, "E_NODE_NOT_FOUND")
        # A corrupt line and an unknown-key line are skipped/ignored with structured warnings.
        corrupt_write = (
            json.dumps(
                {
                    "v": 1,
                    "object_id": node.id,
                    "meta_version": 3,
                    "scope": "unknown-key",
                    "valid_from": None,
                    "valid_until": None,
                    "polarity": "neutral",
                    "extra_key": "ignored",
                    "updated_at": "2026-12-30T00:00:00.000Z",
                    "updated_by": "user:alice",
                    "op_id": "op:raw",
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        with open(node_meta_path, "a", encoding="utf-8") as handle:
            handle.write('{"v":1,"object_id":"broken"\n')
            handle.write(corrupt_write)
        warnings_read = self.engine.sidecar.read_node_meta(node.id)
        codes = {warning["code"] for warning in warnings_read.warnings}
        self.assertIn("sidecar_corrupt_line", codes)
        self.assertIn("sidecar_unknown_key", codes)
        self.assertEqual(warnings_read.meta_version, 3)
        self.assertEqual(warnings_read.scope, "unknown-key")
        self.assertIsNotNone(self.engine.nodes.get(node.id))
        edge = self.engine.edges.get_or_create_related(
            node.id,
            make_node(self.engine, title="sidecar另一节点", body="正文").id,
            self.actor,
            context(self.engine, "op:meta-edge", self.actor),
        )
        edge_meta = self.engine.sidecar.append_edge_meta(
            EdgeMetaWrite(object_id=edge.id, scope="edge-scope", polarity="neutral"),
            context(self.engine, "op:emeta", self.actor),
        )
        self.assertEqual(edge_meta.meta_version, 1)
        self.assertEqual(self.engine.sidecar.read_edge_meta(edge.id).scope, "edge-scope")
        self.assertEqual(self.engine.sidecar.read_edge_meta("edge:missing").meta_version, 0)

    def test_sidecar_rebuild_from_store_log_quarantines_and_reports(self):
        node = make_node(self.engine, title="重建节点", body="正文")
        self.engine.sidecar.append_node_meta(
            NodeMetaWrite(object_id=node.id, scope="project", polarity="negative"),
            context(self.engine, "op:rb-meta1", self.actor),
        )
        self.engine.sidecar.append_node_meta(
            NodeMetaWrite(object_id=node.id, scope="task", polarity="positive"),
            context(self.engine, "op:rb-meta2", self.actor),
        )
        other = make_node(self.engine, title="重建另一节点", body="正文")
        edge = self.engine.edges.get_or_create_related(
            node.id, other.id, self.actor, context(self.engine, "op:rb-edge", self.actor)
        )
        self.engine.sidecar.append_edge_meta(
            EdgeMetaWrite(object_id=edge.id, scope="edge-scope"),
            context(self.engine, "op:rb-emeta", self.actor),
        )
        scene = self.engine.scenes.bind_workspace(
            "/work/rebuild", context(self.engine, "op:rb-scene", self.actor)
        )
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            counts_before = {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("nodes", "edges", "edge_events", "scenes", "edge_event_segments")
            }
        finally:
            conn.close()
        node_meta_path = self.engine.sidecar.node_meta_path
        edge_meta_path = self.engine.sidecar.edge_meta_path
        node_meta_path.write_text("garbage line\n", encoding="utf-8")
        edge_meta_path.write_text("", encoding="utf-8")
        report = self.engine.sidecar.rebuild(context(self.engine, "op:rebuild-sidecar", program_actor()))
        self.assertEqual(report.status, "ok")
        self.assertEqual(report.rebuilt_records, 3)
        self.assertEqual(report.objects["edge_meta"], 1)
        self.assertEqual(report.objects["node_meta"], 2)  # node meta + recovered scene anchor
        self.assertEqual(report.defaulted_objects, 1)  # other node has no meta record
        self.assertIsNotNone(report.quarantined_path)
        self.assertTrue((self.engine.bank_dir / report.quarantined_path / "node_meta.jsonl").is_file())
        self.assertEqual(report.recovered_scene_anchors, 0)  # anchor meta came from store_log itself
        rebuilt = self.engine.sidecar.read_node_meta(node.id)
        self.assertEqual((rebuilt.meta_version, rebuilt.scope, rebuilt.polarity), (2, "task", "positive"))
        self.assertEqual(self.engine.sidecar.read_edge_meta(edge.id).scope, "edge-scope")
        anchor_meta = self.engine.sidecar.read_node_meta(scene.scene_anchor_id)
        self.assertEqual(anchor_meta.anchor["bind_key"], "/work/rebuild")
        self.assertTrue(list((self.engine.reports_dir).glob("sidecar-rebuild-*.json")))
        conn = sqlite3.connect(str(self.engine.db_path))
        try:
            counts_after = {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("nodes", "edges", "edge_events", "scenes", "edge_event_segments")
            }
        finally:
            conn.close()
        self.assertEqual(counts_before, counts_after)
        # Scene anchor binding can be recovered from the scenes table when the log has no anchor meta record.
        from m1_memory_core.storage.sidecar import SidecarFiles
        from m1_memory_core.storage.store_log import StoreLog
        from types import SimpleNamespace

        orphan_dir = self.root / "orphan-bank"
        orphan_sidecar = SidecarFiles(orphan_dir / "sidecar", scope_max_chars=64, clock=self.clock)
        orphan_log = StoreLog(orphan_dir / "logs", segment_max_bytes=1024 * 1024, clock=self.clock)
        orphan_anchor = "anchor:v1:scene:" + "c" * 32
        fake_scene = SimpleNamespace(
            scene_id="scene:orphan",
            scene_anchor_id=orphan_anchor,
            workspace_path="/work/orphan",
            updated_at="2026-12-30T00:00:00.000Z",
        )
        orphan_report = orphan_sidecar.rebuild(
            orphan_log,
            bank_dir=orphan_dir,
            node_ids=[orphan_anchor],
            edge_ids=[],
            scenes=[fake_scene],
        )
        self.assertEqual(orphan_report.status, "ok")
        self.assertEqual(orphan_report.recovered_scene_anchors, 1)
        orphan_meta = orphan_sidecar.read_node_meta(orphan_anchor)
        self.assertEqual(orphan_meta.anchor["binding"]["scene_id"], "scene:orphan")
        # Degraded mode: corrupted store_log leaves sidecar files untouched and reports degraded.
        logs_segment = self.engine.store_log.segment_paths()[0]
        original_log = logs_segment.read_bytes()
        tampered = original_log.replace(b'"node_create"', b'"node_tamper"', 1)
        logs_segment.write_bytes(tampered)
        sidecar_before = (node_meta_path.read_bytes(), edge_meta_path.read_bytes())
        degraded = self.engine.sidecar.rebuild(context(self.engine, "op:rebuild-degraded", program_actor()))
        self.assertEqual(degraded.status, "degraded")
        self.assertEqual(degraded.rebuilt_records, 0)
        self.assertIsNone(degraded.quarantined_path)
        self.assertTrue(any(warning["code"] == "store_log_unavailable" for warning in degraded.warnings))
        self.assertEqual((node_meta_path.read_bytes(), edge_meta_path.read_bytes()), sidecar_before)
        self.assertIsNotNone(self.engine.nodes.get(node.id))

    def test_store_log_failure_returns_warning_and_retries_pending(self):
        original = self.engine._store_log.append_draft
        state = {"failed": False}

        def flaky(*args, **kwargs):
            if not state["failed"]:
                state["failed"] = True
                raise OSError("simulated disk full")
            return original(*args, **kwargs)

        self.engine._store_log.append_draft = flaky
        node = NodeCreate(
            title="日志失败节点",
            body="正文",
            source_kind="user",
            source_refs=uri_source(),
            evidence=observation_evidence(),
        )
        result = self.engine.submit(NodeCreateOp(node), context(self.engine, "op:log-fail", self.actor))
        self.assertEqual(len(result.results), 1)
        self.assertTrue(any(warning["code"] == "store_log_pending" for warning in result.warnings))
        second = self.engine.submit(
            NodeCreateOp(
                NodeCreate(
                    title="日志恢复节点",
                    body="正文",
                    source_kind="user",
                    source_refs=uri_source(),
                    evidence=observation_evidence(),
                )
            ),
            context(self.engine, "op:log-recover", self.actor),
        )
        self.assertFalse(any(warning["code"] == "store_log_pending" for warning in second.warnings))
        entries = list(self.engine.store_log.read_all())
        self.assertEqual(
            [entry.op_id for entry in entries if entry.event_type == "node_create"],
            ["op:log-fail", "op:log-recover"],
        )
        self.assertTrue(self.engine.store_log.verify_chain().ok)

    def test_bank_isolation_runtime_lifecycle_and_reopen_persistence(self):
        runtime = StorageRuntime(
            settings=BankSettings(self.root, "main.knowu.db", "banks/{bank_id}"),
            storage_limits=default_limits(),
            node_limits=default_node_limits(),
            edge_params=default_params(),
            clock=self.clock,
            id_factory=SeqIdFactory(),
        )
        bank_a = runtime.open_bank("alpha")
        bank_b = runtime.open_bank("beta")
        self.assertIs(runtime.open_bank("alpha"), bank_a)
        self.assertEqual(bank_a.db_path, self.root / "banks" / "alpha" / "main.knowu.db")
        self.assertEqual(bank_b.db_path, self.root / "banks" / "beta" / "main.knowu.db")
        node = make_node(bank_a, title="仅A库", body="正文")
        self.assertEqual(bank_a.nodes.count(), 1)
        self.assertEqual(bank_b.nodes.count(), 0)
        self.assertIsNone(bank_b.nodes.get(node.id))
        self.assertTrue((bank_a.bank_dir / "sidecar").is_dir())
        self.assertTrue((bank_b.bank_dir / "logs").is_dir())
        self.assertFalse((bank_b.bank_dir / "sidecar" / "node_meta.jsonl").exists())
        runtime.close_all()
        with self.assertRaises(StorageError) as err:
            runtime.open_bank("alpha")
        self.assertEqual(err.exception.code, "E_ENGINE_CLOSED")
        with self.assertRaises(StorageError) as err:
            RuntimeError = BankSettings(Path("."), "main.knowu.db", "banks/{bank_id}").bank_dir("../escape")
        self.assertEqual(err.exception.code, "E_BANK_ID_INVALID")

    def test_reopen_persists_node_edge_snapshot_sidecar_and_verifies(self):
        a = make_node(self.engine, title="持久甲", body="正文甲")
        b = make_node(self.engine, title="持久乙", body="正文乙")
        edge = self.engine.edges.get_or_create_related(
            a.id, b.id, self.actor, context(self.engine, "op:persist-edge", self.actor)
        )
        self.engine.edges.append_related_delta(
            edge.id, "A", "+", 0.2, [], self.actor, self.engine.edge_params,
            context(self.engine, "op:persist-delta", self.actor),
        )
        self.engine.sidecar.append_node_meta(
            NodeMetaWrite(object_id=a.id, scope="persisted"),
            context(self.engine, "op:persist-meta", self.actor),
        )
        self.engine.close()
        reopened = make_engine(self.root, clock=self.clock)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.nodes.get(a.id).title, "持久甲")
        self.assertEqual(reopened.nodes.get(b.id).title, "持久乙")
        self.assertEqual(reopened.edges.get(edge.id).type, "related")
        snapshot = reopened.edges.get_snapshot(edge.id)
        self.assertAlmostEqual(snapshot.a, 0.2, places=9)
        self.assertAlmostEqual(snapshot.weight, 0.8 * 0.9 * 0.2, places=9)
        self.assertEqual(reopened.sidecar.read_node_meta(a.id).scope, "persisted")
        self.assertEqual(reopened.ledger.verify_snapshots(reopened.edge_params, 1e-9).verdict, "pass")
        self.assertTrue(reopened.store_log.verify_chain().ok)

    def test_whole_bank_backup_captures_wal_database_sidecar_logs_and_reports(self):
        a = make_node(self.engine, title="备份甲", body="正文甲")
        b = make_node(self.engine, title="备份乙", body="正文乙")
        edge = self.engine.edges.get_or_create_related(
            a.id, b.id, self.actor, context(self.engine, "op:backup-edge", self.actor)
        )
        self.engine.edges.append_related_delta(
            edge.id, "U", "+", 0.25, [], self.actor, self.engine.edge_params,
            context(self.engine, "op:backup-delta", self.actor),
        )
        self.engine.sidecar.append_node_meta(
            NodeMetaWrite(object_id=a.id, scope="backup-scope"),
            context(self.engine, "op:backup-meta", self.actor),
        )
        self.engine.ledger.verify_snapshots(self.engine.edge_params, 1e-9)
        backup = self.engine.backup_bank()
        destination = Path(backup["directory"])
        self.assertTrue(destination.is_dir())
        self.assertTrue((destination / "main.knowu.db").is_file())
        self.assertTrue((destination / "backup_manifest.json").is_file())
        manifest = json.loads((destination / "backup_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["backup_id"], backup["backup_id"])
        self.assertEqual(manifest["source_schema_version"], 2)
        self.assertEqual(manifest["database"]["integrity_check"], "ok")
        import hashlib

        self.assertEqual(
            manifest["database"]["sha256"],
            hashlib.sha256((destination / "main.knowu.db").read_bytes()).hexdigest(),
        )
        self.assertEqual(set(manifest["included_directories"]), {"sidecar", "logs", "reports"})
        paths = {item["path"] for item in manifest["files"]}
        self.assertIn("sidecar/node_meta.jsonl", paths)
        self.assertTrue(any(path.startswith("logs/store-") for path in paths))
        self.assertTrue(any(path.startswith("reports/replay-") for path in paths))
        self.assertEqual(
            (destination / "sidecar" / "node_meta.jsonl").read_bytes(),
            (self.engine.bank_dir / "sidecar" / "node_meta.jsonl").read_bytes(),
        )
        backup_conn = sqlite3.connect(str(destination / "main.knowu.db"))
        try:
            self.assertEqual(backup_conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(backup_conn.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(backup_conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0], 2)
            self.assertEqual(backup_conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0], 1)
            self.assertEqual(backup_conn.execute("SELECT COUNT(*) FROM edge_snapshot").fetchone()[0], 1)
        finally:
            backup_conn.close()
        external_dest = self.root / "external-backup"
        second = self.engine.backup_bank(str(external_dest))
        self.assertEqual(Path(second["directory"]), external_dest)
        self.assertTrue((external_dest / "main.knowu.db").is_file())
        self.assertTrue(self.engine.store_log.verify_chain().ok)


if __name__ == "__main__":
    unittest.main()
