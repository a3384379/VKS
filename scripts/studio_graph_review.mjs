// Supply an authenticated MCP callTool(name, arguments) and a synchronous
// selector. Keep the returned business data in the caller's private session.
export async function readStudioGraphReview(callTool, options) {
  return review(callTool, options);
}

// Opt in per authenticated client. Keep at most one verified response in
// memory, never a permission or a decision to skip a read. A failed call,
// clear() or a newer invocation prevents an older call from refilling it.
export function createStudioGraphReviewer(callTool) {
  let saved, generation = 0;
  return {
    clear() {
      generation++;
      saved = undefined;
    },
    read(options) {
      const previous = saved, started = ++generation;
      saved = undefined;
      return review(callTool, options, previous, value => {
        if (started === generation) saved = value;
      });
    },
  };
}

async function review(callTool, { projectId, select, targets, reviewIndex = false, structuredOnly = false, checkpoint }, previous, retain) {
  async function read(name, args) {
    const result = await callTool(name, args);
    if (args.structured_only && !result.structuredContent) throw new Error("Studio 未返回结构化复核结果");
    const payload = result.structuredContent ?? JSON.parse(result.content[0].text);
    if (result.isError || !payload?.data) throw new Error(`Studio 读取失败 ${name}`);
    return payload;
  }

  const project = { project_id: projectId };
  // Pinned targets must never fall through to opening a workspace.
  if (targets !== undefined && (!checkpoint || !targets || select !== undefined)) {
    throw new Error("指定题号复核需要断点，不能同时使用选题函数");
  }
  // Opening an unknown workspace may adopt materials or create a draft.
  // A checkpoint pins a strictly read-only path, even on errors or stale input.
  if (checkpoint !== undefined && (!checkpoint || !projectId || checkpoint.project_id !== projectId ||
      typeof checkpoint.analysis_set_id !== "string" || !checkpoint.analysis_set_id.trim() ||
      !Number.isSafeInteger(checkpoint.selection_version) || checkpoint.selection_version < 0)) {
    throw new Error("复核断点缺少工作区或选择版本，或项目不匹配");
  }
  const expected = checkpoint ?? (await read("open_workspace", project)).data;
  const scope = { ...project, analysis_set_id: expected.analysis_set_id };
  const version = expected.selection_version;
  if (!scope.analysis_set_id) throw new Error("未取得工作区");
  const overview = (digest, batch) => read("list_business_graphs", {
    ...scope, ...(reviewIndex ? { view: "review" } : {}), ...(digest ? { if_graph_digest: digest } : {}),
    ...(batch ? { review_batch: batch } : {}),
    ...(batch && structuredOnly ? { structured_only: true } : {}),
  });
  const key = JSON.stringify([projectId, scope.analysis_set_id, version, reviewIndex]);
  const prior = previous?.key === key ? previous : undefined;
  const changed = () => new Error("复核期间工作区或判断发生变化，请重新读取");
  function unchanged({ data, meta }, digest, sequence) {
    if (!Object.hasOwn(data, "unchanged")) return false;
    if (!digest || data.unchanged !== true || data.analysis_set_id !== scope.analysis_set_id ||
        data.graph_read_digest !== digest || meta?.graph_read_digest !== digest ||
        meta.graph_read_sequence !== sequence || Object.keys(data).length !== 3) throw changed();
    return true;
  }
  function batchOf({ gaps, authoringGraphKey }) {
    if (!Array.isArray(gaps) || !gaps.length || gaps.length > 8) return;
    const items = gaps.map(({ graph_key, gap_id }) => ({ graph_key, gap_id }));
    if (items.some(g => !g.graph_key || !g.gap_id) ||
        new Set(items.map(g => JSON.stringify(g))).size !== items.length) return;
    return { selection_version: version, gaps: items,
      ...(authoringGraphKey ? { authoring_graph_key: authoringGraphKey } : {}) };
  }
  const pinned = targets && batchOf(targets);
  if (targets && !pinned) throw new Error("复核需要 1 至 8 个不同的题号");
  const [directory, reply] = await Promise.all([
    pinned ? undefined : read("list_workspace_documents", { ...scope, limit: 30 }),
    overview(prior?.digest, pinned),
  ]);
  const documents = pinned ? reply.review_batch?.documents : directory.data;
  const reuse = unchanged(reply, prior?.digest, prior?.sequence);
  const first = reuse ? { ...reply, data: JSON.parse(prior.raw) } : reply;
  if (documents?.analysis_set_id !== scope.analysis_set_id ||
      documents.selection_version !== version ||
      first.data.analysis_set_id !== scope.analysis_set_id || !Array.isArray(first.data.modules) ||
      !Number.isSafeInteger(first.meta?.graph_read_sequence) || first.meta.graph_read_sequence < 0 ||
      (reviewIndex ? first.data.view !== "review" : first.data.view !== undefined)) throw changed();
  const workspace = checkpoint ? {
    analysis_set_id: scope.analysis_set_id, selection_version: version, editable: documents.editable,
  } : expected;

  const snapshot = ({ data, meta }) => JSON.stringify([
    data.analysis_set_id, meta?.graph_read_sequence, data.view,
    data.modules.map(m => [m.graph_key, m.source_release_id, m.gaps.map(g => [
      g.key, g.gap_id, g.status, g.assessment_state, g.review_reason, g.review_hold, g.review_operation_id,
    ])]),
  ]);
  const before = snapshot(first);
  const digest = first.meta.graph_read_digest;
  if (digest !== undefined && (typeof digest !== "string" || !/^[0-9a-f]{64}$/.test(digest))) throw changed();
  // A selector is caller code. Never let it mutate the original response
  // that an unchanged acknowledgment would later allow us to return.
  const raw = digest && (reuse ? prior.raw : JSON.stringify(first.data));
  const { gaps, authoringGraphKey } = pinned
    ? { gaps: pinned.gaps, authoringGraphKey: pinned.authoring_graph_key }
    : select(raw ? JSON.parse(raw) : first.data);
  const modules = new Map(first.data.modules.map(m => [m.graph_key, m]));
  const calls = gaps.map(({ graph_key, gap_id }) => {
    if (!gap_id || !modules.get(graph_key)?.gaps.some(g => g.gap_id === gap_id)) {
      throw new Error("所选题号不在当前图谱中");
    }
    return async () => {
      const { data } = await read("get_business_graph_gap", { ...scope, graph_key, gap_id });
      if (data.gap_id !== gap_id) throw changed();
      return data;
    };
  });
  if (authoringGraphKey) {
    const release_id = modules.get(authoringGraphKey)?.source_release_id;
    if (!release_id) throw new Error("未取得该模块的来源保存版");
    calls.push(async () => {
      const { data } = await read("get_business_graph_authoring", {
        ...project, graph_key: authoringGraphKey, release_id,
      });
      if (data.graph_key !== authoringGraphKey || data.release_id !== release_id) throw changed();
      return data;
    });
  }
  function remember() {
    if (retain && raw && raw.length <= 2 * 1024 * 1024) {
      retain({ key, raw, digest, sequence: first.meta.graph_read_sequence });
    }
  }
  // A dynamic selector needs an initial authorized graph. A pinned selector
  // needs no preliminary call. In either case return one coherent snapshot.
  const batch = pinned || (digest && first.meta.graph_review_batch === true && batchOf({ gaps, authoringGraphKey }));
  if (batch) {
    if (!digest) throw changed();
    const last = pinned ? reply : await overview(digest, batch);
    if (!pinned && !unchanged(last, digest, first.meta.graph_read_sequence)) throw changed();
    const packet = last.review_batch;
    const docs = packet?.documents;
    if (docs?.analysis_set_id !== scope.analysis_set_id || docs.selection_version !== version ||
        docs.editable !== true || !Array.isArray(docs.documents) ||
        !Array.isArray(packet.details) || packet.details.length !== batch.gaps.length) throw changed();
    const details = batch.gaps.map(({ graph_key, gap_id }, i) => {
      const item = packet.details[i];
      const original = modules.get(graph_key).gaps.find(g => g.gap_id === gap_id);
      if (item?.graph_key !== graph_key || item.gap?.gap_id !== gap_id ||
          item.gap.key !== original.key || item.gap.status !== original.status ||
          item.gap.review_hold !== original.review_hold) throw changed();
      return item.gap;
    });
    const authoring = packet.authoring;
    if (authoringGraphKey ? authoring?.graph_key !== authoringGraphKey ||
        authoring.release_id !== modules.get(authoringGraphKey).source_release_id : authoring !== undefined) throw changed();
    remember();
    return { workspace, documents: docs, overview: first.data, sequence: first.meta.graph_read_sequence, details, authoring };
  }
  const details = [];
  for (let i = 0; i < calls.length; i += 4) {
    details.push(...await Promise.all(calls.slice(i, i + 4).map(call => call())));
  }
  const authoring = authoringGraphKey ? details.pop() : undefined;
  const last = await overview(digest);
  let result = last.data;
  if (unchanged(last, digest, first.meta.graph_read_sequence)) {
    result = first.data;
  } else if (!Array.isArray(result.modules) || (digest && last.meta?.graph_read_digest !== digest) ||
             snapshot(last) !== before) throw changed();
  remember();
  return { workspace, documents, overview: result, sequence: last.meta.graph_read_sequence, details, authoring };
}
