import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from m1_memory_core.storage import (
    GENESIS_PREV_HASH,
    EdgeComposeParams,
    StoreLog,
    StoreLogDraft,
    anchor_id,
    canonical_json,
    compose_related_weight,
    params_hash,
    normalize_workspace_path,
    sha256_hex,
)
from tests.m1_memory_core.storage_test_support import MutableClock, default_params


class PureFunctionTests(unittest.TestCase):
    def test_related_weight_samples_and_parameter_override(self):
        params = default_params()
        self.assertAlmostEqual(compose_related_weight(0.5, 0.2, 0.1, params), 0.576, places=12)
        self.assertAlmostEqual(compose_related_weight(0.0, 0.0, 0.3, params), 0.216, places=12)
        self.assertAlmostEqual(compose_related_weight(0.0, 0.7, 0.0, params), 0.504, places=12)
        self.assertAlmostEqual(compose_related_weight(1.0, 0.0, 0.0, params), 0.72, places=12)
        override = EdgeComposeParams(w_cap=0.7, w_cap_ratio=0.9, cap_u=1.0, cap_a=0.7, cap_p=0.3)
        self.assertAlmostEqual(compose_related_weight(0.5, 0.2, 0.1, override), 0.504, places=12)
        for args in ((-0.1, 0.0, 0.0), (0.0, float("nan"), 0.0), (0.0, 0.0, float("inf"))):
            with self.assertRaises(ValueError):
                compose_related_weight(args[0], args[1], args[2], params)

    def test_params_hash_is_canonical_sha256(self):
        expected = hashlib.sha256(
            canonical_json({"w_cap": 0.8, "w_cap_ratio": 0.9}).encode("utf-8")
        ).hexdigest()
        self.assertEqual(params_hash(0.8, 0.9), expected)
        self.assertEqual(len(params_hash(0.8, 0.9)), 64)
        self.assertNotEqual(params_hash(0.8, 0.9), params_hash(0.7, 0.9))
        self.assertEqual(canonical_json({"b": 1, "a": [True, None]}), '{"a":[true,null],"b":1}')

    def test_workspace_path_normalization_contract(self):
        self.assertEqual(normalize_workspace_path("/Work/./ProjectA/"), "/work/projecta")
        self.assertEqual(normalize_workspace_path("/work/projecta//"), "/work/projecta")
        self.assertEqual(normalize_workspace_path("C:\\Work\\Proj\\"), "C:/work/proj")
        self.assertEqual(normalize_workspace_path("c:/Work//Proj/../X"), "C:/work/x")
        self.assertEqual(normalize_workspace_path("/"), "/")
        self.assertEqual(normalize_workspace_path("C:\\"), "C:/")
        self.assertEqual(normalize_workspace_path("/a/../../b"), "/b")
        composed = "/Cafe\u0301/Proj"
        decomposed = "/Caf\u00e9/Proj"
        self.assertEqual(normalize_workspace_path(composed), normalize_workspace_path(decomposed))
        for bad in ("", "   ", "relative/path", "./x", "C:relative", "C:"):
            with self.assertRaises(ValueError):
                normalize_workspace_path(bad)

    def test_anchor_id_is_deterministic_and_kind_scoped(self):
        first = anchor_id("scene", "/work/projecta")
        second = anchor_id("scene", "/work/projecta")
        self.assertEqual(first, second)
        self.assertRegex(first, r"^anchor:v1:scene:[0-9a-f]{32}$")
        self.assertNotEqual(first, anchor_id("scene", "/work/projectb"))
        self.assertNotEqual(first, anchor_id("session", "/work/projecta"))
        self.assertEqual(anchor_id("scene", "/work/\u00e9"), anchor_id("scene", "/work/e\u0301"))
        with self.assertRaises(ValueError):
            anchor_id("bogus", "x")


class StoreLogTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-log-")
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.clock = MutableClock()

    def _append(self, log, index, *, extra=None):
        return log.append_draft(
            StoreLogDraft(
                event_type="node_create",
                object_kind="node",
                object_id=f"node:{index}",
                before=None,
                after={"version": 1, "hash": sha256_hex(f"state-{index}")},
                extra=extra or {"index": index},
            ),
            op_id=f"op:{index}",
            tx_id=f"tx:{index}",
            at="2026-12-30T00:00:00.000Z",
            actor_kind="user",
            actor_id="user:alice",
        )

    def test_hash_chain_append_only_and_old_bytes_unchanged(self):
        log = StoreLog(self.dir / "logs", segment_max_bytes=1024 * 1024, clock=self.clock)
        first = self._append(log, 1)
        self.assertEqual(first.prev_hash, GENESIS_PREV_HASH)
        segment = log.segment_paths()[0]
        before = segment.read_bytes()
        second = self._append(log, 2)
        self.assertEqual(second.seq, 2)
        self.assertEqual(second.prev_hash, first.entry_hash)
        after = segment.read_bytes()
        self.assertTrue(after.startswith(before))
        self.assertGreater(len(after), len(before))
        report = log.verify_chain()
        self.assertTrue(report.ok, report.issues)
        self.assertEqual(report.entries, 2)
        self.assertEqual(report.last_seq, 2)
        self.assertEqual([entry.seq for entry in log.read_all()], [1, 2])
        payload = json.loads(segment.read_text(encoding="utf-8").splitlines()[0])
        recorded = payload.pop("entry_hash")
        self.assertEqual(sha256_hex(canonical_json(payload)), recorded)

    def test_tampered_log_fails_chain_verification(self):
        log = StoreLog(self.dir / "logs", segment_max_bytes=1024 * 1024, clock=self.clock)
        self._append(log, 1)
        self._append(log, 2)
        segment = log.segment_paths()[0]
        text = segment.read_text(encoding="utf-8")
        lines = text.splitlines()
        tampered = lines[1].replace('"index":2', '"index":9')
        segment.write_text("\n".join([lines[0], tampered]) + "\n", encoding="utf-8")
        report = log.verify_chain()
        self.assertFalse(report.ok)
        self.assertTrue(any(issue["code"] == "store_log_entry_hash_mismatch" for issue in report.issues))

    def test_segment_rollover_keeps_seq_continuous(self):
        log = StoreLog(self.dir / "logs", segment_max_bytes=1024, clock=self.clock)
        for index in range(1, 8):
            self._append(log, index, extra={"padding": "x" * 300, "index": index})
        segments = log.segment_paths()
        self.assertGreaterEqual(len(segments), 2)
        self.assertEqual(segments[0].name, "store-000001.jsonl")
        self.assertEqual([entry.seq for entry in log.read_all()], list(range(1, 8)))
        report = log.verify_chain()
        self.assertTrue(report.ok, report.issues)
        self.assertTrue(all(segment.stat().st_size <= 1300 for segment in segments))

    def test_partial_tail_is_preserved_and_writes_continue_in_new_segment(self):
        logs = self.dir / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        first_path = logs / "store-000001.jsonl"
        log = StoreLog(logs, segment_max_bytes=1024 * 1024, clock=self.clock)
        self._append(log, 1)
        raw = first_path.read_bytes()
        partial = b'{"seq":2,"broken":'
        first_path.write_bytes(raw + partial)
        reopened = StoreLog(logs, segment_max_bytes=1024 * 1024, clock=self.clock)
        self._append(reopened, 2)
        self.assertEqual(first_path.read_bytes(), raw + partial)
        segments = reopened.segment_paths()
        self.assertEqual([path.name for path in segments], ["store-000001.jsonl", "store-000002.jsonl"])
        entries, issues = reopened.scan()
        self.assertEqual([entry.seq for entry in entries], [1, 2])
        self.assertTrue(any(issue["code"] == "store_log_partial_tail" for issue in issues))
        self.assertEqual(entries[1].prev_hash, entries[0].entry_hash)


if __name__ == "__main__":
    unittest.main()
