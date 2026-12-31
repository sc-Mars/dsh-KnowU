"""Build the injected RetrievalSettings from the single authoritative M2 source."""

from __future__ import annotations

from m1_memory_core.retrieval import RetrievalSettings

from ..parameters import ParameterStore


def load_retrieval_settings(parameters: ParameterStore) -> RetrievalSettings:
    """Read every V1 retrieval/reference policy value by its registered M2 key."""

    return RetrievalSettings(
        semantic_enabled=parameters.get_bool("search.semantic.enabled"),
        result_top_k=parameters.get_int("search.result.top_k"),
        max_result_top_k=parameters.get_int("search.result.max_top_k"),
        candidate_top_k=parameters.get_int("search.candidate.top_k"),
        keyword_weight=float(parameters.get("search.fusion.keyword_weight")),
        semantic_weight=float(parameters.get("search.fusion.semantic_weight")),
        min_similarity=float(parameters.get("search.semantic.min_similarity")),
        query_timeout_ms=parameters.get_int("search.semantic.query_timeout_ms"),
        embed_batch_size=parameters.get_int("search.semantic.embed_batch_size"),
        backfill_batch_size=parameters.get_int("search.semantic.backfill_batch_size"),
        snippet_head_chars=parameters.get_int("search.snippet.head_chars"),
        snippet_tail_chars=parameters.get_int("search.snippet.tail_chars"),
        action_window_seconds=parameters.get_int("search.action.window_seconds"),
        pending_window_seconds=parameters.get_int("search.feedback.pending_window_seconds"),
        hint_max_pending=parameters.get_int("search.feedback.hint_max_pending"),
        counter_query_enabled=parameters.get_bool("search.feedback.counter_query_enabled"),
        reference_slice_max_chars=parameters.get_int("reference.slice.max_chars"),
        prefer_natural_boundary=parameters.get_bool("reference.slice.prefer_natural_boundary"),
        verify_host=parameters.get_bool("reference.readback.verify_host"),
        host_timeout_ms=parameters.get_int("reference.readback.host_timeout_ms"),
        rebuild_batch_size=parameters.get_int("reference.index.rebuild_batch_size"),
        anchor_exclusion_enabled=parameters.get_bool("inject.anchor_exclusion_enabled"),
        model_id=parameters.get_str("model.embedding.model_id"),
        model_revision=parameters.get_str("model.embedding.revision"),
        model_precision=parameters.get_str("model.embedding.precision"),
        model_dim=parameters.get_int("model.embedding.dim"),
        model_manifest_file=parameters.get_str("model.embedding.manifest_file"),
        embedding_failure_threshold=parameters.get_int(
            "model.embedding.circuit.failure_threshold"
        ),
        embedding_cooldown_ms=parameters.get_int("model.embedding.circuit.cooldown_ms"),
        embedding_probe_interval_ms=parameters.get_int("model.embedding.probe_interval_ms"),
        embedding_batch_timeout_ms=parameters.get_int("model.embedding.read_timeout_ms"),
        exposure_window_seconds=parameters.get_int("feedback.exposure.window_seconds"),
        exposure_max_ids=parameters.get_int("feedback.exposure.max_ids"),
        feedback_idempotency_window_seconds=parameters.get_int(
            "feedback.idempotency_window_seconds"
        ),
        feedback_rate_limit_max_requests=parameters.get_int(
            "feedback.rate_limit.max_requests"
        ),
        feedback_rate_limit_window_seconds=parameters.get_int(
            "feedback.rate_limit.window_seconds"
        ),
        feedback_max_ids_per_request=parameters.get_int(
            "feedback.max_ids_per_request"
        ),
        cross_scene_weight_factor=None,
    )
