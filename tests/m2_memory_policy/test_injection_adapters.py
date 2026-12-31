"""Unit tests for the M2 injection port adapters over retrieval/storage ports."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from m2_memory_policy.injection import EngineInjectionStorageAdapter, RetrievalInjectionAdapter


class _StubNodes:
    def __init__(self, nodes, active):
        self._nodes = nodes
        self._active = active

    def get(self, node_id):
        return self._nodes.get(node_id)

    def list(self, *, status=None, effective_status=None, **kwargs):
        if effective_status is not None:
            assert effective_status == "active"
        else:
            assert status == "active"
        return self._active


class _StubEngine:
    def __init__(self, nodes, scenes):
        self.nodes = _StubNodes(nodes, list(nodes.values()))
        self.scenes = scenes


class _StubScenes:
    def __init__(self, scenes):
        self._scenes = scenes

    def get(self, scene_id):
        return self._scenes.get(scene_id)


class _StubRetrieval:
    def __init__(self, envelope=None, error=None):
        self._envelope = envelope or {"matches": []}
        self._error = error
        self.calls = []

    def query(self, scene_id, query):
        self.calls.append((scene_id, query))
        if self._error is not None:
            raise self._error
        return self._envelope


class InjectionAdapterTests(unittest.TestCase):
    def test_retrieval_adapter_maps_matches_and_skips_missing_nodes(self):
        node = SimpleNamespace(id="n1", title="标题甲", source_kind="user", evidence=[])
        engine = _StubEngine({"n1": node}, {})
        retrieval = _StubRetrieval(
            {"matches": [{"node_id": "n1", "score": 0.5}, {"node_id": "missing"}, "bad"]}
        )
        adapter = RetrievalInjectionAdapter(retrieval, engine)
        candidates = list(adapter.retrieve_candidates(scene_id="s1", query="seed"))
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].node_id, "n1")
        self.assertEqual(candidates[0].title, "标题甲")
        self.assertEqual(retrieval.calls, [("s1", "seed")])
        self.assertEqual(list(adapter.retrieve_candidates(scene_id="s1", query="   ")), [])
        self.assertEqual(len(retrieval.calls), 1)

    def test_retrieval_adapter_quietly_handles_unknown_scene(self):
        class _SceneMissing(Exception):
            code = "scene_not_found"

        adapter = RetrievalInjectionAdapter(_StubRetrieval(error=_SceneMissing()), _StubEngine({}, {}))
        self.assertEqual(list(adapter.retrieve_candidates(scene_id="missing", query="seed")), [])

        class _OtherError(Exception):
            code = "boom"

        adapter = RetrievalInjectionAdapter(_StubRetrieval(error=_OtherError()), _StubEngine({}, {}))
        with self.assertRaises(_OtherError):
            list(adapter.retrieve_candidates(scene_id="s1", query="seed"))

    def test_storage_adapter_uses_workspace_path_and_all_active_nodes(self):
        anchor = SimpleNamespace(id="anchor:v1:scene:1", title="锚点")
        node = SimpleNamespace(id="n1", title="标题甲")
        engine = _StubEngine(
            {"n1": node, "anchor:v1:scene:1": anchor},
            {"scene": SimpleNamespace(workspace_path="/ws"), "anchor:v1:scene:1": anchor},
        )
        adapter = EngineInjectionStorageAdapter(engine)
        self.assertEqual(adapter.scene_bind_key("scene"), "/ws")
        self.assertIsNone(adapter.scene_bind_key("missing"))
        self.assertEqual(list(adapter.active_node_ids()), ["n1", "anchor:v1:scene:1"])


if __name__ == "__main__":
    unittest.main()
