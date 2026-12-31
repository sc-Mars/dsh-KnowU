"""Real bge-m3 embedding runtime: local-only CPU loading and L2-normalized inference.

``sentence_transformers`` is imported lazily inside the default backend so the
foundation test path never requires torch / sentence-transformers. Tests inject
an ``EncoderBackend`` and never touch a real model or the network.
"""

from __future__ import annotations

import math
import threading
from pathlib import Path
from typing import Any, Protocol, Sequence, runtime_checkable

from m5_platform.download import ModelManifest

from .state import ModelLoadError

_LOAD_FAILED = "embedding_load_failed"
_INFERENCE_ERROR = "embedding_inference_error"
_PROBE_TEXT = "KnowU embedding probe"


@runtime_checkable
class EncoderBackend(Protocol):
    """Injectable encoder backend: maps a list of texts to rows of floats."""

    def encode(self, texts: list[str]) -> Any: ...


class SentenceTransformerBackend:
    """Local CPU sentence-transformers backend with a lazy import.

    The model directory is always passed explicitly together with
    ``local_files_only=True`` so the Hub is never contacted, even if the
    optional dependency is installed.
    """

    def __init__(self, model_dir: str | Path) -> None:
        self._source = str(Path(model_dir).resolve())
        self._model: Any | None = None
        self._load_lock = threading.RLock()

    def load(self) -> None:
        """Import the optional stack and instantiate the model from local files."""

        with self._load_lock:
            if self._model is not None:
                return
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as exc:
                raise ModelLoadError(
                    _LOAD_FAILED,
                    "缺少推理依赖 sentence-transformers（应由便携运行时随包提供）；模型保持未就绪",
                    retryable=True,
                ) from exc
            try:
                model = SentenceTransformer(
                    self._source,
                    device="cpu",
                    local_files_only=True,
                )
            except Exception as exc:  # noqa: BLE001 - any load failure stays failed
                raise ModelLoadError(
                    _LOAD_FAILED,
                    f"本地模型加载失败：{type(exc).__name__}",
                    retryable=True,
                    details={"model_dir": self._source},
                ) from exc
            self._model = model

    def encode(self, texts: list[str]) -> Any:
        with self._load_lock:
            model = self._model
        if model is None:
            raise ModelLoadError(_LOAD_FAILED, "模型尚未加载，拒绝推理", retryable=True)
        try:
            return model.encode(texts, convert_to_numpy=True, show_progress_bar=False)
        except Exception as exc:  # noqa: BLE001 - inference failures degrade, never crash
            raise ModelLoadError(
                _INFERENCE_ERROR,
                f"模型推理失败：{type(exc).__name__}",
                retryable=True,
            ) from exc


class BgeM3Runtime:
    """Concrete ``ModelRuntimePort`` + inference backend for bge-m3.

    ``dim`` and ``batch_size`` are injected by the composition root from the
    registered M2 keys (``model.embedding.dim`` / ``search.semantic.embed_batch_size``);
    no policy default is duplicated here.
    """

    def __init__(
        self,
        *,
        model_id: str,
        dim: int,
        batch_size: int,
        backend: EncoderBackend | None = None,
    ) -> None:
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError("model_id 必须是非空字符串")
        if isinstance(dim, bool) or not isinstance(dim, int) or dim < 1:
            raise ValueError("dim 必须是正整数")
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
            raise ValueError("batch_size 必须是正整数")
        self._model_id = model_id
        self._dim = dim
        self._batch_size = batch_size
        self._injected_backend = backend
        self._backend: EncoderBackend | None = backend
        self._model_dir: Path | None = None
        self._loaded = False
        self._state_lock = threading.RLock()
        self._encode_lock = threading.Lock()

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def dim(self) -> int:
        return self._dim

    @property
    def batch_size(self) -> int:
        return self._batch_size

    @property
    def loaded(self) -> bool:
        with self._state_lock:
            return self._loaded

    @property
    def model_dir(self) -> Path | None:
        with self._state_lock:
            return self._model_dir

    # ------------------------------------------------------------------ loading
    def _validate_local_model(self, model_dir: Path, manifest: ModelManifest) -> Path:
        if manifest.dim != self._dim:
            raise ModelLoadError(
                _LOAD_FAILED,
                "模型清单 dim 与运行时配置不一致，拒绝加载",
                retryable=False,
                details={"manifest_dim": manifest.dim, "runtime_dim": self._dim},
            )
        if manifest.model_id != self._model_id:
            raise ModelLoadError(
                _LOAD_FAILED,
                "模型清单 model_id 与运行时配置不一致，拒绝加载",
                retryable=False,
                details={"manifest_model_id": manifest.model_id, "runtime_model_id": self._model_id},
            )
        if not manifest.files:
            raise ModelLoadError(_LOAD_FAILED, "模型清单没有可加载文件", retryable=False)
        try:
            root = Path(model_dir).resolve()
        except OSError as exc:
            raise ModelLoadError(_LOAD_FAILED, f"模型目录无法解析：{type(exc).__name__}", retryable=True) from exc
        if not root.is_dir():
            raise ModelLoadError(_LOAD_FAILED, "模型目录不存在或不是目录", retryable=True)
        for spec in manifest.files:
            target = (root / spec.relative_path).resolve()
            if not target.is_relative_to(root):
                raise ModelLoadError(
                    _LOAD_FAILED,
                    "模型清单条目越出本地模型目录，拒绝加载",
                    retryable=False,
                    details={"path": spec.relative_path},
                )
            if not target.is_file():
                raise ModelLoadError(
                    _LOAD_FAILED,
                    f"本地模型文件缺失：{spec.relative_path}",
                    retryable=True,
                    details={"path": spec.relative_path},
                )
            try:
                size = target.stat().st_size
            except OSError as exc:
                raise ModelLoadError(
                    _LOAD_FAILED,
                    f"本地模型文件无法读取：{spec.relative_path}",
                    retryable=True,
                ) from exc
            if size != spec.size:
                raise ModelLoadError(
                    _LOAD_FAILED,
                    f"本地模型文件大小与清单不一致：{spec.relative_path}",
                    retryable=True,
                    details={"path": spec.relative_path, "expected": spec.size, "actual": size},
                )
        return root

    def load(self, model_dir: Path, manifest: ModelManifest) -> None:
        root = self._validate_local_model(Path(model_dir), manifest)
        injected = self._injected_backend is not None
        with self._state_lock:
            backend = self._backend if injected else None
        try:
            if backend is None:
                backend = SentenceTransformerBackend(root)
            loader = getattr(backend, "load", None)
            if callable(loader):
                loader()
        except ModelLoadError:
            self._mark_unloaded(injected)
            raise
        except Exception as exc:  # noqa: BLE001 - never fake a successful load
            self._mark_unloaded(injected)
            raise ModelLoadError(
                _LOAD_FAILED,
                f"本地模型加载失败：{type(exc).__name__}",
                retryable=True,
            ) from exc
        with self._state_lock:
            self._backend = backend
            self._model_dir = root
            self._loaded = True

    def _mark_unloaded(self, injected: bool) -> None:
        with self._state_lock:
            self._loaded = False
            self._model_dir = None
            if not injected:
                self._backend = None

    def _loaded_backend(self) -> EncoderBackend:
        with self._state_lock:
            backend = self._backend if self._loaded else None
        if backend is None:
            raise ModelLoadError(_LOAD_FAILED, "模型尚未加载或加载失败，无法推理", retryable=True)
        return backend

    # ------------------------------------------------------------------ inference
    def probe(self) -> None:
        """Short-text inference probe: non-empty, finite, exact-dimension output."""

        try:
            vectors = self._encode([_PROBE_TEXT])
        except ModelLoadError as exc:
            raise ModelLoadError(
                _INFERENCE_ERROR,
                f"推理探针失败：{exc.message}",
                retryable=True,
            ) from exc
        except Exception as exc:  # noqa: BLE001 - probe failure is always structured
            raise ModelLoadError(
                _INFERENCE_ERROR,
                f"推理探针失败：{type(exc).__name__}",
                retryable=True,
            ) from exc
        if len(vectors) != 1:
            raise ModelLoadError(_INFERENCE_ERROR, "推理探针输出条数非法", retryable=True)

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        if isinstance(texts, (str, bytes)):
            raise ModelLoadError(_INFERENCE_ERROR, "embed_documents 入参必须是非字符串的文本序列", retryable=False)
        try:
            items = list(texts)
        except TypeError as exc:
            raise ModelLoadError(_INFERENCE_ERROR, "embed_documents 入参必须是文本序列", retryable=False) from exc
        for index, item in enumerate(items):
            if not isinstance(item, str):
                raise ModelLoadError(
                    _INFERENCE_ERROR,
                    f"embed_documents 第 {index} 项不是字符串",
                    retryable=False,
                )
        if not items:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(items), self._batch_size):
            vectors.extend(self._encode(items[start : start + self._batch_size]))
        return vectors

    def embed_query(self, text: str) -> list[float]:
        if not isinstance(text, str) or not text.strip():
            raise ModelLoadError(_INFERENCE_ERROR, "embed_query 入参必须是非空字符串", retryable=False)
        return self._encode([text])[0]

    def _encode(self, texts: list[str]) -> list[list[float]]:
        backend = self._loaded_backend()
        try:
            with self._encode_lock:
                raw = backend.encode(list(texts))
        except ModelLoadError:
            raise
        except Exception as exc:  # noqa: BLE001 - retrieval maps this to degradation
            raise ModelLoadError(
                _INFERENCE_ERROR,
                f"模型推理失败：{type(exc).__name__}",
                retryable=True,
            ) from exc
        return self._normalize_rows(raw, len(texts))

    def _normalize_rows(self, raw: Any, expected: int) -> list[list[float]]:
        if raw is None or isinstance(raw, (str, bytes)):
            raise ModelLoadError(_INFERENCE_ERROR, "模型输出不是向量矩阵", retryable=True)
        try:
            rows = list(raw)
        except TypeError as exc:
            raise ModelLoadError(_INFERENCE_ERROR, "模型输出不是可迭代向量矩阵", retryable=True) from exc
        if len(rows) != expected:
            raise ModelLoadError(
                _INFERENCE_ERROR,
                f"模型输出条数 {len(rows)} 与入参条数 {expected} 不一致",
                retryable=True,
            )
        vectors: list[list[float]] = []
        for row in rows:
            if isinstance(row, (str, bytes)):
                raise ModelLoadError(_INFERENCE_ERROR, "模型输出行格式非法", retryable=True)
            try:
                values = list(row)
            except TypeError as exc:
                raise ModelLoadError(_INFERENCE_ERROR, "模型输出行不是数值序列", retryable=True) from exc
            if len(values) != self._dim:
                raise ModelLoadError(
                    _INFERENCE_ERROR,
                    f"模型输出维度 {len(values)} 与配置 {self._dim} 不一致",
                    retryable=True,
                )
            clean: list[float] = []
            for item in values:
                if isinstance(item, (bool, str, bytes)):
                    raise ModelLoadError(_INFERENCE_ERROR, "模型输出含非数值元素", retryable=True)
                try:
                    number = float(item)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ModelLoadError(_INFERENCE_ERROR, "模型输出含非数值元素", retryable=True) from exc
                if not math.isfinite(number):
                    raise ModelLoadError(_INFERENCE_ERROR, "模型输出含非有限数值", retryable=True)
                clean.append(number)
            norm = math.sqrt(sum(value * value for value in clean))
            if not math.isfinite(norm) or norm <= 0.0:
                raise ModelLoadError(_INFERENCE_ERROR, "模型输出为零向量或范数非法", retryable=True)
            vectors.append([value / norm for value in clean])
        return vectors


__all__ = ["BgeM3Runtime", "EncoderBackend", "SentenceTransformerBackend"]
