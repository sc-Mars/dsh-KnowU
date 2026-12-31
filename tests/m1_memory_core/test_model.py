import unittest

from m1_memory_core.model import (
    ANCHOR_ID_PREFIX,
    EDGE_CHANNELS,
    EDGE_KINDS,
    NODE_STATUS_DERIVED,
    NODE_STATUS_STORED,
    SCENE_ANCHOR_ID_PREFIX,
    AnchorKind,
    EdgeChannel,
    EdgeKind,
)


class VocabularyTests(unittest.TestCase):
    def test_exactly_three_edge_kinds(self):
        self.assertEqual(EDGE_KINDS, ("related", "structural", "supersede"))
        self.assertEqual({item.value for item in EdgeKind}, set(EDGE_KINDS))
        self.assertEqual(EdgeKind("related"), EdgeKind.RELATED)

    def test_unknown_edge_kind_is_rejected(self):
        with self.assertRaises(ValueError):
            EdgeKind("term")

    def test_channels_and_status_sets_match_contract(self):
        self.assertEqual(EDGE_CHANNELS, ("U", "A", "P"))
        self.assertEqual(NODE_STATUS_STORED, ("active", "archived", "rejected"))
        self.assertEqual(NODE_STATUS_DERIVED, ("superseded",))
        self.assertEqual({item.value for item in EdgeChannel}, {"U", "A", "P"})
        self.assertEqual({item.value for item in AnchorKind}, {"scene", "session", "ide", "global"})

    def test_anchor_prefixes(self):
        self.assertEqual(ANCHOR_ID_PREFIX, "anchor:v1:")
        self.assertEqual(SCENE_ANCHOR_ID_PREFIX, "anchor:v1:scene:")
        self.assertTrue(SCENE_ANCHOR_ID_PREFIX.startswith(ANCHOR_ID_PREFIX))

    def test_no_node_type_enum_is_exported(self):
        import m1_memory_core.model as model

        self.assertFalse(any("NodeType" in name for name in model.__all__))
