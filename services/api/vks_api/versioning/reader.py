"""Read exact committed selections and original resources under current permissions."""

from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from functools import cache
from sys import getsizeof

from sqlalchemy import select

from ..attachments import find_attachment, mounted_attachments, raster_media
from ..documents import DocumentService
from ..exports import allow_artifact
from ..interactive import InteractiveKnowledgeService
from ..models import Analysis, Artifact, Entity, Release, Revision
from ..reading import artifact_policy, chunks
from ..service import DomainError, sha
from .commits import commit_dto
from .export import selected_entities, snapshot_fact
from .prototype_files import MANIFEST_FIELD, RUNTIME_FIELD, manifest_from_record, read_file, render_manifest
from .service import _missing, _release_dto
from .state_tree import StateTree
from .storage import protected_read


class SnapshotReader:
    def __init__(self, versions):
        self.versions = versions
        self.service = versions.service

    @contextmanager
    def scope(self, actor, pid, commit_id, release_id, *, filtered=False, document_records=None):
        if (commit_id is None) == (release_id is None):
            raise DomainError("VKS_INVALID_SCOPE", "读取操作需要一个准确提交或保存版")

        def authorize(session):
            self.versions.authorize_read_scope(session, actor, pid, release_id if filtered else None)

        with (
            protected_read(self.service, authorize=authorize),
            self.versions.reading.db() as s,
        ):
            authorize(s)
            release = self.versions._named(s, pid, release_id) if release_id else None
            tree = StateTree(self.service.objects, s)
            if release and release.storage_format == "legacy_manifest":
                index = self.versions.reading.index(s, release)
                facts = _release_dto(release)
                root = None
                choices = index.selections
            else:
                commit = self.versions._commit(s, pid, release.commit_id if release else commit_id)
                facts = _release_dto(release) if release else {**commit_dto(commit), "storage_format": "state_root"}
                root = commit.root_hash
                records = selected_entities(self.service, tree, pid, root)
                choices = {eid: record[0] for eid, record in records.items()}
                if document_records is not None:
                    document_records.update({
                        eid: (name, digest) for eid, (_, kind, name, digest) in records.items()
                        if kind in {"document", "section"}
                    })
            facts = self.versions.describe_scope(pid, {**facts, "read_only": True})
            yield s, tree, root, choices, facts

    def packages(self, actor, pid, commit, release):
        with self.scope(actor, pid, commit, release, filtered=True) as (s, _, _, choices, facts):
            rows = InteractiveKnowledgeService(self.service)._packages(s, actor, pid, choices, kind="prototype")
            return {"scope": facts, "items": rows}

    def _prototype_artifact(self, s, tree, root, actor, pid, choices, package_id):
        rows = InteractiveKnowledgeService(self.service)._packages(
            s, actor, pid, choices, kind="prototype", package_id=package_id
        )
        if not rows:
            raise _missing()
        artifact = s.get(Artifact, package_id)
        manifest = None
        if root:
            reference = tree.find(pid, root, "artifacts", package_id)
            record = tree.record(reference) if reference else None
            if (not record or record["sha256"] != artifact.sha256
                    or record["object_key"] != artifact.object_key
                    or record["metadata_json"].get(MANIFEST_FIELD) != artifact.metadata_json.get(MANIFEST_FIELD)
                    or record["metadata_json"].get(RUNTIME_FIELD) != artifact.metadata_json.get(RUNTIME_FIELD)):
                raise DomainError("VKS_OBJECT_CORRUPT", "原型制品与固定版本不一致", 409)
            if key := record["metadata_json"].get(MANIFEST_FIELD):
                manifest = manifest_from_record(tree, key)
        return artifact, manifest

    def prototype(self, actor, pid, commit, release, package_id):
        with self.scope(actor, pid, commit, release, filtered=True) as (s, tree, root, choices, _):
            artifact, manifest = self._prototype_artifact(s, tree, root, actor, pid, choices, package_id)
            exact_recipe = artifact.metadata_json.get(RUNTIME_FIELD) is True
            raw = render_manifest(self.service.objects, s, manifest) if manifest and not exact_recipe else None
            if raw is None:
                raw = self.service.read_artifact(artifact, session=s, limit=artifact.size_bytes)
            if len(raw) != artifact.size_bytes or sha(raw) != artifact.sha256:
                raise DomainError("VKS_OBJECT_CORRUPT", "原型制品摘要无效", 409)
            return raw, artifact.sha256

    def prototype_files(self, actor, pid, commit, release, package_id):
        with self.scope(actor, pid, commit, release, filtered=True) as (s, tree, root, choices, facts):
            _, manifest = self._prototype_artifact(s, tree, root, actor, pid, choices, package_id)
            return {
                "scope": facts,
                "package_id": package_id,
                "availability": "available" if manifest else "unavailable",
                "entry": manifest["entry"] if manifest else None,
                "unresolved_assets": manifest.get("unresolved_assets", 0) if manifest else 0,
                "items": manifest["files"] if manifest else [],
            }

    def prototype_file(self, actor, pid, commit, release, package_id, path):
        with self.scope(actor, pid, commit, release, filtered=True) as (s, tree, root, choices, _):
            _, manifest = self._prototype_artifact(s, tree, root, actor, pid, choices, package_id)
            item = next((f for f in manifest["files"] if f["path"] == path), None) if manifest else None
            if not item:
                raise _missing()
            return read_file(self.service.objects, s, item), item["sha256"]

    def attachment(self, actor, pid, commit, release, document_id, path, *, document_revision_id=None):
        from ..explanation_batches import readable_capabilities

        with self.scope(actor, pid, commit, release, filtered=True) as (s, tree, root, choices, _):
            rid = choices.get(document_id)
            if document_revision_id is not None and document_revision_id != rid:
                raise _missing()
            document = s.get(Revision, rid) if rid else None
            if not self.service._visible_revision(s, actor, pid, document):
                raise _missing()
            ids = mounted_attachments(s, pid, document, choices)
            artifact, relative = find_attachment(s, document, path, ids)
            if not artifact or not allow_artifact(artifact, readable_capabilities(self.service, s, actor, pid), s):
                raise _missing()
            if root:
                reference = tree.find(pid, root, "artifacts", artifact.id)
                if not reference or tree.record(reference)["sha256"] != artifact.sha256:
                    raise _missing()
            raw = self.service.read_artifact(artifact, session=s, limit=artifact.size_bytes)
            if len(raw) != artifact.size_bytes or sha(raw) != artifact.sha256:
                raise DomainError("VKS_OBJECT_CORRUPT", "历史附件摘要不一致", 409)
            import mimetypes

            media = mimetypes.guess_type(relative)[0] or "application/octet-stream"
            if media in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
                media = raster_media(raw, media)
            return raw, media

    def search_corpus(self, actor, pid, commit, release, *, keyword=None):
        from ..graph_material import graph_evidence

        records = {}
        links = InteractiveKnowledgeService(self.service)
        with self.scope(actor, pid, commit, release, filtered=True, document_records=records) as (s, tree, root, choices, facts):
            def selected_rows(revisions):
                return [(entity, revision) for batch in chunks(revisions) for revision, entity in s.execute(
                    select(Revision, Entity)
                    .join(Entity, Entity.id == Revision.entity_id)
                    .where(Revision.id.in_(batch), Entity.type.in_(("document", "section")), Entity.project_id == pid)
                ) if choices.get(entity.id) == revision.id and not graph_evidence(revision)]

            # Index only immutable text from the exact state root. Apply the
            # current visibility and citation checks to candidates on every read.
            candidates = None
            if root and keyword:
                def keyword_text():
                    rows = selected_rows(choices.values())
                    self.versions.reading.preload_document_bodies(s, [row for _, row in rows])
                    result = {}
                    for entity, row in rows:
                        if records.get(entity.id) != (row.name, sha(row.content.encode())):
                            raise DomainError("VKS_OBJECT_CORRUPT", "检索原文与固定版本摘要不一致", 409)
                        result[row.id] = (row.name.casefold(), row.content.casefold())
                    return result

                texts = snapshot_fact(
                    self.service, tree, pid, root, "search-text", keyword_text,
                    cacheable=lambda rows: sum(getsizeof(title) + getsizeof(body) for title, body in rows.values())
                    <= 16 * 1024 * 1024,
                )
                words, phrase = keyword
                candidates = {rid for rid, (title, body) in texts.items()
                              if any(word in title or word in body for word in words) or phrase in title or phrase in body}
            rows = selected_rows(choices.values() if candidates is None else candidates)
            if candidates is not None:
                section_documents = {r.metadata_json.get("document_key") for e, r in rows if e.type == "section"}
                extra = links._document_selections(s, pid, choices, {key for key in section_documents if key})
                rows.extend(selected_rows(extra - candidates))
            self.versions.reading.preload(s, [row for _, row in rows])
            rows = [(entity, row) for entity, row in rows if self.service._visible_revision(s, actor, pid, row)]
            self.versions.reading.preload_document_bodies(s, [row for _, row in rows])
            section_keys = {
                revision.id: revision.metadata_json.get("document_key")
                for entity, revision in rows
                if entity.type == "section"
            }
            parents = links._citation_documents(s, rows, section_keys)
            policies = {}
            results = {}
            for entity, revision in rows:
                if candidates is not None and revision.id not in candidates:
                    continue
                if root and records.get(entity.id) != (revision.name, sha(revision.content.encode())):
                    raise DomainError("VKS_OBJECT_CORRUPT", "检索原文与固定版本摘要不一致", 409)
                row = {
                    "stable_id": entity.id,
                    "revision_id": revision.id,
                    "title": revision.name,
                    "kind": entity.type,
                    "content": revision.content,
                    "document_id": entity.id,
                }
                if entity.type == "section":
                    parent = parents.get(revision.id)
                    if not parent:
                        continue
                    document, original = parent
                    inputs = {revision.artifact_id, original.artifact_id}
                    for artifact_id in inputs - policies.keys():
                        artifact = s.get(Artifact, artifact_id) if artifact_id else None
                        policy = artifact_policy(s, artifact)
                        policies[artifact_id] = (
                            not artifact or artifact.sensitivity == "confidential",
                            bool(artifact and artifact.kind == "source" or policy.get("requires_source_read")),
                        )
                    row.update(
                        document_id=document.id,
                        document_revision_id=original.id,
                        document_name=original.name,
                        confidential=any(policies[key][0] for key in inputs),
                        requires_source=any(policies[key][1] for key in inputs),
                    )
                results[revision.id] = row
            return facts, results

    def search(self, actor, pid, commit, release, terms, limit, *, allow_model_sources=None, retrieval_mode="keyword"):
        from ..interactive_ai import tokens
        from ..knowledge_search import SearchControl, _excerpt
        from ..vector_rag import fusion_scores
        from .vectors import HistoricalVectors

        phrase = terms.strip().casefold()
        if not phrase:
            raise DomainError("VKS_INVALID_INPUT", "请填写检索关键词")
        words = set(tokens(phrase)) or {phrase}
        facts, corpus = self.search_corpus(
            actor, pid, commit, release, keyword=(words, phrase) if retrieval_mode == "keyword" else None,
        )
        rows = corpus
        if allow_model_sources is not None:
            rows = {rid: row for rid, row in rows.items() if HistoricalVectors.eligible(row, allow_model_sources)}
        scores = {}
        for rid, row in rows.items():
            title, body = row["title"].casefold(), row["content"].casefold()
            score = sum((5 if word in title else 0) + (1 if word in body else 0) for word in words)
            score += 8 if phrase in title else 4 if phrase in body else 0
            if score:
                scores[rid] = score
        ordered = sorted(scores, key=lambda rid: (-scores[rid], rows[rid]["title"], rows[rid]["stable_id"]))
        semantic, degraded, used = {}, None, "keyword"
        if retrieval_mode == "hybrid":
            vectors = HistoricalVectors(self)
            semantic, degraded, embedded = vectors.search(
                actor,
                pid,
                commit,
                release,
                terms.strip(),
                facts,
                corpus,
                SearchControl(),
                allow_model_sources=allow_model_sources,
            )
            if embedded:
                used = "hybrid"
                scores = {rid: round(value * 1000000) for rid, value in fusion_scores(ordered, semantic).items()}
                ordered = sorted(scores, key=lambda rid: (-scores[rid], rows[rid]["title"], rows[rid]["stable_id"]))
        items = []
        for rid in ordered[:limit]:
            row = rows[rid]
            excerpt, _ = _excerpt(row["content"], phrase, words, semantic.get(rid), 360)
            items.append(
                {
                    **{field: row[field] for field in ("stable_id", "document_id", "revision_id", "title", "kind")},
                    "document_revision_id": row.get("document_revision_id", row["revision_id"]),
                    "document_title": row.get("document_name", row["title"]),
                    "excerpt": excerpt,
                    "score": scores[rid],
                    "match_kind": "semantic" if rid in semantic else "keyword",
                }
            )
        return {
            "scope": facts,
            "items": items,
            "retrieval_mode": used,
            **({"degraded_reason": degraded} if degraded else {}),
        }

    def document_links(self, actor, pid, commit, release, document_id, limit, offset):
        from ..document_references import _endpoint_visible, _unavailable_sidecar, _visible_endpoints

        with self.scope(actor, pid, commit, release, filtered=True) as (s, tree, root, choices, facts):
            rid = choices.get(document_id)
            revision = s.get(Revision, rid) if rid else None
            if not self.service._visible_revision(s, actor, pid, revision):
                raise _missing()

            def concerns_document(ref):
                return rid in (ref["source"]["document_revision_id"], ref["target"]["document_revision_id"])

            if root:
                references, details = [], {}
                def reference_ids():
                    by_document = defaultdict(list)
                    for identity, record in tree.records(pid, root, "references"):
                        ref = record["payload"]["reference"]
                        for endpoint in {ref[name]["document_revision_id"] for name in ("source", "target")} - {None}:
                            by_document[endpoint].append(identity)
                    return by_document

                grouped = snapshot_fact(self.service, tree, pid, root, "references-by-document", reference_ids)
                keys = tree.find_many(pid, root, "references", grouped.get(rid, ()))
                for key in keys.values():
                    record = tree.record(key)["payload"]
                    ref = record["reference"]
                    references.append(ref)
                    details[ref["id"]] = record["detail"]
                embed_ref = tree.find(pid, root, "embeds", rid)
                embeds = tree.record(embed_ref) if embed_ref else []
            else:
                index = self.versions.reading.index(s, s.get(Release, release))
                references = [
                    ref for ref in (index.reference_snapshot or {}).get("references", ())
                    if concerns_document(ref)
                ]
                details = index.reference_details
                embeds = (index.embed_by_document or {}).get(rid, [])
            if not (
                self.service._can(s, actor, pid, "source:read") and self.service._can(s, actor, pid, "trace:read")
            ):
                candidates = [ref for ref in references if not _unavailable_sidecar(ref)]
                embed_targets = {
                    endpoint[field]
                    for row in embeds if (endpoint := row.get("target"))
                    for field in ("document_revision_id", "section_revision_id")
                    if endpoint[field]
                }
                visible = _visible_endpoints(
                    self.service, s, actor, pid, candidates,
                    ((details.get(ref["id"]) or {}) for ref in candidates), embed_targets, load_body=False,
                )
                references = [
                    ref for ref in candidates
                    if all(
                        _endpoint_visible(endpoint, visible)
                        for endpoint in (
                            ref["source"], ref["target"], *(details.get(ref["id"]) or {}).get("candidate_endpoints", ()),
                        )
                    )
                ]
                # A raw embed row can carry source identifiers and content hashes
                # from another release. Return the declaration only for an edge
                # with a currently visible source section and target.
                source_sections = set()
                if embeds:
                    document = s.get(Entity, document_id)
                    source_sections = {
                        s.get(Entity, part.entity_id).stable_key
                        for part in DocumentService._sections(s, document, revision)
                        if choices.get(part.entity_id) == part.id
                        and self.service._visible_revision(s, actor, pid, part)
                    }
                allowed_reference_ids = {ref["id"] for ref in references}
                embeds = [
                    {
                        "reference": {"id": row["reference"]["id"]},
                        "declaration": {"mode": row["declaration"]["mode"]},
                        "resolution_status": row["resolution_status"],
                    }
                    for row in embeds
                    if row["reference"]["id"] in allowed_reference_ids
                    and (row["reference"].get("source_section_key") is None
                         or row["reference"]["source_section_key"] in source_sections)
                    and row["resolution_status"] == "resolved"
                    and row.get("target")
                    and _endpoint_visible(row["target"], visible)
                ]
            by_revision = {selected: stable for stable, selected in choices.items()}
            items = []
            for ref in references:
                source = ref["source"]["document_revision_id"]
                target = ref["target"]["document_revision_id"]
                direction = "outgoing" if source == rid else "incoming"
                endpoint = target if direction == "outgoing" else source
                items.append(
                    {
                        "id": ref["id"],
                        "direction": direction,
                        "target_document_id": by_revision.get(endpoint),
                        "label": ref.get("label") or ref.get("raw_href") or "文档引用",
                        "resolution_status": ref["resolution_status"],
                        "excluded": ref["excluded"],
                    }
                )
            items.sort(key=lambda row: (row["direction"], row["id"]))
            return {
                "scope": facts,
                "items": items[offset : offset + limit],
                "total": len(items),
                "next_offset": offset + limit if offset + limit < len(items) else None,
                "embeds": embeds if offset == 0 else [],
            }

    def graphs(self, actor, pid, commit, release, *, graph_id=None):
        with self.scope(actor, pid, commit, release, filtered=True) as (s, tree, root, choices, facts):
            from ..business_graphs import BusinessGraphService, can_read_impact_target

            graphs = BusinessGraphService(self.service)
            if root is None:
                from .graphs import legacy_graph_keys
                from .models import GraphSelection

                origin = s.get(Release, release)
                keys = legacy_graph_keys(graphs.directory, origin)
                keys.update(s.scalars(
                    select(GraphSelection.graph_key)
                    .where(GraphSelection.project_id == pid, GraphSelection.release_id == release)
                ))

                return {
                    "scope": facts,
                    "items": [
                        {"graph_key": key, "title": loaded[1].graph.title}
                        for key in sorted(keys)
                        if (graph_id is None or graph_id == f"{release}/{key}")
                        and (loaded := graphs._project_in_release(s, actor, pid, origin, choices, key))
                    ],
                }

            from .graphs import graph_origin, graph_revision, graph_workspace

            managed = graph_workspace(tree, pid, root)
            sources = {}
            keys = dict(tree.items(pid, root, "graphs")) if graph_id is None else None

            @cache
            def load(stable_id):
                key = keys.get(stable_id) if keys is not None else tree.find(pid, root, "graphs", stable_id)
                if key is None:
                    return None
                rev = tree.record(key)
                rid, graph_key = rev["release_id"], rev["graph_key"]
                identity = graph_key if managed else f"{rid}/{graph_key}"
                if rev["project_id"] != pid or stable_id != identity:
                    raise DomainError("VKS_OBJECT_CORRUPT", "图谱记录与固定版本范围不一致", 409)
                if rid not in sources:
                    self.versions._named(s, pid, rid)
                    _, origin, source_choices = graph_origin(graphs, s, actor, pid, rid)
                    sources[rid] = origin, source_choices
                origin, source_choices = sources[rid]
                full = graph_revision(self.service, s, pid, rev)
                loaded = graphs._project_graph(
                    full, lambda: None,
                    lambda refs: graphs._evidence(s, actor, pid, source_choices, refs),
                    lambda menu: graphs._menu_page(s, actor, pid, source_choices, menu),
                )
                if not loaded:
                    return None
                projection = loaded[1]
                revision_id = rev["revision_id"] if managed and len(projection.evidence) == len(full.graph.evidence) else None
                offline = bool(revision_id and rev.get("evolution_hash") and all(
                    self.service._can(s, actor, pid, access) for access in ("source:read", "trace:read")
                ))
                return rid, graph_key, projection, revision_id, offline

            identities = keys if keys is not None else (graph_id,)

            def scenarios(rid, projection):
                origin, source_choices = sources[rid]
                resolve, _ = graphs.reference_resolvers(
                    s, actor, pid, s.get(Analysis, origin.analysis_set_id), origin, source_choices,
                )

                def impact(target):
                    identity = target.target_graph_key if managed else f"{rid}/{target.target_graph_key}"
                    projected = load(identity)
                    return can_read_impact_target(target, projected[2] if projected else None)

                return [
                    projection.scenario(scene, resolve, impact).model_dump(mode="json")
                    for scene in projection.scenarios()
                ]

            items = []
            for identity in identities:
                loaded = load(identity)
                if loaded is None:
                    continue
                rid, graph_key, projection, revision_id, offline = loaded
                items.append({
                    "stable_id": identity,
                    "graph_key": graph_key,
                    "title": projection.graph.title,
                    "source_release_id": rid,
                    "source_release_no": sources[rid][0].release_no,
                    "scenarios": scenarios(rid, projection),
                    **({"revision_id": revision_id} if revision_id else {}),
                    **({"offline_replay": True} if offline else {}),
                })
            return {"scope": facts, "items": items}
