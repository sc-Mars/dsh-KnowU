"""EmbeddingPort adapter over the M5 ModelManager status and injected inference."""

from __future__ import annotations

from typing import Any, Mapping

from common.diagnostics import KnowUError


class ModelManagerEmbeddingPort:
    """EmbeddingPort adapter over ModelManager status.

    Model status stays truthful (absent/warming/ready/failed). Inference is only
    forwarded when a concrete embedding runtime (``embed_query`` /
    ``embed_documents``) is injected; otherwise calls fail so retrieval
    degrades to keyword search instead of faking vectors.
    """

    def __init__(self, model_manager: Any, inference: Any | None = None) -> None:
        self._manager = model_manager
        self._inference = inference

    def status(self) -> Mapping[str, Any]:
        status = self._manager.status()
        return {
            "state": getattr(status, "state", None),
            "reason_code": getattr(status, "reason_code", None),
            "verified_files": getattr(status, "verified_files", None),
            "total_files": getattr(status, "total_files", None),
        }

    def embed_documents(self, texts: Any) -> Any:
        inference = self._inference
        if inference is None or not callable(getattr(inference, "embed_documents", None)):
            raise KnowUError(
                "embedding_runtime_unavailable",
                "模型推理运行时尚未注入或不支持文档嵌入；语义检索降级为关键词",
            )
        return inference.embed_documents(texts)

    def embed_query(self, text: str) -> Any:
        inference = self._inference
        if inference is None or not callable(getattr(inference, "embed_query", None)):
            raise KnowUError(
                "embedding_runtime_unavailable",
                "模型推理运行时尚未注入或不支持查询嵌入；语义检索降级为关键词",
            )
        return inference.embed_query(text)
