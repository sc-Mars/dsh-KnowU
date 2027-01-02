// AUTO-GENERATED from m2_memory_policy/parameters/registry.json — DO NOT EDIT.
// Regenerate with: node scripts/generate_plugin_generated.mjs
export const PARAMETER_REGISTRY_SHA256 = "c322aea0c9b6b9b4a239d2c07ebd583f4a8d64339a5fcd7d6221305ad9ae6a77";
export const PARAMETER_DEFAULTS = Object.freeze({
  "paths.port_file": "{data_root}/engine_port",
  "paths.internal_token_file": "{data_root}/internal_token",
  "paths.selfcheck_file": "{data_root}/connect/selfcheck.json",
  "engine.port.start": 8765,
  "engine.port.end": 8790,
  "engine.cache_ttl_ms": 1000,
  "engine.connect_timeout_ms": 1000,
  "engine.retry_interval_ms": 200,
  "engine.discovery_timeout_ms": 10000,
  "engine.wake_timeout_ms": 30000,
  "engine.request_timeout_ms": 15000,
  "prompt.stable_core.max_chars": 1600,
  "prompt.feedback.retry_max": 1,
  "access.lock.timeout_ms": 5000,
  "selfcheck.rw_scene_id": "knowu-selfcheck",
  "selfcheck.step_timeout_ms": 5000,
  "chat.list.preview_items": 8,
  "inject.max_titles": 20,
  "inject.source_allow": [
    "user_direct",
    "user_confirmed"
  ],
  "inject.visible_enabled": true,
  "inject.anchor_exclusion_enabled": true,
  "inject.dedupe.window_scope": "session",
  "inject.dedupe.window_turns": 20,
  "inject.dedupe.max_seen_ids": 500,
  "inject.session_summary.enabled": true,
  "dedupe.title_normalize.nfkc": true,
  "dedupe.title_normalize.trim": true,
  "dedupe.title_normalize.collapse_whitespace": true,
  "dedupe.title_normalize.strip_trailing_punctuation": true,
  "dedupe.title_normalize.case_fold_latin": true,
  "search.result.top_k": 30,
  "feedback.exposure.window_seconds": 86400,
  "model.embedding.max_retries": 3,
  "model.embedding.retry_backoff_base_ms": 1000,
  "model.embedding.connect_timeout_ms": 10000,
  "model.embedding.read_timeout_ms": 60000,
  "model.embedding.disk_reserve_bytes": 268435456,
  "model.embedding.resume_enabled": true,
  "model.embedding.sources": [
    "https://hf-mirror.com",
    "https://modelscope.cn",
    "https://huggingface.co"
  ],
  "note_taking.enabled": true,
  "note_taking.proactivity": "balanced",
  "note_taking.trigger_mode": "implicit_and_explicit",
  "note_taking.scope": [
    "preferences",
    "rules",
    "facts",
    "decisions",
    "pitfalls",
    "task_context",
    "feedback"
  ],
  "note_taking.min_confidence": 0.6,
  "note_taking.require_source": true,
  "note_taking.max_writes_per_turn": 3,
  "note_taking.max_writes_per_session": 20,
  "note_taking.default_retention": "long_term",
  "note_taking.sensitive_capture": "deny",
  "note_taking.rule_version": 1,
  "note_taking.prompt_template_version": "note-rules-v1"
});
export const PARAMETER_SPECS = Object.freeze({
  "paths.port_file": {
    "type": "string",
    "default": "{data_root}/engine_port",
    "constraints": {},
    "overridable": true
  },
  "paths.internal_token_file": {
    "type": "string",
    "default": "{data_root}/internal_token",
    "constraints": {},
    "overridable": true
  },
  "paths.selfcheck_file": {
    "type": "string",
    "default": "{data_root}/connect/selfcheck.json",
    "constraints": {},
    "overridable": true
  },
  "engine.port.start": {
    "type": "integer",
    "default": 8765,
    "constraints": {
      "min": 1,
      "max": 65535
    },
    "overridable": true
  },
  "engine.port.end": {
    "type": "integer",
    "default": 8790,
    "constraints": {
      "min": 1,
      "max": 65535
    },
    "overridable": true
  },
  "engine.cache_ttl_ms": {
    "type": "integer",
    "default": 1000,
    "constraints": {
      "min": 0,
      "max": 60000
    },
    "overridable": true
  },
  "engine.connect_timeout_ms": {
    "type": "integer",
    "default": 1000,
    "constraints": {
      "min": 1,
      "max": 60000
    },
    "overridable": true
  },
  "engine.retry_interval_ms": {
    "type": "integer",
    "default": 200,
    "constraints": {
      "min": 1,
      "max": 60000
    },
    "overridable": true
  },
  "engine.discovery_timeout_ms": {
    "type": "integer",
    "default": 10000,
    "constraints": {
      "min": 1,
      "max": 600000
    },
    "overridable": true
  },
  "engine.wake_timeout_ms": {
    "type": "integer",
    "default": 30000,
    "constraints": {
      "min": 1,
      "max": 3600000
    },
    "overridable": true
  },
  "engine.request_timeout_ms": {
    "type": "integer",
    "default": 15000,
    "constraints": {
      "min": 1,
      "max": 600000
    },
    "overridable": true
  },
  "prompt.stable_core.max_chars": {
    "type": "integer",
    "default": 1600,
    "constraints": {
      "min": 1,
      "max": 20000
    },
    "overridable": true
  },
  "prompt.feedback.retry_max": {
    "type": "integer",
    "default": 1,
    "constraints": {
      "min": 0,
      "max": 3
    },
    "overridable": true
  },
  "access.lock.timeout_ms": {
    "type": "integer",
    "default": 5000,
    "constraints": {
      "min": 1,
      "max": 600000
    },
    "overridable": true
  },
  "selfcheck.rw_scene_id": {
    "type": "string",
    "default": "knowu-selfcheck",
    "constraints": {},
    "overridable": true
  },
  "selfcheck.step_timeout_ms": {
    "type": "integer",
    "default": 5000,
    "constraints": {
      "min": 100,
      "max": 600000
    },
    "overridable": true
  },
  "chat.list.preview_items": {
    "type": "integer",
    "default": 8,
    "constraints": {
      "min": 1,
      "max": 50
    },
    "overridable": true
  },
  "inject.max_titles": {
    "type": "integer",
    "default": 20,
    "constraints": {
      "min": 1,
      "max": 200
    },
    "overridable": true
  },
  "inject.source_allow": {
    "type": "array<enum>",
    "default": [
      "user_direct",
      "user_confirmed"
    ],
    "constraints": {
      "min_items": 1,
      "unique": true,
      "items": {
        "type": "enum",
        "enum": [
          "user_direct",
          "user_confirmed",
          "agent_inferred",
          "external_import"
        ]
      }
    },
    "overridable": true
  },
  "inject.visible_enabled": {
    "type": "boolean",
    "default": true,
    "constraints": {},
    "overridable": true
  },
  "inject.anchor_exclusion_enabled": {
    "type": "boolean",
    "default": true,
    "constraints": {},
    "overridable": true
  },
  "inject.dedupe.window_scope": {
    "type": "enum",
    "default": "session",
    "constraints": {
      "enum": [
        "session",
        "turns"
      ]
    },
    "overridable": true
  },
  "inject.dedupe.window_turns": {
    "type": "integer",
    "default": 20,
    "constraints": {
      "min": 1,
      "max": 200
    },
    "overridable": true
  },
  "inject.dedupe.max_seen_ids": {
    "type": "integer",
    "default": 500,
    "constraints": {
      "min": 1,
      "max": 10000
    },
    "overridable": true
  },
  "inject.session_summary.enabled": {
    "type": "boolean",
    "default": true,
    "constraints": {},
    "overridable": true
  },
  "dedupe.title_normalize.nfkc": {
    "type": "boolean",
    "default": true,
    "constraints": {},
    "overridable": true
  },
  "dedupe.title_normalize.trim": {
    "type": "boolean",
    "default": true,
    "constraints": {},
    "overridable": true
  },
  "dedupe.title_normalize.collapse_whitespace": {
    "type": "boolean",
    "default": true,
    "constraints": {},
    "overridable": true
  },
  "dedupe.title_normalize.strip_trailing_punctuation": {
    "type": "boolean",
    "default": true,
    "constraints": {},
    "overridable": true
  },
  "dedupe.title_normalize.case_fold_latin": {
    "type": "boolean",
    "default": true,
    "constraints": {},
    "overridable": true
  },
  "search.result.top_k": {
    "type": "integer",
    "default": 30,
    "constraints": {
      "min": 1,
      "max": 500
    },
    "overridable": true
  },
  "feedback.exposure.window_seconds": {
    "type": "integer",
    "default": 86400,
    "constraints": {
      "min": 1,
      "max": 2592000
    },
    "overridable": true
  },
  "model.embedding.max_retries": {
    "type": "integer",
    "default": 3,
    "constraints": {
      "min": 0,
      "max": 10
    },
    "overridable": true
  },
  "model.embedding.retry_backoff_base_ms": {
    "type": "integer",
    "default": 1000,
    "constraints": {
      "min": 10,
      "max": 600000
    },
    "overridable": true
  },
  "model.embedding.connect_timeout_ms": {
    "type": "integer",
    "default": 10000,
    "constraints": {
      "min": 100,
      "max": 600000
    },
    "overridable": true
  },
  "model.embedding.read_timeout_ms": {
    "type": "integer",
    "default": 60000,
    "constraints": {
      "min": 100,
      "max": 3600000
    },
    "overridable": true
  },
  "model.embedding.disk_reserve_bytes": {
    "type": "integer",
    "default": 268435456,
    "constraints": {
      "min": 0,
      "max": 107374182400
    },
    "overridable": true
  },
  "model.embedding.resume_enabled": {
    "type": "boolean",
    "default": true,
    "constraints": {},
    "overridable": true
  },
  "model.embedding.sources": {
    "type": "array<string>",
    "default": [
      "https://hf-mirror.com",
      "https://modelscope.cn",
      "https://huggingface.co"
    ],
    "constraints": {
      "items": {
        "type": "string",
        "format": "https_uri"
      }
    },
    "overridable": true
  },
  "note_taking.enabled": {
    "type": "boolean",
    "default": true,
    "constraints": {},
    "overridable": true
  },
  "note_taking.proactivity": {
    "type": "enum",
    "default": "balanced",
    "constraints": {
      "enum": [
        "low",
        "balanced",
        "high"
      ]
    },
    "overridable": true
  },
  "note_taking.trigger_mode": {
    "type": "enum",
    "default": "implicit_and_explicit",
    "constraints": {
      "enum": [
        "explicit_only",
        "implicit_and_explicit"
      ]
    },
    "overridable": true
  },
  "note_taking.scope": {
    "type": "array<enum>",
    "default": [
      "preferences",
      "rules",
      "facts",
      "decisions",
      "pitfalls",
      "task_context",
      "feedback"
    ],
    "constraints": {
      "min_items": 1,
      "max_items": 7,
      "unique": true,
      "items": {
        "type": "enum",
        "enum": [
          "preferences",
          "rules",
          "facts",
          "decisions",
          "pitfalls",
          "task_context",
          "feedback"
        ]
      }
    },
    "overridable": true
  },
  "note_taking.min_confidence": {
    "type": "number",
    "default": 0.6,
    "constraints": {
      "min": 0,
      "max": 1
    },
    "overridable": true
  },
  "note_taking.require_source": {
    "type": "boolean",
    "default": true,
    "constraints": {},
    "overridable": true
  },
  "note_taking.max_writes_per_turn": {
    "type": "integer",
    "default": 3,
    "constraints": {
      "min": 1,
      "max": 100
    },
    "overridable": true
  },
  "note_taking.max_writes_per_session": {
    "type": "integer",
    "default": 20,
    "constraints": {
      "min": 1,
      "max": 500
    },
    "overridable": true
  },
  "note_taking.default_retention": {
    "type": "enum",
    "default": "long_term",
    "constraints": {
      "enum": [
        "long_term",
        "session"
      ]
    },
    "overridable": true
  },
  "note_taking.sensitive_capture": {
    "type": "enum",
    "default": "deny",
    "constraints": {
      "enum": [
        "deny"
      ]
    },
    "overridable": true
  },
  "note_taking.rule_version": {
    "type": "integer",
    "default": 1,
    "constraints": {
      "min": 1,
      "max": 1000000
    },
    "overridable": true
  },
  "note_taking.prompt_template_version": {
    "type": "string",
    "default": "note-rules-v1",
    "constraints": {},
    "overridable": true
  }
});
// Registry-wide override allowlist: key -> overridable (engine-only keys are passed through unvalidated).
export const PARAMETER_REGISTERED = Object.freeze({
  "access.lock.timeout_ms": true,
  "chat.list.preview_items": true,
  "dedupe.body_similarity_merge_threshold": true,
  "dedupe.cross_scene_hint": true,
  "dedupe.max_candidates": true,
  "dedupe.similarity_threshold": true,
  "dedupe.title_normalize.case_fold_latin": true,
  "dedupe.title_normalize.collapse_whitespace": true,
  "dedupe.title_normalize.nfkc": true,
  "dedupe.title_normalize.strip_trailing_punctuation": true,
  "dedupe.title_normalize.trim": true,
  "edge.channel_cap.a": true,
  "edge.channel_cap.p": true,
  "edge.channel_cap.u": true,
  "edge.channel_step.a": true,
  "edge.channel_step.p": true,
  "edge.channel_step.u": true,
  "edge.create_link.enabled": true,
  "edge.edge_floor": true,
  "edge.existence_threshold": true,
  "edge.silent_zero_threshold": true,
  "edge.snapshot.replay_tolerance": true,
  "edge.structural.down_weight": true,
  "edge.structural.up_weight": true,
  "edge.w_cap": true,
  "edge.w_cap_ratio": true,
  "engine.bind_host": false,
  "engine.cache_ttl_ms": true,
  "engine.connect_timeout_ms": true,
  "engine.discovery_timeout_ms": true,
  "engine.heartbeat.failure_threshold": false,
  "engine.heartbeat.interval_ms": false,
  "engine.model.warmup_timeout_ms": true,
  "engine.port.end": true,
  "engine.port.start": true,
  "engine.reconnect.backoff_ms": false,
  "engine.reconnect.max_attempts": false,
  "engine.request_timeout_ms": true,
  "engine.restart.backoff_ms": false,
  "engine.restart.max_in_window": false,
  "engine.restart.window_seconds": false,
  "engine.retry_interval_ms": true,
  "engine.wake_timeout_ms": true,
  "feedback.exposure.max_ids": true,
  "feedback.exposure.window_seconds": true,
  "feedback.idempotency_window_seconds": true,
  "feedback.max_ids_per_request": true,
  "feedback.rate_limit.max_requests": true,
  "feedback.rate_limit.window_seconds": true,
  "gate.fail_open.enabled": true,
  "gate.pre_write.exact_duplicate.level": true,
  "gate.pre_write.near_title.level": true,
  "gate.pre_write.same_title.level": true,
  "gate.quality.body_equals_title.level": true,
  "gate.quality.body_placeholder.level": true,
  "gate.quality.body_too_short.level": true,
  "gate.write.granularity.level": true,
  "gate.write.title_specific.level": true,
  "inject.anchor_exclusion_enabled": true,
  "inject.dedupe.max_seen_ids": true,
  "inject.dedupe.window_scope": true,
  "inject.dedupe.window_turns": true,
  "inject.max_titles": true,
  "inject.session_summary.enabled": true,
  "inject.source_allow": true,
  "inject.visible_enabled": true,
  "mcp.tools.memory_feedback.enabled": true,
  "mcp.tools.unwired.enabled": true,
  "model.embedding.circuit.cooldown_ms": true,
  "model.embedding.circuit.failure_threshold": true,
  "model.embedding.connect_timeout_ms": true,
  "model.embedding.dim": true,
  "model.embedding.disk_reserve_bytes": true,
  "model.embedding.manifest_file": true,
  "model.embedding.max_retries": true,
  "model.embedding.model_id": true,
  "model.embedding.precision": true,
  "model.embedding.probe_interval_ms": true,
  "model.embedding.read_timeout_ms": true,
  "model.embedding.resume_enabled": true,
  "model.embedding.retry_backoff_base_ms": true,
  "model.embedding.retry_backoff_max_ms": true,
  "model.embedding.revision": true,
  "model.embedding.sources": true,
  "node.body.max_chars": true,
  "node.reference_text.max_chars": true,
  "node.scope.max_chars": true,
  "node.title.max_chars": true,
  "note_taking.default_retention": true,
  "note_taking.enabled": true,
  "note_taking.max_writes_per_session": true,
  "note_taking.max_writes_per_turn": true,
  "note_taking.min_confidence": true,
  "note_taking.proactivity": true,
  "note_taking.prompt_template_version": true,
  "note_taking.require_source": true,
  "note_taking.rule_version": true,
  "note_taking.scope": true,
  "note_taking.sensitive_capture": true,
  "note_taking.trigger_mode": true,
  "paths.internal_token_file": true,
  "paths.port_file": true,
  "paths.selfcheck_file": true,
  "prompt.feedback.retry_max": true,
  "prompt.stable_core.max_chars": true,
  "reference.index.rebuild_batch_size": true,
  "reference.readback.host_timeout_ms": true,
  "reference.readback.verify_host": true,
  "reference.slice.max_chars": true,
  "reference.slice.prefer_natural_boundary": true,
  "scene.cross_scene_weight_factor": true,
  "search.action.window_seconds": true,
  "search.candidate.top_k": true,
  "search.feedback.counter_query_enabled": true,
  "search.feedback.hint_max_pending": true,
  "search.feedback.pending_window_seconds": true,
  "search.fusion.keyword_weight": true,
  "search.fusion.semantic_weight": true,
  "search.result.max_top_k": true,
  "search.result.top_k": true,
  "search.semantic.backfill_batch_size": true,
  "search.semantic.embed_batch_size": true,
  "search.semantic.enabled": true,
  "search.semantic.min_similarity": true,
  "search.semantic.query_timeout_ms": true,
  "search.snippet.head_chars": true,
  "search.snippet.tail_chars": true,
  "selfcheck.handshake": true,
  "selfcheck.hard_fail": true,
  "selfcheck.probe_query": true,
  "selfcheck.probe_scene_id": true,
  "selfcheck.probe_top_k": true,
  "selfcheck.rw_scene_id": true,
  "selfcheck.step_timeout_ms": true,
  "storage.busy_timeout_ms": true,
  "storage.log.segment_max_bytes": true,
  "storage.migration.batch_rows": true,
  "storage.snapshot.rebuild_batch_events": true,
  "storage.tx_batch_max": true,
  "storage.wal_autocheckpoint_pages": true,
  "storage.write_queue_max": true,
  "update.keep_previous_body": true,
  "write.granularity.max_units": true,
  "write.granularity.min_unit_chars": true,
  "write.granularity.sentence_delimiters": true,
  "write.low_quality.min_body_chars": true,
  "write.low_quality.placeholder_bodies": true,
  "write.title.generic_titles": true,
  "write.title.min_chars": true,
  "feedback.tier.t1.magnitude": true,
  "feedback.tier.t2.magnitude": true,
  "feedback.tier.t3.magnitude": true,
  "feedback.tier.t4.magnitude": true,
  "feedback.max_edges_per_update": true,
  "feedback.attribution.path_decay": true,
  "feedback.attribution.max_hops": true,
  "evo_enabled": true,
  "edge.evo_consecutive_n": true,
  "edge.evo_weaken_step": true,
  "edge.history_u_cap": true,
  "edge.structural.auto_maintain_enabled": true,
  "search.keyword.enabled": true,
  "search.keyword.timeout_ms": true,
  "search.fusion.time_weight": true,
  "search.fusion.structural_weight": true,
  "search.time.enabled": true,
  "search.time.window_days": true,
  "search.time.decay_per_day": true,
  "search.structural.enabled": true,
  "search.structural.max_depth": true,
  "search.structural.max_display_paths": true,
  "search.related.enabled": true,
  "search.related.restart_alpha": true,
  "search.related.max_iters": true,
  "search.related.epsilon": true,
  "search.related.fanout": true,
  "search.related.lambda": true,
  "search.related.mu": true,
  "search.related.diversity_weight": true,
  "search.related.validity_weight": true,
  "search.related.max_nodes": true,
  "search.assoc.budget_ms": true,
  "search.assoc.damping_budget_ms": true,
  "search.assoc.a_budget_ms": true,
  "search.candidate.threshold": true,
  "search.candidate.cap": true,
  "search.explore.enabled": true,
  "search.explore.quota_ratio": true,
  "search.explore.budget_ms": true,
  "search.query_opt.enabled": true,
  "search.query_opt.observe": true,
  "search.query_opt.extract_enabled": true,
  "search.query_opt.max_rewrites": true,
  "search.query_opt.max_terms": true,
  "search.query_opt.per_term_top_k": true,
  "search.query_opt.task_fields": true,
  "search.rrf.k": true,
  "supersede_search.enabled": true,
  "supersede_search.max_hops": true,
  "scene.route.enabled": true,
  "scene.route.max_fused_scenes": true,
  "scene.route.current_session_weight": true,
  "scene.route.cross_scene_enabled": true,
  "retrieval.writeback_terms_enabled": true,
  "retrieval.writeback_terms_first_round_enabled": true,
  "term_extract.max_terms_per_query": true,
  "term_extract.normalize.traditional_simplified": true,
  "concept.promote_enabled": true,
  "concept.promote_min_refs": true,
  "concept.promote_edge_type": true,
  "capture.log_layer": true,
  "candidate.queue_max": true,
  "candidate.expire_warn_days": true,
  "candidate.batch_confirm_max": true,
  "candidate.batch_submit_max": true,
  "consolidate.enabled": true,
  "consolidate.on_exit_enabled": true,
  "consolidate.batch_size": true,
  "consolidate.max_extract": true,
  "consolidate.max_concurrency": true,
  "consolidate.timeout_ms": true,
  "consolidate.dedupe_window_seconds": true,
  "anchor.max_per_session": true,
  "anchor.max_per_ide": true,
  "anchor.max_per_global": true,
  "anchor.create_rate_per_day": true,
  "anchor.overflow_policy": true,
  "anchor.host_auto_create_enabled": true,
  "dup_check.patrol_enabled": true,
  "dup_check.patrol_interval_days": true,
  "dup_check.report_dir": true,
  "dup_check.review_sample_groups": true,
  "dup_check.review_agreement_threshold": true,
  "maintenance.batch_max_nodes": true,
  "inject.hierarchy.enabled": true,
  "inject.hierarchy.max_items": true,
  "inject.hierarchy.max_members": true,
  "inject.hierarchy.max_levels": true
});
