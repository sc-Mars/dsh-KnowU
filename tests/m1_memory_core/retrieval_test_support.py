"""Shared fakes and temp-bank helpers for retrieval tests (no network, no real models)."""

from __future__ import annotations

import json
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from m1_memory_core.retrieval import RetrievalService, RetrievalSettings, build_original_index_ref
from m1_memory_core.storage import sha256_hex
from m2_memory_policy.parameters import ParameterStore
from m2_memory_policy.retrieval import load_retrieval_settings
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    context,
    make_engine,
    make_node,
)


@dataclass
class Stack:
    root: Path
    engine: Any
    clock: MutableClock
    service: RetrievalService
    settings: RetrievalSettings
    scene_id: str | None


class HostError(Exception):
    def __init__(self, code: str, message: str = "host error") -> None:
        super().__init__(message)
        self.code = code


class FakeEmbedder:
    def __init__(
        self,
        *,
        dim: int = 2,
        state: str = "ready",
        reason_code: str | None = None,
        query_vector: Any = None,
        doc_vectors: Any = None,
        default_vector: Any = None,
        query_error: BaseException | None = None,
        docs_error: BaseException | None = None,
        status_error: BaseException | None = None,
        delay: float = 0.0,
        docs_delay: float = 0.0,
    ) -> None:
        self.dim = dim
        self.state = state
        self.reason_code = reason_code
        self.query_vector = query_vector if query_vector is not None else [1.0] + [0.0] * (dim - 1)
        self.doc_vectors = doc_vectors
        self.default_vector = (
            default_vector if default_vector is not None else [1.0] + [0.0] * (dim - 1)
        )
        self.query_error = query_error
        self.docs_error = docs_error
        self.status_error = status_error
        self.delay = delay
        self.docs_delay = docs_delay
        self.embed_query_calls = 0
        self.embed_documents_calls = 0

    def status(self) -> dict[str, Any]:
        if self.status_error is not None:
            raise self.status_error
        return {"state": self.state, "reason_code": self.reason_code}

    def embed_query(self, text: str) -> list[float]:
        self.embed_query_calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.query_error is not None:
            raise self.query_error
        vector = self.query_vector(text) if callable(self.query_vector) else self.query_vector
        return list(vector)

    def _doc_vector(self, text: str) -> list[float]:
        if isinstance(self.doc_vectors, dict):
            for key, vector in self.doc_vectors.items():
                if key in text:
                    return list(vector)
        elif callable(self.doc_vectors):
            return list(self.doc_vectors(text))
        return list(self.default_vector)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.embed_documents_calls += 1
        if self.docs_delay:
            time.sleep(self.docs_delay)
        if self.docs_error is not None:
            raise self.docs_error
        return [self._doc_vector(text) for text in texts]


class FakeHostReader:
    def __init__(self, hosts: dict[tuple[str, str], str] | None = None) -> None:
        self.hosts: dict[tuple[str, str], str] = dict(hosts or {})
        self.calls: list[dict[str, Any]] = []
        self.error: BaseException | None = None
        self.delay = 0.0

    def put(self, session: str, turn: str, text: str) -> None:
        self.hosts[(session, turn)] = text

    def read_slice(self, pointer: dict[str, Any]) -> str | None:
        self.calls.append(dict(pointer))
        if self.delay:
            time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        key = (pointer["session"], pointer["turn"])
        if key not in self.hosts:
            return None
        text = self.hosts[key]
        start = pointer["offset"]["start"]
        end = pointer["offset"]["end"]
        return text[start:end]


class FakeFeedbackPort:
    def __init__(self) -> None:
        self.events: list[Any] = []
        self.error: BaseException | None = None
        self.result: dict[str, Any] | None = None

    def apply_feedback(self, event: Any) -> dict[str, Any]:
        self.events.append(event)
        if self.error is not None:
            raise self.error
        if self.result is not None:
            return dict(self.result)
        return {
            "ok": True,
            "recorded": {
                "used": len(event.used),
                "unused": len(event.unused),
                "rejected": len(event.rejected),
            },
            "nodes_touched": len(set(event.used) | set(event.rejected)),
            "edges_strengthened": len(event.used),
            "edges_weakened": len(event.rejected),
            "observe_only": False,
            "duplicate": False,
        }


class FakeLinkPort:
    def __init__(self) -> None:
        self.requests: list[Any] = []
        self.error: BaseException | None = None

    def request_p_link(self, request: Any) -> dict[str, Any]:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return {"ok": True}


def load_settings(overrides: dict[str, Any] | None = None) -> RetrievalSettings:
    merged = {"model.embedding.dim": 2}
    merged.update(overrides or {})
    root = tempfile.mkdtemp(prefix="knowu-retrieval-params-")
    try:
        path = Path(root) / "overrides.json"
        path.write_text(
            json.dumps({"schema_version": 1, "overrides": merged}), encoding="utf-8"
        )
        store = ParameterStore(path)
        try:
            return load_retrieval_settings(store)
        finally:
            store.close()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def make_stack(
    testcase: Any,
    *,
    overrides: dict[str, Any] | None = None,
    embedder: Any = None,
    host_reader: Any = None,
    feedback_port: Any = None,
    link_port: Any = None,
    with_scene: bool = True,
) -> Stack:
    root = Path(tempfile.mkdtemp(prefix="knowu-retrieval-"))
    testcase.addCleanup(shutil.rmtree, root, True)
    clock = MutableClock()
    engine = make_engine(root, clock=clock)
    testcase.addCleanup(engine.close)
    settings = load_settings(overrides)
    service = RetrievalService(
        engine,
        settings,
        embedder=embedder,
        host_reader=host_reader,
        feedback_port=feedback_port,
        link_port=link_port,
        clock=clock,
    )
    scene_id = None
    if with_scene:
        scene = engine.scenes.bind_workspace(
            str(root / "workspace"), context(engine, "op:scene")
        )
        scene_id = scene.scene_id
    return Stack(
        root=root,
        engine=engine,
        clock=clock,
        service=service,
        settings=settings,
        scene_id=scene_id,
    )


def make_pointer(
    host_text: str,
    *,
    session: str = "dsh",
    turn: str = "t1",
    start: int = 0,
    end: int | None = None,
    host: str = "dsh",
    sha_override: str | None = None,
) -> dict[str, Any]:
    if end is None:
        end = len(host_text)
    fragment = host_text[start:end]
    return {
        "host": host,
        "session": session,
        "turn": turn,
        "offset": {"start": start, "end": end},
        "sha256": sha_override if sha_override is not None else sha256_hex(fragment),
    }


def make_reference_node(
    engine: Any,
    *,
    title: str,
    body: str,
    reference_text: str,
    pointer: dict[str, Any],
    scene_id: str | None = None,
    index_ref: str | None = None,
) -> Any:
    return make_node(
        engine,
        title=title,
        body=body,
        scene_id=scene_id,
        reference_text=reference_text,
        reference_pointers=[pointer],
        original_index_refs=(
            [index_ref] if index_ref is not None else [build_original_index_ref(pointer)]
        ),
    )


def new_context(engine: Any, suffix: str = "attach") -> Any:
    return context(engine, f"op:{suffix}:{id(engine)}:{time.time_ns()}")
