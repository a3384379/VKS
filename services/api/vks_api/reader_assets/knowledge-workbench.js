/* Bounded read-only workbench over one verified HTML snapshot. */
(() => {
  const MAX_SCAN = 2048;
  const MAX_VISITS = 256;
  const MAX_RESULTS = 20;
  const MAX_RELATED = 6;
  const MAX_PATHS = 6;

  function within(data, extension) {
    const scope = extension?.scope;
    return extension?.version === 1 && scope?.project_id === data.project.id &&
      scope.release_id === data.snapshot.id && scope.manifest_sha256 === data.snapshot.sha256;
  }

  function matches(fields, expression, depth = 0) {
    if (!expression || depth > 2) return false;
    if (Array.isArray(expression.and)) return expression.and.every((node) => matches(fields, node, depth + 1));
    if (Array.isArray(expression.or)) return expression.or.some((node) => matches(fields, node, depth + 1));
    const { field, op, value } = expression;
    let current = fields[field];
    if (op === "exists") return current != null;
    if (op === "missing") return current == null;
    if (current == null) return false;
    if (["updated_at", "body_updated_at"].includes(field) && typeof current === "string") current = current.slice(0, 10);
    if (op === "eq") return current === value;
    if (op === "ne") return current !== value;
    if (op === "contains" && typeof current === "string" && typeof value === "string")
      return current.toLowerCase().includes(value.toLowerCase());
    if (op === "range" && Array.isArray(value) && value.length === 2)
      return value[0] <= current && current <= value[1];
    if (!Array.isArray(value) || !Array.isArray(current)) return false;
    if (op === "contains_any") return value.some((item) => current.includes(item));
    if (op === "contains_all") return value.every((item) => current.includes(item));
    return false;
  }

  function searchContext(data) {
    const { knowledge_schema: schema, knowledge_properties: facts, knowledge_views: views } = data;
    if (!within(data, schema) || !within(data, facts) || !schema.schema?.available ||
        !Array.isArray(schema.schema.properties) || schema.schema.properties.length > 64 ||
        !facts.documents || !facts.sections) return null;
    const definitions = schema.schema.properties.filter((item) =>
      item && typeof item.property_id === "string" && typeof item.label === "string" && item.retired === false);
    const saved = within(data, views) && Array.isArray(views.items) ? views.items.slice(0, 50).filter((row) =>
      row && typeof row.name === "string" && row.definition?.scope?.release_id === data.snapshot.id) : [];
    function selection(view, field, input) {
      if (!view && (!field || input === "")) return undefined;
      const definition = view?.definition;
      const documents = new Set(), sections = new Set();
      const objects = definition?.object_kind === "section";
      const query = typeof definition?.query === "string" ? definition.query.toLowerCase() : "";
      for (const doc of data.documents) {
        for (const chapter of objects ? doc.sections : [null]) {
          const row = chapter ? facts.sections[chapter.id] : facts.documents[doc.id];
          if (!row?.properties || !row.fields) continue;
          const fields = {
            document_title: doc.title, title: chapter?.title ?? doc.title, "system.path": doc.path || "",
            ...row.fields, ...Object.fromEntries(Object.entries(row.properties).map(([id, property]) =>
              ["property:" + id, property?.value])),
          };
          const aliases = fields["property:prop_aliases"];
          if (query && ![fields.document_title, fields.title, fields["system.path"], ...(Array.isArray(aliases) ? aliases : [])]
            .some((text) => typeof text === "string" && text.toLowerCase().includes(query))) continue;
          if (definition?.filter && !matches(fields, definition.filter)) continue;
          if (field && input !== "") {
            const actual = fields["property:" + field.property_id];
            if (field.type === "number" && actual !== Number(input)) continue;
            if (field.type === "boolean" && actual !== (input === "true")) continue;
            if (field.type === "date" && actual !== input) continue;
            if (field.type === "select" && actual !== input) continue;
            if (field.type === "multi_select" && !(Array.isArray(actual) && (field.options?.length
              ? actual.includes(input) : actual.some((item) => String(item).toLowerCase().includes(input.toLowerCase()))))) continue;
            if (field.type === "text" && !(typeof actual === "string" &&
                actual.toLowerCase().includes(input.toLowerCase()))) continue;
          }
          documents.add(doc.id);
          if (chapter) sections.add(chapter.id);
          else for (const child of doc.sections) sections.add(child.id);
        }
      }
      return { documents, sections };
    }
    return { definitions, saved, selection };
  }

  const nodeKey = (document, section) => JSON.stringify([document, section ?? null]);
  function* projectedEdges(doc, section, outgoing, embedIndex) {
    const projection = embedIndex?.get(doc);
    const embedded = new Map((projection?.items || []).filter((item) =>
      !section || item.source.section_revision_id === section).map((item) => [item.reference_id, item]));
    const overrides = projection?.unrendered_targets ?? {};
    const incomplete = projection?.truncated && !Object.hasOwn(projection, "unrendered_targets");
    for (const row of outgoing(doc, section)) {
      const item = embedded.get(row.id);
      embedded.delete(row.id);
      if (row.role !== "content" || row.excluded) yield [row, false];
      else if (item) yield [item, true];
      else if (Object.hasOwn(overrides, row.id) && overrides[row.id]) {
        const target = overrides[row.id];
        yield [{ ...row, target, content_status: target.content_status, presentation: "embed", resolution_status: "resolved" }, false];
      } else if (incomplete || Object.hasOwn(overrides, row.id)) {
        yield [null, false];
      } else yield [row, false];
    }
    for (const item of embedded.values()) yield [item, true];
  }

  function resolved(row, embed) {
    return row?.resolution_status === "resolved" && row.target && (embed || (row.role === "content" && !row.excluded));
  }

  function incomingIndex(documents, outgoing, embedIndex) {
    const index = new Map();
    const wholeDocuments = new Map();
    for (const doc of new Set([...documents, ...(embedIndex?.keys() || [])])) {
      for (const [row, embed] of projectedEdges(doc, null, outgoing, embedIndex)) {
        if (!resolved(row, embed) || row.target.scope_relation === "pinned_dependency") continue;
        const { document_revision_id: did, section_revision_id: sid } = row.target;
        for (const section of sid ? [null, sid] : [null]) {
          const key = nodeKey(did, section);
          if (!index.has(key)) index.set(key, []);
          index.get(key).push([row, embed]);
        }
        if (!sid) {
          if (!wholeDocuments.has(did)) wholeDocuments.set(did, []);
          wholeDocuments.get(did).push([row, embed]);
        }
      }
    }
    return (doc, section) => [index.get(nodeKey(doc, section)) || [], section ? wholeDocuments.get(doc) || [] : []];
  }

  function* edgesFor(node, outgoing, embedIndex, incoming, direction) {
    const forward = direction === "incoming"
      ? null : projectedEdges(node.doc, node.section, outgoing, embedIndex);
    const reverse = direction === "outgoing" ? [] : incoming?.(node.doc, node.section) || [];
    const queues = reverse.map((rows) => [rows[Symbol.iterator](), "incoming"]);
    if (forward) queues.push([forward, "outgoing"]);
    while (queues.length) {
      const [rows, side] = queues.shift();
      const row = rows.next();
      if (!row.done) {
        queues.push([rows, side]);
        yield [...row.value, side];
      }
    }
  }

  function* layerRows(frontier, outgoing) {
    const groups = new Map();
    for (const item of frontier) {
      if (!groups.has(item.node.root)) groups.set(item.node.root, []);
      groups.get(item.node.root).push({ ...item, rows: outgoing(item.node) });
    }
    const queues = [...groups.values()];
    while (queues.length) {
      const group = queues.shift(), item = group.shift();
      const row = item.rows.next();
      if (!row.done) {
        group.push(item);
        yield [item.node, item.path, ...row.value];
      }
      if (group.length) queues.push(group);
    }
  }

  function expand(direct, depth, outgoing, embedIndex, {
    limit: requestedLimit = MAX_RESULTS, restriction, incoming, direction = "outgoing",
  } = {}) {
    const limit = Math.min(MAX_RESULTS, requestedLimit), relatedLimit = Math.min(MAX_RELATED, Math.floor(limit / 2));
    if (!depth || !direct.length || !relatedLimit) return { items: direct.slice(0, limit), partial: false };
    const retained = direct.slice(0, limit - relatedLimit).map((item) => ({ ...item, paths: [] }));
    const included = new Map();
    const seeds = retained.map((item) => {
      const { document_id: doc, id: section } = item.section;
      const root = nodeKey(doc, section);
      included.set(root, item);
      return { root, doc, section, visited: new Set([root]) };
    });
    const edges = (node) => edgesFor(node, outgoing, embedIndex, incoming, direction);
    const additions = [];
    let frontier = seeds.map((node) => ({ node, path: [] }));
    let scanned = 0, visited = seeds.length, partial = false;
    for (let level = 1; level <= depth && frontier.length; level++) {
      const next = [], signatures = new Set();
      for (const [node, sourcePath, row, embed, side] of layerRows(frontier, edges)) {
        if (scanned === MAX_SCAN) { partial = true; break; }
        scanned++;
        if (!row) partial = true;
        if (!resolved(row, embed)) continue;
        const endpoint = side === "incoming" ? row.source : row.target;
        const did = endpoint.document_revision_id, sid = endpoint.section_revision_id;
        const key = nodeKey(did, sid);
        const pinned = side === "outgoing" && embed && row.target.scope_relation === "pinned_dependency";
        if (restriction && (pinned || !(sid ? restriction.sections.has(sid) : restriction.documents.has(did)))) continue;
        if (key === node.root || sourcePath.some((edge) => edge.key === key)) continue;
        const path = [...sourcePath, { key, embed, row, direction: side }];
        const signature = JSON.stringify([node.root, ...path.map((edge) => [edge.row.reference_id ?? edge.row.id, edge.direction])]);
        if (signatures.has(signature)) continue;
        signatures.add(signature);
        if (!included.has(key)) {
          if (additions.length < relatedLimit) {
            const item = { did, sid, path, pinned, row, paths: [] };
            additions.push(item);
            included.set(key, item);
          } else partial = true;
        }
        const attribution = included.get(key)?.paths;
        if (attribution && attribution.length < MAX_PATHS) attribution.push(path);
        if (level < depth && !pinned && !node.visited.has(key)) {
          if (visited >= MAX_VISITS) partial = true;
          else {
            node.visited.add(key);
            visited++;
            next.push({ node: { ...node, doc: did, section: sid }, path });
          }
        }
      }
      if (scanned >= MAX_SCAN && next.length) {
        partial = true;
        break;
      }
      frontier = next;
    }
    const rest = direct.slice(seeds.length).filter((hit) => !included.has(nodeKey(hit.section.document_id, hit.section.id)));
    return { items: [...retained, ...additions, ...rest].slice(0, limit), partial };
  }
  globalThis.VksFrozenWorkbench = { searchContext, incomingIndex, expand };
})();
