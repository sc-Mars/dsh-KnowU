// DSH per-step dynamic memory-title injection (append-only suffix, never the stable core).
// Candidate retrieval goes through the engine's unified query pipeline so the
// resulting query_id is already registered in the M4 exposure registry; the
// injected block carries that query_id as its rcpt so memory_feedback over the
// MCP proxy (same server session id) can attribute the exposure.
//
// Selection mirrors m2_memory_policy.injection.selection.select_injection_with_details:
//   anchor exclusion -> source gate -> preserve upstream retrieval order (already
//   stably tiered substantive-first; never re-sorted by score) -> top n budget
//   -> batch/session title+id dedupe (no backfill) -> render identity line + block.
import { callInternalRetrievalQuery } from "./engine-client.mjs";
import { hostIdentityFromProfileDir } from "./host-identity.mjs";
import { normalizeWorkspacePath } from "./paths.mjs";

export const DRILL_HINT = "按 id 显式取详情（钻取）";
const TRAILING_PUNCTUATION = /[。．.!！?？;；,，、:：…]+$/u;

export function normalizeTitle(raw, flags = {}) {
  const opts = {
    nfkc: flags.nfkc !== false,
    trim: flags.trim !== false,
    collapseWhitespace: flags.collapse_whitespace !== false,
    stripTrailingPunctuation: flags.strip_trailing_punctuation !== false,
    caseFoldLatin: flags.case_fold_latin !== false,
  };
  let text = String(raw ?? "");
  if (opts.nfkc) text = text.normalize("NFKC");
  if (opts.trim) text = text.trim();
  if (opts.collapseWhitespace) text = text.replace(/\s+/g, " ").trim();
  if (opts.stripTrailingPunctuation) text = text.replace(TRAILING_PUNCTUATION, "");
  if (opts.caseFoldLatin) text = text.replace(/[A-Z]/g, (char) => char.toLowerCase());
  return text;
}

export function shortId(nodeId) {
  return String(nodeId).replace(/^node:/, "");
}

export function renderInjectionBlock({ identityLine = null, entries, rcpt }) {
  const lines = entries.map((entry) => `${entry.id}｜${entry.title}｜${entry.source_category}`);
  lines.push(`${DRILL_HINT}｜rcpt: ${rcpt}`);
  return [...(identityLine ? [identityLine] : []), ...lines].join("\n");
}

export function formatSessionSummary({ injected = 0, sourceSkipped = 0, dedupeSkipped = 0 } = {}) {
  const safe = (value) => {
    const number = Number(value);
    return Number.isFinite(number) && number > 0 ? Math.floor(number) : 0;
  };
  return `记忆注入统计：注入标题 ${safe(injected)} 条｜来源门控跳过 ${safe(sourceSkipped)} 条｜去重跳过 ${safe(dedupeSkipped)} 条`;
}

function scoreOf(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : 0;
}

// Pure seven-step-equivalent selection (INJ-02..06 / INJ-11):
// anchor exclusion -> source gate -> preserve upstream order (no score re-sort)
// -> top n -> dedupe over the top n only (no backfill).  Upstream retrieval
// already applies the stable content-tier order (KU-PRD-C-6030); re-sorting
// here by (-score, node_id) would promote a higher-scoring term_shell ahead of
// a substantive card.
export function selectInjectable(matches, policy, sessionState, turn) {
  const allow = new Set(policy.sourceAllow || []);
  const maxTitles = Number.isInteger(policy.maxTitles) && policy.maxTitles > 0 ? policy.maxTitles : 0;
  const windowTurns = Number.isInteger(policy.dedupeWindowTurns) ? policy.dedupeWindowTurns : 0;
  const scope = policy.dedupeWindowScope === "turns" ? "turns" : "session";
  const titleFlags = policy.titleNormalize || {};
  const priorIds = sessionState?.ids instanceof Map ? sessionState.ids : new Map();
  const priorTitles = sessionState?.titles instanceof Map ? sessionState.titles : new Map();
  const drilled = sessionState?.drilled instanceof Map || sessionState?.drilled instanceof Set ? sessionState.drilled : new Set();
  const withinWindow = (priorTurn) => {
    if (priorTurn === undefined || priorTurn === null) return false;
    if (scope === "session") return true;
    return windowTurns > 0 && (Number(turn) - Number(priorTurn)) < windowTurns;
  };
  const pool = [];
  let candidates = 0;
  let sourceFiltered = 0;
  for (const match of matches || []) {
    const nodeId = match?.node_id || match?.card_id;
    if (typeof nodeId !== "string" || !nodeId) continue;
    const title = String(match.title ?? "");
    if (!title.trim()) continue;
    candidates += 1;
    if (policy.anchorExclusion && nodeId.startsWith("anchor:")) continue;
    const category = match.source_category;
    if (typeof category !== "string" || !allow.has(category)) {
      sourceFiltered += 1;
      continue;
    }
    pool.push({ node_id: nodeId, title, source_category: category, score: scoreOf(match.score) });
  }
  // Keep the upstream result order: filtering above never reorders the pool.
  const top = maxTitles > 0 ? pool.slice(0, maxTitles) : [];
  const truncated = pool.length - top.length;
  const seenIds = new Set();
  const seenTitles = new Set();
  const selected = [];
  let deduped = 0;
  for (const candidate of top) {
    const normalized = normalizeTitle(candidate.title, titleFlags);
    const duplicate = seenIds.has(candidate.node_id)
      || seenTitles.has(normalized)
      || drilled.has(candidate.node_id)
      || withinWindow(priorIds.get(candidate.node_id))
      || withinWindow(priorTitles.get(normalized));
    if (duplicate) {
      deduped += 1;
      continue;
    }
    seenIds.add(candidate.node_id);
    seenTitles.add(normalized);
    selected.push({
      node_id: candidate.node_id,
      id: shortId(candidate.node_id),
      title: candidate.title,
      source_category: candidate.source_category,
      score: candidate.score,
    });
  }
  return {
    selected,
    sourceFiltered,
    deduped,
    truncated,
    stats: {
      candidates,
      source_filtered: sourceFiltered,
      truncated_by_budget: truncated,
      deduped,
      injected: selected.length,
    },
  };
}

export function recordInjected(sessionState, selected, turn, maxSeenIds = 500, titleFlags = {}) {
  for (const entry of selected) {
    const normalized = normalizeTitle(entry.title, titleFlags);
    if (sessionState.ids.has(entry.node_id)) sessionState.ids.delete(entry.node_id);
    sessionState.ids.set(entry.node_id, Number(turn));
    if (sessionState.titles.has(normalized)) sessionState.titles.delete(normalized);
    sessionState.titles.set(normalized, Number(turn));
  }
  const limit = Number.isInteger(maxSeenIds) && maxSeenIds > 0 ? maxSeenIds : 0;
  if (limit > 0) {
    while (sessionState.ids.size > limit) sessionState.ids.delete(sessionState.ids.keys().next().value);
    while (sessionState.titles.size > limit) sessionState.titles.delete(sessionState.titles.keys().next().value);
  }
}

export function policyFromParams(params) {
  return {
    maxTitles: params.get("inject.max_titles"),
    sourceAllow: params.get("inject.source_allow"),
    visibleEnabled: params.get("inject.visible_enabled"),
    sessionSummaryEnabled: params.get("inject.session_summary.enabled"),
    anchorExclusion: params.get("inject.anchor_exclusion_enabled"),
    dedupeWindowScope: params.get("inject.dedupe.window_scope"),
    dedupeWindowTurns: params.get("inject.dedupe.window_turns"),
    maxSeenIds: params.get("inject.dedupe.max_seen_ids"),
    resultTopK: params.get("search.result.top_k"),
    titleNormalize: {
      nfkc: params.get("dedupe.title_normalize.nfkc"),
      trim: params.get("dedupe.title_normalize.trim"),
      collapse_whitespace: params.get("dedupe.title_normalize.collapse_whitespace"),
      strip_trailing_punctuation: params.get("dedupe.title_normalize.strip_trailing_punctuation"),
      case_fold_latin: params.get("dedupe.title_normalize.case_fold_latin"),
    },
  };
}

function createSessionRecord() {
  return { ids: new Map(), titles: new Map(), counts: { injected: 0, sourceSkipped: 0, dedupeSkipped: 0 } };
}

export function createInjectionController({ paths, params, dependencies = {} }) {
  const sessions = new Map();
  const internalQuery = dependencies.callInternalRetrievalQuery || callInternalRetrievalQuery;
  const writeJson = dependencies.atomicWriteJson;
  // Trusted host identity: only from the DSH profile directory, computed once
  // for this plugin instance. Missing / temp / unresolvable -> no host fields.
  const hostIdentity = hostIdentityFromProfileDir(paths?.profileDir);

  function sessionRecord(sessionId) {
    if (!sessions.has(sessionId)) sessions.set(sessionId, createSessionRecord());
    return sessions.get(sessionId);
  }

  async function injectForStep({ sessionId, workspacePath, seed, turn, deferCommit = false }) {
    const policy = policyFromParams(params);
    if (!seed || !String(seed).trim()) return null;
    const normalizedWorkspace = normalizeWorkspacePath(workspacePath);
    if (!normalizedWorkspace) return null;
    const caller = {
      agentId: String(sessionId),
      sessionId: String(sessionId),
      workspaceRoots: [String(workspacePath)],
      currentWorkspace: String(workspacePath),
      ...(hostIdentity ? { hostKind: hostIdentity.hostKind, hostInstance: hostIdentity.hostInstance } : {}),
    };
    const state = sessionRecord(sessionId);
    let envelope;
    try {
      // Query with the retrieval result top_k default (search.result.top_k), not max_titles: source gating must happen
      // before the n budget so disallowed high-ranked candidates can never occupy the n slots.
      envelope = await internalQuery({
        paths,
        params,
        sessionId: String(sessionId),
        caller,
        body: { query: String(seed).slice(0, 2000), top_k: policy.resultTopK },
      });
    } catch (error) {
      const code = String(error?.code || "");
      if (code.startsWith("E_SCENE_")) return null;
      if (!policy.visibleEnabled) return null; // hidden mode: summary must never fail a model step
      throw error;
    }
    const sceneId = typeof envelope?.scene_id === "string" ? envelope.scene_id : null;
    if (sceneId) {
      try {
        const mapping = {
          workspace_scenes: { [normalizedWorkspace]: sceneId },
          scenes: [sceneId],
        };
        if (writeJson) writeJson(paths.workspaceScenesFile, mapping);
      } catch { /* diagnostics best effort */ }
    }
    const matches = Array.isArray(envelope?.matches) ? envelope.matches : [];
    const selection = selectInjectable(matches, policy, state, turn);
    const commitCounts = () => {
      state.counts.sourceSkipped += selection.sourceFiltered;
      state.counts.dedupeSkipped += selection.deduped;
    };
    if (!policy.visibleEnabled) {
      // Hidden mode only feeds the end-of-session summary; there is no visible
      // injection whose dedupe state could leak into a later turn.
      commitCounts();
      return null;
    }
    const rcpt = envelope?.query_id;
    if (!rcpt || selection.selected.length === 0) {
      if (!deferCommit) commitCounts();
      return null;
    }
    const selected = selection.selected;
    // Session dedupe + counters are the "this step really showed these titles"
    // commit. With deferCommit the caller invokes commit() only after it has
    // accepted the result inside its wait/abort budget; a late response that
    // timed out or was cancelled must never suppress titles in later turns.
    const commit = () => {
      commitCounts();
      recordInjected(state, selected, turn, policy.maxSeenIds, policy.titleNormalize);
      state.counts.injected += selected.length;
    };
    if (!deferCommit) commit();
    const blockText = renderInjectionBlock({ entries: selected, rcpt });
    const binding = normalizedWorkspace;
    const identityLine = binding ? `当前定位：${binding}` : null;
    const text = identityLine ? `${identityLine}\n${blockText}` : blockText;
    return {
      text,
      rcpt,
      scene_id: sceneId,
      query_id: envelope.query_id,
      count: selected.length,
      entries: selected,
      identity_line: identityLine,
      source_filtered: selection.sourceFiltered,
      deduped: selection.deduped,
      truncated_by_budget: selection.truncated,
      retrieval: envelope.retrieval ?? null,
      ...(deferCommit ? { commit } : {}),
    };
  }

  // INJ-10: visible=false + session_summary.enabled=true -> exactly one cumulative summary line
  // at session end (mirrors m2 InjectionService.finish_session). visible=true / summary=false -> null.
  function finishSession(sessionId, { consume = false } = {}) {
    const policy = policyFromParams(params);
    if (policy.visibleEnabled) return null;
    if (!policy.sessionSummaryEnabled) return null;
    const state = sessions.get(sessionId);
    const counts = state ? state.counts : { injected: 0, sourceSkipped: 0, dedupeSkipped: 0 };
    const line = formatSessionSummary(counts);
    if (consume) sessions.delete(sessionId);
    return line;
  }

  function sessionCounts(sessionId) {
    const state = sessions.get(sessionId);
    return state ? { ...state.counts } : { injected: 0, sourceSkipped: 0, dedupeSkipped: 0 };
  }

  return { injectForStep, finishSession, sessionCounts };
}
