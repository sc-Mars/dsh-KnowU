"""T-1858 (v5.1.2 L-B): reader.capture_state + internal log-layer HTTP routes.

Synthetic data only: a temporary engine bank, a temporary workspace and an
in-memory fake host bridge that serves synthetic user text.  No real DSH
profile, no ``~/.dsh``, no production data root and no MCP registry changes are
touched.  The routes are exercised through the real ``HttpApplication`` route
table and the real ``LogSearchService`` (SQLite derived index included); only
the W1 facade wiring is represented by a thin test adapter with the agreed
keyword signatures.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from common.diagnostics import KnowUError
from m1_memory_core.retrieval import (
    LogSearchService,
    RetrievalService,
    build_original_index_ref,
)
from m1_memory_core.retrieval.log_search import fingerprint_parameters_path
from m2_memory_policy.parameters import ParameterStore
from m2_memory_policy.retrieval import load_retrieval_settings
from m4_channels_hosts.bridge.reader import DshHostReaderClient
from m4_channels_hosts.http import (
    InternalTokenStore,
    build_http_application,
)
from m4_channels_hosts.runtime import HttpRequest, RuntimeStatus
from tests.m1_memory_core.retrieval_test_support import FakeHostReader
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    context,
    make_engine,
)

_UNSET = object()

STATUS_PATH = "/internal/log-layer/status"
SYNC_PATH = "/internal/log-layer/sync"
PURGE_PATH = "/internal/log-layer/purge-session"


def _temp_root(testcase: Any, prefix: str = "knowu-lb-") -> Path:
    root = Path(tempfile.mkdtemp(prefix=prefix))
    testcase.addCleanup(shutil.rmtree, root, True)
    return root


def _write_descriptor(data_root: Path, document: Any) -> Path:
    path = data_root / "connect" / "host-reader.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _descriptor_document(*, originals: Any = _UNSET, url: str | None = None) -> dict[str, Any]:
    document: dict[str, Any] = {
        "version": 2,
        "url": url or "http://127.0.0.1:45678",
        "token": "bridge-token-" + "t" * 24,
        "pid": 12345,
        "host_instance_id": "dsh-12345",
        "started_at": "2027-01-01T00:00:00.000Z",
    }
    if originals is not _UNSET:
        document["originals"] = originals
    return document


class _GatedBridge(FakeHostReader):
    """Synthetic host bridge publishing the plugin's double-ended capture gate."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        generation: int = 7,
        cause: str | None = None,
        hosts: dict | None = None,
    ) -> None:
        super().__init__(hosts)
        self.enabled = bool(enabled)
        self.generation = int(generation)
        self.cause = "user" if cause is None else cause
        self.capture_calls = 0
        self.read_calls = 0
        self.on_read = None

    def capture_state(self) -> dict[str, Any]:
        self.capture_calls += 1
        return {
            "enabled": self.enabled,
            "generation": self.generation,
            "cause": self.cause,
        }

    def read_slice(self, pointer: dict[str, Any]):
        self.read_calls += 1
        text = super().read_slice(pointer)
        if self.on_read is not None:
            self.on_read(pointer, text)
        return text


class _W1FacadeAdapter:
    """The W1 facade methods (T-1869) as routes call them, delegating to L-A."""

    def __init__(self, service: LogSearchService) -> None:
        self._service = service

    def log_layer_status_view(self, *, candidate_parameters_fingerprint=None):
        return self._service.status(
            candidate_parameters_fingerprint=candidate_parameters_fingerprint
        )

    def sync_log_turns(self, *, host, generation, session, cwd, turns):
        return self._service.sync_turns(
            session=session,
            cwd=cwd,
            turns=turns,
            generation=generation,
            host=host,
        )

    def purge_log_session(self, *, host, session):
        return self._service.purge_session(session=session, host=host)


class _DispatcherStub:
    def __init__(self, facade: Any) -> None:
        self._facade = facade

    def dispatch(self, *args, **kwargs):
        raise AssertionError("internal log-layer routes must not go through MCP dispatch")


def _make_stack(
    testcase: Any,
    *,
    gate: bool = True,
    generation: int = 7,
    cause: str | None = None,
    reader: Any = _UNSET,
):
    root = _temp_root(testcase, prefix="knowu-lb-routes-")
    clock = MutableClock()
    engine = make_engine(root, clock=clock)
    testcase.addCleanup(engine.close)
    params_dir = root / "config"
    params_dir.mkdir(parents=True, exist_ok=True)
    params_path = params_dir / "parameters.json"
    params_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "overrides": {
                    "model.embedding.dim": 2,
                    # Legacy key stays false: it is no longer the runtime gate.
                    "capture.log_layer": False,
                },
            }
        ),
        encoding="utf-8",
    )
    store = ParameterStore(params_path)
    testcase.addCleanup(store.close)
    settings = load_retrieval_settings(store)
    bridge = (
        reader
        if reader is not _UNSET
        else _GatedBridge(enabled=gate, generation=generation, cause=cause)
    )
    retrieval = RetrievalService(
        engine, settings, embedder=None, host_reader=bridge, clock=clock
    )
    log_service = LogSearchService(
        engine,
        settings,
        retrieval,
        host_reader=bridge,
        parameter_source=store,
        embedder=None,
        clock=clock,
        host="dsh",
    )
    workspace = root / "ws"
    workspace.mkdir()
    scene = engine.scenes.bind_workspace(str(workspace), context(engine, "op:scene:lb"))
    token_store = InternalTokenStore(root / "internal_token")
    token = token_store.ensure_token()
    app = build_http_application(
        dispatcher=_DispatcherStub(_W1FacadeAdapter(log_service)),
        status=RuntimeStatus(),
        token_store=token_store,
    )
    return SimpleNamespace(
        root=root,
        engine=engine,
        store=store,
        settings=settings,
        log=log_service,
        reader=bridge,
        workspace=workspace,
        scene_id=scene.scene_id,
        token_store=token_store,
        token=token,
        app=app,
    )


def _pointer(
    session: str,
    turn: str,
    text: str,
    *,
    start: int = 0,
    end: int | None = None,
    host: str = "dsh",
    sha_override: str | None = None,
) -> dict[str, Any]:
    if end is None:
        end = len(text)
    fragment = text[start:end]
    return {
        "host": host,
        "session": session,
        "turn": turn,
        "offset": {"start": start, "end": end},
        "sha256": (
            sha_override
            if sha_override is not None
            else hashlib.sha256(fragment.encode("utf-8")).hexdigest()
        ),
    }


def _sync_payload(
    stack: Any,
    *,
    session: str = "sess-1",
    generation: int = 7,
    turns: list[dict[str, Any]] | None = None,
    cwd: str | None = None,
    host: str = "dsh",
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "host": host,
        "generation": generation,
        "session": session,
        "cwd": cwd if cwd is not None else str(stack.workspace),
        "turns": turns if turns is not None else [],
    }


def _post(
    app: Any,
    path: str,
    payload: Any = None,
    *,
    token: str | None,
    raw: bytes | None = None,
    client_host: str = "127.0.0.1",
):
    if raw is not None:
        body = raw
    else:
        body = json.dumps(
            {} if payload is None else payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    headers: dict[str, str] = {}
    if token is not None:
        headers["x-knowu-internal"] = token
    response = app.handle(
        HttpRequest(
            method="POST",
            path=path,
            headers=headers,
            body=body,
            client_host=client_host,
        )
    )
    decoded = response.json_body() if response.body else None
    return response, decoded


def _assert_clean_error(
    testcase: Any, response: Any, payload: Any, *, stack: Any, status: int, code: str
) -> None:
    testcase.assertEqual(response.status, status)
    testcase.assertFalse(payload["ok"])
    error = payload["error"]
    testcase.assertEqual(error["code"], code)
    testcase.assertTrue(isinstance(error.get("message"), str) and error["message"])
    if "details" in error:
        testcase.assertIsInstance(error["details"], dict)
    text = response.body.decode("utf-8")
    testcase.assertNotIn("Traceback", text)
    testcase.assertNotIn(stack.token, text)
    testcase.assertNotIn(str(stack.root), text)


class CaptureStateReaderTests(unittest.TestCase):
    def _reader(self, data_root: Path) -> DshHostReaderClient:
        return DshHostReaderClient(data_root, timeout_ms=1000)

    def test_missing_descriptor_maps_to_reference_host_unavailable(self) -> None:
        root = _temp_root(self)
        with self.assertRaises(KnowUError) as ctx:
            self._reader(root).capture_state()
        self.assertEqual(ctx.exception.code, "reference_host_unavailable")
        self.assertEqual(ctx.exception.details.get("reason"), "descriptor_missing")

    def test_missing_originals_stays_fail_closed(self) -> None:
        cases = {
            "v2_without_originals": _descriptor_document(),
            "v1_without_originals": {
                "version": 1,
                "url": "http://127.0.0.1:45678",
                "token": "bridge-token-" + "t" * 24,
            },
            "originals_not_object": _descriptor_document(originals=["enabled"]),
            "enabled_not_bool": _descriptor_document(
                originals={"enabled": "true", "generation": 1, "cause": "user"}
            ),
            "missing_enabled": _descriptor_document(
                originals={"generation": 1, "cause": "user"}
            ),
            "enabled_without_generation": _descriptor_document(
                originals={"enabled": True, "cause": "user"}
            ),
            "enabled_with_bad_generation": _descriptor_document(
                originals={"enabled": True, "generation": "7", "cause": "user"}
            ),
            "enabled_with_negative_generation": _descriptor_document(
                originals={"enabled": True, "generation": -1, "cause": "user"}
            ),
        }
        for name, document in cases.items():
            with self.subTest(case=name):
                root = _temp_root(self)
                _write_descriptor(root, document)
                with self.assertRaises(KnowUError) as ctx:
                    self._reader(root).capture_state()
                self.assertEqual(ctx.exception.code, "capture_state_missing")
                self.assertEqual(ctx.exception.details.get("reason"), "capture_state_missing")
                # Never leaks bridge credentials or paths in the error.
                rendered = json.dumps(ctx.exception.details, ensure_ascii=False)
                self.assertNotIn("bridge-token", rendered)
                self.assertNotIn(str(root), rendered)

    def test_valid_originals_are_returned_and_re_read_every_call(self) -> None:
        root = _temp_root(self)
        _write_descriptor(
            root,
            _descriptor_document(
                originals={
                    "enabled": False,
                    "generation": 3,
                    "cause": "legacy_migrated",
                    "updated_at": "2027-01-01T00:00:00.000Z",
                }
            ),
        )
        reader = self._reader(root)
        state = reader.capture_state()
        self.assertEqual(
            state, {"enabled": False, "generation": 3, "cause": "legacy_migrated"}
        )
        self.assertEqual(set(state), {"enabled", "generation", "cause"})
        self.assertNotIn("url", state)
        self.assertNotIn("token", state)
        # A later atomic descriptor rewrite (new generation) must be observed
        # immediately: the engine never caches an old gate.
        _write_descriptor(
            root,
            _descriptor_document(
                originals={"enabled": True, "generation": 8, "cause": "user"}
            ),
        )
        state = reader.capture_state()
        self.assertEqual(state, {"enabled": True, "generation": 8, "cause": "user"})

    def test_non_loopback_descriptor_is_rejected_even_when_originals_enabled(self) -> None:
        root = _temp_root(self)
        _write_descriptor(
            root,
            _descriptor_document(
                originals={"enabled": True, "generation": 7, "cause": "user"},
                url="http://192.168.1.50:45678",
            ),
        )
        with self.assertRaises(KnowUError) as ctx:
            self._reader(root).capture_state()
        self.assertEqual(ctx.exception.code, "reference_host_unavailable")
        self.assertEqual(ctx.exception.details.get("reason"), "non_loopback_bridge")

    def test_malformed_descriptor_json_is_fail_closed(self) -> None:
        root = _temp_root(self)
        path = root / "connect" / "host-reader.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not-json", encoding="utf-8")
        with self.assertRaises(KnowUError) as ctx:
            self._reader(root).capture_state()
        self.assertEqual(ctx.exception.code, "reference_host_unavailable")
        self.assertEqual(ctx.exception.details.get("reason"), "descriptor_invalid")


class LogLayerRouteTests(unittest.TestCase):
    # ------------------------------------------------------------------ auth
    def test_routes_require_internal_token_and_drop_non_loopback(self) -> None:
        stack = _make_stack(self)
        payloads = {
            STATUS_PATH: {},
            SYNC_PATH: _sync_payload(
                stack, turns=[{"turn": "1", "pointers": []}]
            ),
            PURGE_PATH: {"schema_version": 1, "host": "dsh", "session": "s"},
        }
        for path, payload in payloads.items():
            with self.subTest(path=path, case="missing"):
                response, body = _post(stack.app, path, payload, token=None)
                _assert_clean_error(
                    self, response, body, stack=stack, status=401,
                    code="internal_auth_missing",
                )
            with self.subTest(path=path, case="invalid"):
                response, body = _post(
                    stack.app, path, payload, token="wrong-" + "x" * 24
                )
                _assert_clean_error(
                    self, response, body, stack=stack, status=401,
                    code="internal_auth_invalid",
                )
            with self.subTest(path=path, case="non_loopback"):
                response, body = _post(
                    stack.app, path, payload, token=stack.token,
                    client_host="192.168.1.50",
                )
                _assert_clean_error(
                    self, response, body, stack=stack, status=403,
                    code="non_loopback_peer",
                )
        # Auth rejections happen before any handler: zero index / reader / gate.
        self.assertFalse(stack.log.index.path.exists())
        self.assertEqual(stack.log.index.peek_stats()["segments"], 0)
        self.assertEqual(stack.reader.read_calls, 0)
        self.assertEqual(stack.reader.capture_calls, 0)

    # ---------------------------------------------------------------- status
    def test_status_reports_gate_index_and_fingerprint_without_leaks(self) -> None:
        stack = _make_stack(self)
        response, body = _post(stack.app, STATUS_PATH, {}, token=stack.token)
        self.assertEqual(response.status, 200)
        self.assertTrue(body["ok"])
        data = body["data"]
        self.assertTrue(data["enabled"])
        self.assertTrue(data["available"])
        self.assertIsNone(data["reason"])
        self.assertIsNone(data["disabled_cause"])
        self.assertEqual(data["generation"], 7)
        self.assertNotIn("legacy_source", data)
        index = data["index"]
        self.assertEqual(index["schema_version"], 2)
        self.assertEqual(index["path_kind"], "bank_derived")
        self.assertEqual(index["segments"], 0)
        self.assertEqual(index["sessions"], 0)
        self.assertEqual(index["turns"], 0)
        self.assertIsInstance(index["instance_id"], str)
        self.assertTrue(index["instance_id"])
        self.assertNotIn("path", index)
        raw = response.body.decode("utf-8")
        for forbidden in (
            str(stack.root),
            "original_log_index",
            "parameters.json",
            "host-reader.json",
            stack.token,
            "bridge-token",
        ):
            self.assertNotIn(forbidden, raw)

        # Empty body is accepted for status; no path/text fields appear.
        response, body = _post(stack.app, STATUS_PATH, token=stack.token, raw=b"")
        self.assertEqual(response.status, 200)
        self.assertNotIn("legacy_source", body["data"])

        # Candidate fingerprint: only a boolean is returned, no path; a wrong
        # value yields false, the actual parameters file fingerprint yields true.
        wrong = "0" * 64
        response, body = _post(
            stack.app,
            STATUS_PATH,
            {"candidate_parameters_fingerprint": wrong},
            token=stack.token,
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(
            body["data"]["legacy_source"], {"parameters_file_confirmed": False}
        )
        self.assertNotIn(wrong, response.body.decode("utf-8"))
        actual = fingerprint_parameters_path(stack.store.source_path)
        response, body = _post(
            stack.app,
            STATUS_PATH,
            {"candidate_parameters_fingerprint": actual},
            token=stack.token,
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(
            body["data"]["legacy_source"], {"parameters_file_confirmed": True}
        )
        raw = response.body.decode("utf-8")
        self.assertNotIn(actual, raw)
        self.assertNotIn(str(stack.root), raw)
        self.assertNotIn("parameters.json", raw)

        capture_before = stack.reader.capture_calls
        extra_cases = (
            (
                "bad_candidate_type",
                {"candidate_parameters_fingerprint": 123},
                "invalid_argument",
            ),
            (
                "empty_candidate",
                {"candidate_parameters_fingerprint": "   "},
                "invalid_argument",
            ),
            (
                "unknown_field",
                {"candidate_parameters_fingerprint": actual, "path": "C:/secret"},
                "invalid_argument",
            ),
        )
        for name, payload, code in extra_cases:
            with self.subTest(case=name):
                response, body = _post(
                    stack.app, STATUS_PATH, payload, token=stack.token
                )
                _assert_clean_error(
                    self, response, body, stack=stack, status=400, code=code
                )
                self.assertNotIn("C:/secret", response.body.decode("utf-8"))
        # Invalid status requests never reached the engine gate.
        self.assertEqual(stack.reader.capture_calls, capture_before)

    def test_status_bad_json_is_structured(self) -> None:
        stack = _make_stack(self)
        response, body = _post(
            stack.app, STATUS_PATH, token=stack.token, raw=b"{not-json"
        )
        _assert_clean_error(
            self, response, body, stack=stack, status=400, code="bad_request"
        )
        response, body = _post(stack.app, STATUS_PATH, token=stack.token, raw=b"[]")
        _assert_clean_error(
            self, response, body, stack=stack, status=400, code="bad_request"
        )
        self.assertEqual(stack.reader.capture_calls, 0)
        self.assertFalse(stack.log.index.path.exists())

    def test_status_when_gate_closed_carries_cause_and_does_not_create_index(self) -> None:
        stack = _make_stack(self, gate=False, generation=3, cause="legacy_migrated")
        response, body = _post(stack.app, STATUS_PATH, {}, token=stack.token)
        self.assertEqual(response.status, 200)
        data = body["data"]
        self.assertFalse(data["enabled"])
        self.assertFalse(data["available"])
        self.assertEqual(data["reason"], "log_layer_disabled")
        self.assertEqual(data["disabled_cause"], "legacy_migrated")
        self.assertEqual(data["generation"], 3)
        self.assertEqual(data["index"]["schema_version"], 2)
        self.assertIsNone(data["index"]["instance_id"])
        self.assertEqual(data["index"]["segments"], 0)
        self.assertFalse(stack.log.index.path.exists())
        raw = response.body.decode("utf-8")
        self.assertNotIn(str(stack.root), raw)
        self.assertNotIn(stack.token, raw)

    def test_status_with_real_descriptor_reader_fail_closed_cases(self) -> None:
        bridge_root = _temp_root(self, prefix="knowu-lb-bridge-")
        reader = DshHostReaderClient(bridge_root, timeout_ms=1000)
        stack = _make_stack(self, reader=reader)

        # 1) No descriptor: host_reader_unavailable / reference_host_unavailable.
        response, body = _post(stack.app, STATUS_PATH, {}, token=stack.token)
        self.assertEqual(response.status, 200)
        data = body["data"]
        self.assertFalse(data["enabled"])
        self.assertFalse(data["available"])
        self.assertEqual(data["reason"], "host_reader_unavailable")
        self.assertEqual(data["disabled_cause"], "reference_host_unavailable")
        self.assertIsNone(data["generation"])
        self.assertIsNone(data["index"]["instance_id"])
        self.assertFalse(stack.log.index.path.exists())

        # 2) v1 descriptor without originals: never defaults to enabled.
        _write_descriptor(
            bridge_root,
            {
                "version": 1,
                "url": "http://127.0.0.1:45678",
                "token": "bridge-token-" + "t" * 24,
            },
        )
        response, body = _post(stack.app, STATUS_PATH, {}, token=stack.token)
        self.assertEqual(response.status, 200)
        data = body["data"]
        self.assertFalse(data["enabled"])
        self.assertFalse(data["available"])
        self.assertEqual(data["reason"], "host_reader_unavailable")
        self.assertEqual(data["disabled_cause"], "capture_state_missing")
        self.assertIsNone(data["generation"])
        self.assertFalse(stack.log.index.path.exists())

        # 3) Explicitly closed gate: log_layer_disabled + cause, still no index.
        _write_descriptor(
            bridge_root,
            _descriptor_document(
                originals={"enabled": False, "generation": 3, "cause": "legacy_migrated"}
            ),
        )
        response, body = _post(stack.app, STATUS_PATH, {}, token=stack.token)
        self.assertEqual(response.status, 200)
        data = body["data"]
        self.assertFalse(data["enabled"])
        self.assertFalse(data["available"])
        self.assertEqual(data["reason"], "log_layer_disabled")
        self.assertEqual(data["disabled_cause"], "legacy_migrated")
        self.assertEqual(data["generation"], 3)
        self.assertFalse(stack.log.index.path.exists())

        # 4) Open gate from the same live descriptor: enabled/available + index.
        _write_descriptor(
            bridge_root,
            _descriptor_document(
                originals={"enabled": True, "generation": 5, "cause": "default"}
            ),
        )
        response, body = _post(stack.app, STATUS_PATH, {}, token=stack.token)
        self.assertEqual(response.status, 200)
        data = body["data"]
        self.assertTrue(data["enabled"])
        self.assertTrue(data["available"])
        self.assertIsNone(data["reason"])
        self.assertIsNone(data["disabled_cause"])
        self.assertEqual(data["generation"], 5)
        self.assertEqual(data["index"]["schema_version"], 2)
        self.assertIsInstance(data["index"]["instance_id"], str)
        self.assertNotIn("legacy_source", data)

        # 5) Non-loopback descriptor is never trusted, even with originals.
        _write_descriptor(
            bridge_root,
            _descriptor_document(
                originals={"enabled": True, "generation": 9, "cause": "user"},
                url="http://10.0.0.9:45678",
            ),
        )
        response, body = _post(stack.app, STATUS_PATH, {}, token=stack.token)
        self.assertEqual(response.status, 200)
        data = body["data"]
        self.assertFalse(data["enabled"])
        self.assertFalse(data["available"])
        self.assertEqual(data["reason"], "host_reader_unavailable")
        self.assertEqual(data["disabled_cause"], "reference_host_unavailable")
        self.assertIsNone(data["generation"])
        raw = response.body.decode("utf-8")
        self.assertNotIn("bridge-token", raw)
        self.assertNotIn(str(bridge_root), raw)
        self.assertNotIn(str(stack.root), raw)

    # ------------------------------------------------------------------ sync
    def test_sync_indexes_verified_turns_and_is_idempotent(self) -> None:
        stack = _make_stack(self)
        stack.reader.put("sess-1", "1", "alpha beta 量子")
        stack.reader.put("sess-1", "2", "gamma 😀")
        p1 = _pointer("sess-1", "1", "alpha beta 量子")
        p2 = _pointer("sess-1", "2", "gamma 😀")
        payload = _sync_payload(
            stack,
            turns=[
                {"turn": "1", "pointers": [p1]},
                {"turn": "2", "ts": 1700000000.5, "pointers": [p2]},
            ],
        )
        response, body = _post(stack.app, SYNC_PATH, payload, token=stack.token)
        self.assertEqual(response.status, 200)
        self.assertTrue(body["ok"])
        data = body["data"]
        self.assertTrue(data["ok"])
        self.assertEqual(data["host"], "dsh")
        self.assertEqual(data["session"], "sess-1")
        self.assertEqual(data["generation"], 7)
        self.assertEqual(data["scene_id"], stack.scene_id)
        self.assertEqual(
            data["turns"],
            [
                {
                    "turn": "1",
                    "status": "indexed",
                    "indexed": 1,
                    "unchanged": False,
                    "removed": 0,
                    "failed": [],
                },
                {
                    "turn": "2",
                    "status": "indexed",
                    "indexed": 1,
                    "unchanged": False,
                    "removed": 0,
                    "failed": [],
                },
            ],
        )
        raw = response.body.decode("utf-8")
        for text in ("alpha beta", "量子", "gamma", "😀", str(stack.root)):
            self.assertNotIn(text, raw)
        stats = stack.log.index.peek_stats()
        self.assertEqual(stats["segments"], 2)
        self.assertEqual(stats["turns"], 2)
        self.assertEqual(stats["sessions"], 1)
        index_bytes = stack.log.index.path.read_bytes()
        for marker in (b"alpha beta", "量子".encode("utf-8"), "gamma".encode("utf-8")):
            self.assertNotIn(marker, index_bytes)
        self.assertEqual(stack.reader.read_calls, 2)

        # Replaying the identical request: unchanged, no readback, no embed,
        # no duplicate rows and no new turns.
        response, body = _post(stack.app, SYNC_PATH, payload, token=stack.token)
        self.assertEqual(response.status, 200)
        turns = body["data"]["turns"]
        self.assertEqual([item["status"] for item in turns], ["unchanged", "unchanged"])
        self.assertTrue(all(item["unchanged"] is True for item in turns))
        self.assertTrue(all(item["indexed"] == 0 for item in turns))
        self.assertTrue(all(item["removed"] == 0 for item in turns))
        self.assertTrue(all(item["failed"] == [] for item in turns))
        self.assertEqual(stack.reader.read_calls, 2)
        after_replay = stack.log.index.peek_stats()
        self.assertEqual(after_replay["segments"], 2)
        self.assertEqual(after_replay["turns"], 2)
        self.assertEqual(after_replay["sessions"], 1)

        # Changed turn text: the old segment is removed atomically and the new
        # verified pointer replaces it (whole-turn replacement).
        old_ref = build_original_index_ref(p1)
        stack.reader.put("sess-1", "1", "delta text")
        new_pointer = _pointer("sess-1", "1", "delta text")
        new_ref = build_original_index_ref(new_pointer)
        changed = _sync_payload(
            stack, turns=[{"turn": "1", "pointers": [new_pointer]}]
        )
        response, body = _post(stack.app, SYNC_PATH, changed, token=stack.token)
        self.assertEqual(response.status, 200)
        result = body["data"]["turns"][0]
        self.assertEqual(result["status"], "indexed")
        self.assertEqual(result["indexed"], 1)
        self.assertEqual(result["removed"], 1)
        self.assertEqual(result["failed"], [])
        self.assertEqual(stack.reader.read_calls, 3)
        stats = stack.log.index.peek_stats()
        self.assertEqual(stats["segments"], 2)
        self.assertEqual(stats["turns"], 2)
        self.assertIsNone(stack.log.index.get(old_ref))
        self.assertIsNotNone(stack.log.index.get(new_ref))
        self.assertNotIn(b"delta text", stack.log.index.path.read_bytes())

    def test_sync_reports_failed_pointer_without_persisting_fake_text(self) -> None:
        stack = _make_stack(self)
        marker = "good synthetic text"
        stack.reader.put("sess-f", "1", marker)
        good = _pointer("sess-f", "1", marker)
        bad = _pointer(
            "sess-f",
            "1",
            marker,
            end=4,
            sha_override="f" * 64,
        )
        payload = _sync_payload(
            stack,
            session="sess-f",
            turns=[{"turn": "1", "pointers": [good, bad]}],
        )
        response, body = _post(stack.app, SYNC_PATH, payload, token=stack.token)
        self.assertEqual(response.status, 200)
        result = body["data"]["turns"][0]
        self.assertEqual(result["status"], "indexed")
        self.assertEqual(result["indexed"], 1)
        self.assertEqual(
            result["failed"],
            [{"ref_id": build_original_index_ref(bad), "code": "reference_hash_mismatch"}],
        )
        self.assertNotIn(marker, response.body.decode("utf-8"))
        stats = stack.log.index.peek_stats()
        self.assertEqual(stats["segments"], 1)
        self.assertIsNone(stack.log.index.get(build_original_index_ref(bad)))
        self.assertNotIn(marker.encode("utf-8"), stack.log.index.path.read_bytes())

        # A turn whose only pointer fails still replaces (removes) old rows and
        # persists no fabricated text; the failure is a structured 200 result.
        stack.reader.put("sess-f", "2", "another synthetic turn")
        mismatch = _pointer(
            "sess-f", "2", "another synthetic turn", sha_override="e" * 64
        )
        payload = _sync_payload(
            stack,
            session="sess-f",
            turns=[{"turn": "2", "pointers": [mismatch]}],
        )
        response, body = _post(stack.app, SYNC_PATH, payload, token=stack.token)
        self.assertEqual(response.status, 200)
        result = body["data"]["turns"][0]
        self.assertEqual(result["indexed"], 0)
        self.assertEqual(result["failed"][0]["code"], "reference_hash_mismatch")
        self.assertEqual(stack.log.index.peek_stats()["segments"], 1)
        self.assertNotIn(
            b"another synthetic turn", stack.log.index.path.read_bytes()
        )

    def test_sync_rejects_bad_requests_with_structured_errors_and_zero_write(self) -> None:
        stack = _make_stack(self)
        stack.reader.put("s", "1", "abc")
        valid_pointer = _pointer("s", "1", "abc")

        base = {
            "schema_version": 1,
            "host": "dsh",
            "generation": 7,
            "session": "s",
            "cwd": str(stack.workspace),
            "turns": [{"turn": "1", "pointers": [valid_pointer]}],
        }

        def variant(**changes):
            copy = dict(base)
            copy.update(changes)
            return copy

        over_limit_body = b'{"pad":"' + b"x" * (256 * 1024) + b'"}'
        too_many_turns = [
            {"turn": str(index), "pointers": []} for index in range(17)
        ]
        too_many_pointers = [{} for _ in range(129)]
        span_pointer = _pointer(
            "s", "1", "abc", end=8193, sha_override="a" * 64
        )
        cases: list[tuple[str, str, Any, bytes | None, int, str]] = [
            ("bad_json", SYNC_PATH, None, b"{not-json", 400, "bad_request"),
            ("non_object_json", SYNC_PATH, None, b"[]", 400, "bad_request"),
            ("empty_body", SYNC_PATH, None, b"", 400, "bad_request"),
            (
                "missing_schema_version",
                SYNC_PATH,
                {key: value for key, value in base.items() if key != "schema_version"},
                None,
                400,
                "invalid_argument",
            ),
            ("schema_version_2", SYNC_PATH, variant(schema_version=2), None, 400, "invalid_argument"),
            ("schema_version_bool", SYNC_PATH, variant(schema_version=True), None, 400, "invalid_argument"),
            ("host_trae", SYNC_PATH, variant(host="trae"), None, 400, "host_not_supported"),
            ("host_empty", SYNC_PATH, variant(host=""), None, 400, "host_not_supported"),
            ("host_missing", SYNC_PATH, {k: v for k, v in base.items() if k != "host"}, None, 400, "host_not_supported"),
            ("generation_missing", SYNC_PATH, {k: v for k, v in base.items() if k != "generation"}, None, 400, "invalid_argument"),
            ("generation_string", SYNC_PATH, variant(generation="7"), None, 400, "invalid_argument"),
            ("generation_bool", SYNC_PATH, variant(generation=True), None, 400, "invalid_argument"),
            ("generation_negative", SYNC_PATH, variant(generation=-1), None, 400, "invalid_argument"),
            ("session_missing", SYNC_PATH, {k: v for k, v in base.items() if k != "session"}, None, 400, "invalid_argument"),
            ("session_empty", SYNC_PATH, variant(session="  "), None, 400, "invalid_argument"),
            ("session_number", SYNC_PATH, variant(session=123), None, 400, "invalid_argument"),
            ("cwd_missing", SYNC_PATH, {k: v for k, v in base.items() if k != "cwd"}, None, 400, "invalid_argument"),
            ("cwd_empty", SYNC_PATH, variant(cwd="  "), None, 400, "invalid_argument"),
            ("turns_missing", SYNC_PATH, {k: v for k, v in base.items() if k != "turns"}, None, 400, "invalid_argument"),
            ("turns_empty", SYNC_PATH, variant(turns=[]), None, 400, "invalid_argument"),
            ("turns_not_list", SYNC_PATH, variant(turns="x"), None, 400, "invalid_argument"),
            ("turns_over_16", SYNC_PATH, variant(turns=too_many_turns), None, 400, "invalid_argument"),
            (
                "pointers_over_128",
                SYNC_PATH,
                variant(turns=[{"turn": "1", "pointers": too_many_pointers}]),
                None,
                400,
                "invalid_argument",
            ),
            (
                "turn_not_canonical",
                SYNC_PATH,
                variant(turns=[{"turn": "01", "pointers": []}]),
                None,
                400,
                "invalid_argument",
            ),
            (
                "turn_duplicate",
                SYNC_PATH,
                variant(
                    turns=[
                        {"turn": "1", "pointers": []},
                        {"turn": "1", "pointers": []},
                    ]
                ),
                None,
                400,
                "invalid_argument",
            ),
            (
                "turn_ts_bad",
                SYNC_PATH,
                variant(turns=[{"turn": "1", "ts": "now", "pointers": []}]),
                None,
                400,
                "invalid_argument",
            ),
            (
                "turn_ts_nan",
                SYNC_PATH,
                variant(turns=[{"turn": "1", "ts": float("nan"), "pointers": []}]),
                None,
                400,
                "invalid_argument",
            ),
            (
                "turn_pointers_not_list",
                SYNC_PATH,
                variant(turns=[{"turn": "1", "pointers": {}}]),
                None,
                400,
                "invalid_argument",
            ),
            (
                "turn_unknown_field",
                SYNC_PATH,
                variant(turns=[{"turn": "1", "pointers": [], "extra": 1}]),
                None,
                400,
                "invalid_argument",
            ),
            ("top_level_unknown_field", SYNC_PATH, variant(extra=1), None, 400, "invalid_argument"),
            ("body_over_256k", SYNC_PATH, None, over_limit_body, 400, "invalid_argument"),
            (
                "pointer_span_over_8192",
                SYNC_PATH,
                variant(turns=[{"turn": "1", "pointers": [span_pointer]}]),
                None,
                400,
                "reference_pointer_out_of_range",
            ),
            (
                "pointer_invalid_offset",
                SYNC_PATH,
                variant(
                    turns=[
                        {
                            "turn": "1",
                            "pointers": [
                                {
                                    **valid_pointer,
                                    "offset": {"start": 0, "end": 0},
                                }
                            ],
                        }
                    ]
                ),
                None,
                400,
                "reference_pointer_invalid",
            ),
            (
                "pointer_host_mismatch",
                SYNC_PATH,
                variant(
                    turns=[
                        {
                            "turn": "1",
                            "pointers": [{**valid_pointer, "host": "trae"}],
                        }
                    ]
                ),
                None,
                400,
                "host_not_supported",
            ),
        ]
        before = stack.log.index.peek_stats()
        self.assertEqual(before["segments"], 0)
        self.assertFalse(stack.log.index.path.exists())
        captures_before = stack.reader.capture_calls
        for name, path, payload, raw, status, code in cases:
            with self.subTest(case=name):
                response, body = _post(
                    stack.app, path, payload, token=stack.token, raw=raw
                )
                _assert_clean_error(
                    self, response, body, stack=stack, status=status, code=code
                )
                self.assertNotIn("abc", response.body.decode("utf-8"))
                self.assertEqual(
                    stack.log.index.peek_stats(),
                    before,
                    msg=f"{name} must not write the derived index",
                )
                self.assertFalse(stack.log.index.path.exists())
                self.assertEqual(
                    stack.reader.read_calls,
                    0,
                    msg=f"{name} must not read host originals",
                )
                self.assertEqual(
                    stack.reader.capture_calls,
                    captures_before,
                    msg=f"{name} must fail before the capture gate is consulted",
                )

    def test_sync_bad_scene_is_structured_and_writes_nothing(self) -> None:
        stack = _make_stack(self)
        stack.reader.put("s", "1", "abc")
        pointer = _pointer("s", "1", "abc")
        not_a_directory = stack.root / "plain-file"
        not_a_directory.write_text("x", encoding="utf-8")
        cases = {
            "nonexistent_cwd": str(stack.root / "does-not-exist"),
            "file_cwd": str(not_a_directory),
        }
        for name, cwd in cases.items():
            with self.subTest(case=name):
                payload = _sync_payload(
                    stack,
                    session="s",
                    generation=7,
                    cwd=cwd,
                    turns=[{"turn": "1", "pointers": [pointer]}],
                )
                response, body = _post(
                    stack.app, SYNC_PATH, payload, token=stack.token
                )
                _assert_clean_error(
                    self, response, body, stack=stack, status=400,
                    code="scene_unresolved",
                )
                self.assertEqual(stack.reader.read_calls, 0)
                self.assertFalse(stack.log.index.path.exists())
                self.assertEqual(stack.log.index.peek_stats()["segments"], 0)
                raw = response.body.decode("utf-8")
                self.assertNotIn(cwd, raw)
                self.assertNotIn("abc", raw)

    def test_sync_gate_closed_or_wrong_generation_writes_nothing(self) -> None:
        # Closed gate: log_layer_disabled and zero readback/write.
        closed = _make_stack(self, gate=False, generation=3, cause="user")
        closed.reader.put("s", "1", "abc")
        pointer = _pointer("s", "1", "abc")
        payload = _sync_payload(
            closed,
            session="s",
            generation=3,
            turns=[{"turn": "1", "pointers": [pointer]}],
        )
        response, body = _post(closed.app, SYNC_PATH, payload, token=closed.token)
        _assert_clean_error(
            self, response, body, stack=closed, status=400, code="log_layer_disabled"
        )
        self.assertEqual(closed.reader.read_calls, 0)
        self.assertFalse(closed.log.index.path.exists())
        self.assertEqual(closed.log.index.peek_stats()["segments"], 0)
        raw = response.body.decode("utf-8")
        self.assertNotIn("abc", raw)
        self.assertNotIn(str(closed.root), raw)

        # Wrong generation: log_layer_gate_changed (structured conflict).
        open_stack = _make_stack(self, gate=True, generation=7)
        open_stack.reader.put("s", "1", "abc")
        pointer = _pointer("s", "1", "abc")
        payload = _sync_payload(
            open_stack,
            session="s",
            generation=6,
            turns=[{"turn": "1", "pointers": [pointer]}],
        )
        response, body = _post(
            open_stack.app, SYNC_PATH, payload, token=open_stack.token
        )
        _assert_clean_error(
            self, response, body, stack=open_stack, status=409,
            code="log_layer_gate_changed",
        )
        self.assertEqual(open_stack.reader.read_calls, 0)
        self.assertFalse(open_stack.log.index.path.exists())
        self.assertEqual(open_stack.log.index.peek_stats()["segments"], 0)

    def test_sync_in_flight_gate_change_writes_nothing(self) -> None:
        # Gate is disabled between readback and the pre-commit re-check.
        stack = _make_stack(self, gate=True, generation=7)
        stack.reader.put("s", "1", "abc")
        pointer = _pointer("s", "1", "abc")

        def close_gate(_pointer, _text):
            stack.reader.enabled = False
            stack.reader.cause = "disabled"

        stack.reader.on_read = close_gate
        payload = _sync_payload(
            stack,
            session="s",
            generation=7,
            turns=[{"turn": "1", "pointers": [pointer]}],
        )
        response, body = _post(stack.app, SYNC_PATH, payload, token=stack.token)
        _assert_clean_error(
            self, response, body, stack=stack, status=400, code="log_layer_disabled"
        )
        self.assertEqual(stack.reader.read_calls, 1)
        self.assertFalse(stack.log.index.path.exists())
        self.assertEqual(stack.log.index.peek_stats()["segments"], 0)

        # Generation changes between readback and the pre-commit re-check.
        stack2 = _make_stack(self, gate=True, generation=7)
        stack2.reader.put("s", "1", "abc")

        def bump_generation(_pointer, _text):
            stack2.reader.generation = 8

        stack2.reader.on_read = bump_generation
        payload = _sync_payload(
            stack2,
            session="s",
            generation=7,
            turns=[{"turn": "1", "pointers": [pointer]}],
        )
        response, body = _post(stack2.app, SYNC_PATH, payload, token=stack2.token)
        _assert_clean_error(
            self, response, body, stack=stack2, status=409,
            code="log_layer_gate_changed",
        )
        self.assertEqual(stack2.reader.read_calls, 1)
        self.assertFalse(stack2.log.index.path.exists())
        self.assertEqual(stack2.log.index.peek_stats()["segments"], 0)

    # ----------------------------------------------------------------- purge
    def test_purge_is_idempotent_and_ignores_gate(self) -> None:
        stack = _make_stack(self, gate=True, generation=7)
        stack.reader.put("sess-p", "1", "alpha")
        stack.reader.put("sess-p", "2", "beta")
        pointers = [
            _pointer("sess-p", "1", "alpha"),
            _pointer("sess-p", "2", "beta"),
        ]
        payload = _sync_payload(
            stack,
            session="sess-p",
            generation=7,
            turns=[
                {"turn": "1", "pointers": [pointers[0]]},
                {"turn": "2", "pointers": [pointers[1]]},
            ],
        )
        response, body = _post(stack.app, SYNC_PATH, payload, token=stack.token)
        self.assertEqual(response.status, 200)
        stats = stack.log.index.peek_stats()
        self.assertEqual(stats["segments"], 2)
        self.assertEqual(stats["turns"], 2)
        reads_after_sync = stack.reader.read_calls

        purge = {"schema_version": 1, "host": "dsh", "session": "sess-p"}
        response, body = _post(stack.app, PURGE_PATH, purge, token=stack.token)
        self.assertEqual(response.status, 200)
        data = body["data"]
        self.assertTrue(data["ok"])
        self.assertEqual(data["host"], "dsh")
        self.assertEqual(data["session"], "sess-p")
        self.assertEqual(data["removed_segments"], 2)
        self.assertEqual(data["removed_turns"], 2)
        self.assertGreaterEqual(data["removed_terms"], 0)
        stats = stack.log.index.peek_stats()
        self.assertEqual(stats["segments"], 0)
        self.assertEqual(stats["turns"], 0)
        self.assertEqual(stats["sessions"], 0)
        # Purge never reads host originals.
        self.assertEqual(stack.reader.read_calls, reads_after_sync)

        # Repeat calls and unknown sessions are idempotent zero-count successes.
        for session in ("sess-p", "missing-session"):
            with self.subTest(session=session, case="idempotent"):
                response, body = _post(
                    stack.app,
                    PURGE_PATH,
                    {"schema_version": 1, "host": "dsh", "session": session},
                    token=stack.token,
                )
                self.assertEqual(response.status, 200)
                self.assertEqual(
                    body["data"]["removed_segments"], 0
                )
                self.assertEqual(body["data"]["removed_turns"], 0)
                self.assertEqual(body["data"]["removed_terms"], 0)

        # Index a second session, then close the gate: purge must still work and
        # must not consult the gate or read originals.
        stack.reader.put("sess-q", "1", "gamma")
        qpointer = _pointer("sess-q", "1", "gamma")
        response, body = _post(
            stack.app,
            SYNC_PATH,
            _sync_payload(
                stack,
                session="sess-q",
                generation=7,
                turns=[{"turn": "1", "pointers": [qpointer]}],
            ),
            token=stack.token,
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(stack.log.index.peek_stats()["segments"], 1)
        stack.reader.enabled = False
        stack.reader.generation = 9
        stack.reader.cause = "disabled"
        reads_before = stack.reader.read_calls
        captures_before = stack.reader.capture_calls
        response, body = _post(
            stack.app,
            PURGE_PATH,
            {"schema_version": 1, "host": "dsh", "session": "sess-q"},
            token=stack.token,
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(body["data"]["removed_segments"], 1)
        self.assertEqual(body["data"]["removed_turns"], 1)
        self.assertEqual(stack.reader.read_calls, reads_before)
        self.assertEqual(
            stack.reader.capture_calls,
            captures_before,
            "purge must not consult the capture gate",
        )
        self.assertEqual(stack.log.index.peek_stats()["segments"], 0)

    def test_purge_bad_requests_are_structured_and_write_nothing(self) -> None:
        stack = _make_stack(self, gate=True, generation=7)
        stack.reader.put("sess-p", "1", "alpha")
        pointer = _pointer("sess-p", "1", "alpha")
        response, _body = _post(
            stack.app,
            SYNC_PATH,
            _sync_payload(
                stack,
                session="sess-p",
                generation=7,
                turns=[{"turn": "1", "pointers": [pointer]}],
            ),
            token=stack.token,
        )
        self.assertEqual(response.status, 200)
        before = stack.log.index.peek_stats()
        reads_before = stack.reader.read_calls
        captures_before = stack.reader.capture_calls
        cases: list[tuple[str, Any, bytes | None, int, str]] = [
            ("bad_json", None, b"{oops", 400, "bad_request"),
            ("non_object", None, b"[]", 400, "bad_request"),
            ("empty_body", None, b"", 400, "bad_request"),
            (
                "missing_schema_version",
                {"host": "dsh", "session": "sess-p"},
                None,
                400,
                "invalid_argument",
            ),
            (
                "bad_schema_version",
                {"schema_version": 2, "host": "dsh", "session": "sess-p"},
                None,
                400,
                "invalid_argument",
            ),
            (
                "missing_session",
                {"schema_version": 1, "host": "dsh"},
                None,
                400,
                "invalid_argument",
            ),
            (
                "empty_session",
                {"schema_version": 1, "host": "dsh", "session": " "},
                None,
                400,
                "invalid_argument",
            ),
            (
                "host_trae",
                {"schema_version": 1, "host": "trae", "session": "sess-p"},
                None,
                400,
                "host_not_supported",
            ),
            (
                "generation_not_accepted",
                {
                    "schema_version": 1,
                    "host": "dsh",
                    "session": "sess-p",
                    "generation": 7,
                },
                None,
                400,
                "invalid_argument",
            ),
        ]
        for name, payload, raw, status, code in cases:
            with self.subTest(case=name):
                response, body = _post(
                    stack.app, PURGE_PATH, payload, token=stack.token, raw=raw
                )
                _assert_clean_error(
                    self, response, body, stack=stack, status=status, code=code
                )
                self.assertEqual(stack.log.index.peek_stats(), before)
                self.assertEqual(stack.reader.read_calls, reads_before)
                self.assertEqual(stack.reader.capture_calls, captures_before)


if __name__ == "__main__":
    unittest.main()
