"""v5.1.2 A2: trusted host identity through caller context, query prepared fields and proxy env.

Covers the Python side of the plugin -> MCP caller/proxy/tools contract:
- CallerContext optional additive host_kind/host_instance (still v=1; missing/half/
  invalid -> no host identity; old payloads without host decode unchanged)
- query_memory prepared copies host fields ONLY from the trusted caller and strips
  model-controlled caller/host arguments; other tools never receive host fields
- proxy.py reads optional KNOWU_CALLER_HOST_KIND / KNOWU_CALLER_HOST_INSTANCE env
  (both valid only; otherwise no host identity)

Real DSH execution (V-ANCHOR D1/D2/D8) is verified separately.
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
import types
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.mcp.caller import CallerContext, CallerContextError, normalize_host_identity
from m4_channels_hosts.mcp.proxy import _env_adapter_headers
from m4_channels_hosts.runtime import LoopbackHttpClient
from tests.m4_channels_hosts.support import build_dispatcher, test_caller, write_parameters

HOST_KIND = "dsh"
HOST_INSTANCE = "00a37488931e1c48"
FORGED_INSTANCE = "f" * 16


def _encode_payload(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _base_payload() -> dict:
    return {
        "v": 1,
        "agent_id": "agent-1",
        "session_id": "session-1",
        "workspace_roots": ["D:/Work/Demo"],
        "current_workspace": "D:/Work/Demo",
    }


class CallerHostIdentityTests(unittest.TestCase):
    def test_normalize_host_identity_trims_casefolds_and_requires_both_valid(self):
        self.assertEqual(normalize_host_identity(" DSH ", " 00A37488931E1C48 "), ("dsh", HOST_INSTANCE))
        self.assertEqual(normalize_host_identity("dsh", None), (None, None))
        self.assertEqual(normalize_host_identity(None, HOST_INSTANCE), (None, None))
        self.assertEqual(normalize_host_identity("dsh", "abc"), (None, None))
        self.assertEqual(normalize_host_identity("dsh", "f" * 65), (None, None))
        self.assertEqual(normalize_host_identity("dsh!", HOST_INSTANCE), (None, None))
        self.assertEqual(normalize_host_identity("D" * 33, HOST_INSTANCE), (None, None))
        self.assertEqual(normalize_host_identity(123, HOST_INSTANCE), (None, None))
        self.assertEqual(normalize_host_identity("dsh", 123), (None, None))

    def test_caller_context_host_fields_are_additive_roundtrip_keeping_v1(self):
        caller = CallerContext(
            agent_id="agent-1",
            session_id="session-1",
            workspace_roots=("D:/Work/Demo",),
            current_workspace="D:/Work/Demo",
            host_kind=" DSH ",
            host_instance=" 00A37488931E1C48 ",
        )
        payload = caller.to_payload()
        self.assertEqual(payload["v"], 1)
        self.assertEqual(payload["host_kind"], "dsh")
        self.assertEqual(payload["host_instance"], HOST_INSTANCE)
        decoded = CallerContext.decode(caller.encode())
        self.assertEqual(decoded.host_kind, "dsh")
        self.assertEqual(decoded.host_instance, HOST_INSTANCE)
        self.assertEqual(decoded.session_id, "session-1")
        self.assertEqual(decoded.workspace_roots, ("D:/Work/Demo",))

    def test_old_caller_without_host_fields_decodes_with_no_host(self):
        plain = _encode_payload(_base_payload())
        decoded = CallerContext.decode(plain)
        self.assertEqual(decoded.agent_id, "agent-1")
        self.assertIsNone(decoded.host_kind)
        self.assertIsNone(decoded.host_instance)
        payload = decoded.to_payload()
        self.assertEqual(payload["v"], 1)
        self.assertNotIn("host_kind", payload)
        self.assertNotIn("host_instance", payload)

        # Unknown additive fields (forward compatibility) never break decoding.
        future = _encode_payload({**_base_payload(), "future_field": {"x": 1}})
        self.assertEqual(CallerContext.decode(future).host_kind, None)

    def test_decode_treats_missing_half_or_invalid_host_as_no_host(self):
        variants = (
            {"host_kind": "dsh"},
            {"host_instance": HOST_INSTANCE},
            {"host_kind": "D!", "host_instance": HOST_INSTANCE},
            {"host_kind": "dsh", "host_instance": "not-hex"},
            {"host_kind": "dsh", "host_instance": "a" * 15},
            {"host_kind": "dsh", "host_instance": "a" * 65},
            {"host_kind": "dsh", "host_instance": 12345},
            {"host_kind": 1, "host_instance": HOST_INSTANCE},
            {"host_kind": "d" * 33, "host_instance": HOST_INSTANCE},
            {"host_kind": "", "host_instance": HOST_INSTANCE},
        )
        for extra in variants:
            with self.subTest(extra=extra):
                decoded = CallerContext.decode(_encode_payload({**_base_payload(), **extra}))
                self.assertEqual(decoded.session_id, "session-1")
                self.assertIsNone(decoded.host_kind)
                self.assertIsNone(decoded.host_instance)
        with self.assertRaises(CallerContextError):
            CallerContext.decode("!!!not-base64!!!")

    def test_direct_constructor_normalizes_and_drops_half_host_identity(self):
        half = CallerContext(
            agent_id="agent-1",
            session_id="session-1",
            workspace_roots=("D:/Work/Demo",),
            host_kind="dsh",
        )
        self.assertIsNone(half.host_kind)
        self.assertIsNone(half.host_instance)
        valid = CallerContext(
            agent_id="agent-1",
            session_id="session-1",
            workspace_roots=("D:/Work/Demo",),
            host_kind="DSH",
            host_instance="00A37488931E1C48",
        )
        self.assertEqual((valid.host_kind, valid.host_instance), ("dsh", HOST_INSTANCE))


class QueryPreparedHostTrustTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-a2-host-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.dispatcher, self.fake, _params, _ledger = build_dispatcher(self.root / "stack")

    @staticmethod
    def _caller(*, host_kind: str | None = HOST_KIND, host_instance: str | None = HOST_INSTANCE):
        return replace(
            test_caller(session="trusted-session", agent="trusted-agent"),
            host_kind=host_kind,
            host_instance=host_instance,
        )

    def _query_args(self) -> dict:
        calls = [call[1] for call in self.fake.calls if call[0] == "query"]
        self.assertEqual(len(calls), 1)
        return calls[0]

    def test_query_memory_schema_exposes_no_host_or_caller_fields(self):
        meta = self.dispatcher.catalog.get("query_memory")
        props = meta.input.get("properties", {})
        for key in (
            "host_kind", "host_instance", "caller", "caller_context",
            "__anchor_host_kind", "__anchor_host_instance",
        ):
            self.assertNotIn(key, props, "host identity must never be a model tool parameter")

    def test_query_prepared_copies_host_only_from_trusted_caller(self):
        caller = self._caller(host_kind=" DSH ", host_instance=" 00A37488931E1C48 ")
        result = self.dispatcher.dispatch(
            "query_memory",
            {"query": "标题"},
            session_id="ignored-session-header",
            caller=caller,
        )
        self.assertIn("query_id", result)
        args = self._query_args()
        self.assertEqual(args["__anchor_host_kind"], "dsh")
        self.assertEqual(args["__anchor_host_instance"], HOST_INSTANCE)
        self.assertEqual(args["__session_id"], "trusted-session")
        self.assertTrue(args.get("scene_id"))

    def test_query_without_trusted_host_has_no_anchor_host_keys(self):
        caller = self._caller(host_kind=None, host_instance=None)
        self.dispatcher.dispatch("query_memory", {"query": "标题"}, session_id="s", caller=caller)
        args = self._query_args()
        self.assertNotIn("__anchor_host_kind", args)
        self.assertNotIn("__anchor_host_instance", args)

    def test_model_supplied_caller_host_arguments_cannot_override_trusted_host(self):
        caller = self._caller()
        forged = {
            "query": "标题",
            "caller": {"host_kind": "evil", "host_instance": FORGED_INSTANCE},
            "caller_context": {"host_kind": "evil", "host_instance": FORGED_INSTANCE},
            "host_kind": "evil",
            "host_instance": FORGED_INSTANCE,
            "host": FORGED_INSTANCE,
            "__anchor_host_kind": "evil",
            "__anchor_host_instance": FORGED_INSTANCE,
        }
        self.dispatcher.dispatch("query_memory", forged, session_id="s", caller=caller)
        args = self._query_args()
        self.assertEqual(args["__anchor_host_kind"], HOST_KIND)
        self.assertEqual(args["__anchor_host_instance"], HOST_INSTANCE)
        # The forged plain keys are stripped; only the trusted dunder keys remain.
        for key in ("caller", "caller_context", "host", "host_kind", "host_instance"):
            self.assertNotIn(key, args)

    def test_model_supplied_host_cannot_create_host_identity_without_trusted_host(self):
        caller = self._caller(host_kind=None, host_instance=None)
        forged = {
            "query": "标题",
            "caller": {"host_kind": "evil", "host_instance": FORGED_INSTANCE},
            "host_kind": "evil",
            "host_instance": FORGED_INSTANCE,
            "__anchor_host_kind": "evil",
            "__anchor_host_instance": FORGED_INSTANCE,
        }
        self.dispatcher.dispatch("query_memory", forged, session_id="s", caller=caller)
        args = self._query_args()
        self.assertNotIn("__anchor_host_kind", args)
        self.assertNotIn("__anchor_host_instance", args)
        self.assertNotIn("caller", args)
        self.assertNotIn("host_kind", args)
        self.assertNotIn("host_instance", args)

    def test_half_or_invalid_host_on_caller_object_is_not_forwarded(self):
        base = test_caller(session="trusted-session", agent="trusted-agent")
        raw_caller = types.SimpleNamespace(**vars(base))
        raw_caller.host_kind = "D!"
        raw_caller.host_instance = HOST_INSTANCE
        self.dispatcher.dispatch("query_memory", {"query": "标题"}, session_id="s", caller=raw_caller)
        args = self._query_args()
        self.assertNotIn("__anchor_host_kind", args)
        self.assertNotIn("__anchor_host_instance", args)

    def test_non_query_tools_never_receive_trusted_host_fields(self):
        caller = self._caller()
        self.dispatcher.dispatch(
            "save_memory",
            {"title": "标题", "content": "正文", "source_ref": "test:a2:1"},
            session_id="s",
            caller=caller,
        )
        calls = [call[2] for call in self.fake.calls if call[0] == "invoke" and call[1] == "save_memory"]
        self.assertEqual(len(calls), 1)
        self.assertNotIn("__anchor_host_kind", calls[0])
        self.assertNotIn("__anchor_host_instance", calls[0])


class ProxyEnvHostTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="knowu-a2-proxy-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.params_path = write_parameters(self.root, {"engine.cache_ttl_ms": 60000})
        self.client = LoopbackHttpClient(self.root / "engine_port", ParameterStore(self.params_path))
        self.base_env = {
            "KNOWU_CALLER_WORKSPACES": json.dumps(["D:/Work/Demo"]),
            "KNOWU_CALLER_SESSION": "proxy-session",
            "KNOWU_CALLER_AGENT": "proxy-agent",
            "KNOWU_CALLER_HOST_KIND": "DSH",
            "KNOWU_CALLER_HOST_INSTANCE": " 00A37488931E1C48 ",
        }

    def _headers_with_env(self, env: dict) -> dict:
        with mock.patch.dict(os.environ, env, clear=True):
            return _env_adapter_headers(self.client)

    def test_proxy_env_host_identity_when_both_variables_valid(self):
        headers = self._headers_with_env(self.base_env)
        self.assertIn("x-knowu-caller-context", headers)
        caller = CallerContext.decode(headers["x-knowu-caller-context"])
        self.assertEqual(caller.agent_id, "proxy-agent")
        self.assertEqual(caller.session_id, "proxy-session")
        self.assertEqual(caller.host_kind, "dsh")
        self.assertEqual(caller.host_instance, HOST_INSTANCE)
        payload = caller.to_payload()
        self.assertEqual(payload["v"], 1)
        self.assertEqual(payload["host_kind"], "dsh")
        self.assertEqual(payload["host_instance"], HOST_INSTANCE)

    def test_proxy_env_missing_half_or_invalid_host_is_no_host(self):
        variants = (
            {"KNOWU_CALLER_HOST_KIND": "", "KNOWU_CALLER_HOST_INSTANCE": ""},
            {"KNOWU_CALLER_HOST_KIND": "dsh", "KNOWU_CALLER_HOST_INSTANCE": ""},
            {"KNOWU_CALLER_HOST_KIND": "", "KNOWU_CALLER_HOST_INSTANCE": HOST_INSTANCE},
            {"KNOWU_CALLER_HOST_KIND": "D!", "KNOWU_CALLER_HOST_INSTANCE": HOST_INSTANCE},
            {"KNOWU_CALLER_HOST_KIND": "dsh", "KNOWU_CALLER_HOST_INSTANCE": "not-hex"},
            {"KNOWU_CALLER_HOST_KIND": "dsh", "KNOWU_CALLER_HOST_INSTANCE": "a" * 15},
        )
        for override in variants:
            with self.subTest(override=override):
                headers = self._headers_with_env({**self.base_env, **override})
                self.assertIn("x-knowu-caller-context", headers)
                caller = CallerContext.decode(headers["x-knowu-caller-context"])
                self.assertEqual(caller.session_id, "proxy-session")
                self.assertIsNone(caller.host_kind)
                self.assertIsNone(caller.host_instance)
                payload = caller.to_payload()
                self.assertNotIn("host_kind", payload)
                self.assertNotIn("host_instance", payload)


if __name__ == "__main__":
    unittest.main()
