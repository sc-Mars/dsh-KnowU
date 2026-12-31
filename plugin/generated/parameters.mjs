// AUTO-GENERATED from m2_memory_policy/parameters/registry.json — DO NOT EDIT.
// Regenerate with: node scripts/generate_plugin_generated.mjs
export const PARAMETER_REGISTRY_SHA256 = "2ac8fcb165f4ffbdee26fc806790b589d5d8ebe6a5ebcc00f0b461d35c445eea";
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
    "overridable": false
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
