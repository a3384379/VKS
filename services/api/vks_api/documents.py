"""Immutable Markdown chapters, protected sections, and direct document editing."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass
from hashlib import sha256
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

from markdown_it import MarkdownIt
from sqlalchemy import select

from packages.analyzers.markdown_frontmatter import frontmatter_bounds, without_frontmatter

from .knowledge import AnalysisSource, SourceSnapshot
from .models import (
    Analysis,
    Artifact,
    Entity,
    Evidence,
    Relation,
    Release,
    Revision,
    Selection,
    document_structure,
    uid,
)
from .object_store import INLINE_LIMIT

MAX_DRAFT_BYTES = 1_000_000


def digest(value):
    return sha256(value if isinstance(value, bytes) else value.encode()).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fail(code, message, status=422, details=None):
    from .service import DomainError

    raise DomainError(code, message, status, details)


# Headings and graph fields use raw inline.content only. Keep CommonMark's
# block rules (including fences and containers) without expanding inline children.
_BLOCKS = MarkdownIt("commonmark").disable(["inline", "text_join"])


def parse_sections(markdown: str, fallback_title: str) -> list[dict]:
    """CommonMark AST, retaining whole raw blocks and zero executable HTML."""
    tokens = _BLOCKS.parse(without_frontmatter(markdown))
    headings, parents = [], []
    lines = markdown.splitlines()
    bounds = frontmatter_bounds(markdown)
    first_content = min(len(lines) or 1, len(markdown[:bounds[-1]].splitlines()) + 1) if bounds else 1
    for index, token in enumerate(tokens):
        if token.type != "heading_open" or token.map is None:
            continue
        level = int(token.tag[1:])
        inline = tokens[index + 1]
        title = inline.content
        while parents and parents[-1][0] >= level:
            parents.pop()
        parents.append((level, title))
        headings.append(
            {
                "title": title,
                "heading_path": [x[1] for x in parents],
                "startLine": token.map[0] + 1,
                "headingEndLine": token.map[1],
            }
        )
    preface = {"title": fallback_title, "heading_path": [fallback_title], "startLine": first_content, "headingEndLine": 0}
    if not headings or headings[0]["startLine"] > first_content and any(
        line.strip() for line in lines[first_content - 1 : headings[0]["startLine"] - 1]
    ):
        headings.insert(0, preface)
    output = []
    for index, heading in enumerate(headings):
        end = headings[index + 1]["startLine"] - 1 if index + 1 < len(headings) else max(1, len(lines))
        body = "\n".join(lines[max(first_content - 1, heading["headingEndLine"]) : end]).strip()
        content = "\n".join(lines[heading["startLine"] - 1 : end])
        output.append(
            {
                **heading,
                "endLine": end,
                "content": content,
                "body_fingerprint": digest(body),
                "nonempty_body": bool(body),
                "ordinal": index,
            }
        )
    return output


def body_fingerprint(revision: Revision):
    if revision.metadata_json.get("body_fingerprint"):
        return revision.metadata_json["body_fingerprint"]
    lines = revision.content.splitlines()
    if lines and re.match(r"^ {0,3}#{1,6}\s", lines[0]):
        lines = lines[1:]
    return digest("\n".join(lines).strip())


def match_sections(previous, sections):
    """Only uniquely occurring headings or nonempty bodies can preserve identity."""
    def unique_index(keys):
        index = {}
        for key, revision in keys:
            index[key] = None if key in index else revision
        return index

    old_paths = unique_index((canonical(r.metadata_json.get("heading_path", [])), r) for r in previous)
    old_bodies = unique_index((body_fingerprint(r), r) for r in previous)
    old_titles = {r.name for r in previous}
    new_paths = Counter(canonical(row["heading_path"]) for row in sections)
    new_bodies = Counter(row["body_fingerprint"] for row in sections)
    matched, used, ambiguities = {}, set(), []
    for index, row in enumerate(sections):
        path, body = canonical(row["heading_path"]), row["body_fingerprint"]
        candidate = old_bodies.get(body) if row["nonempty_body"] and new_bodies[body] == 1 else None
        if candidate is None and new_paths[path] == 1:
            candidate = old_paths.get(path)
        if candidate and candidate.entity_id not in used:
            matched[index] = candidate
            used.add(candidate.entity_id)
        elif row["title"] in old_titles or body in old_bodies:
            ambiguities.append({"ordinal": index, "reason": "重复章节标题或正文无法唯一继承身份"})
    return matched, used, ambiguities


def assert_section_locks(previous, sections, matched, locked):
    if not locked:
        return
    retained = {prior.entity_id: sections[index] for index, prior in matched.items()}
    for prior in previous:
        if prior.entity_id not in locked:
            continue
        current = retained.get(prior.entity_id)
        if current is None or current["content"].rstrip("\r\n") != prior.content.rstrip("\r\n"):
            fail("VKS_STATE_CONFLICT", "人工锁定章节不可改写；请先由人员解锁", 409)


@dataclass
class DraftEdit:
    previous: object
    source: object
    old_chapters: list
    chapters: list
    section_entities: dict
    preserve_artifact: bool
    metadata_only: bool
    reference_patches: list
    property_patches: list
    embed_patches: list
    generation: dict | None = None
    restore_revision: Revision | None = None


class DocumentService:
    def __init__(self, service):
        self.service = service

    def _selected_document(self, s, actor, eid, aid, scope="knowledge:edit"):
        entity, analysis = s.get(Entity, eid), s.get(Analysis, aid)
        if not entity or not analysis or entity.type != "document" or entity.project_id != analysis.project_id:
            fail("VKS_NOT_FOUND", "未找到文档或分析集合", 404)
        self.service.require(s, actor, entity.project_id, scope)
        s.refresh(analysis, with_for_update=True)
        selection = s.get(Selection, (aid, eid))
        revision = s.get(Revision, selection.entity_revision_id) if selection else None
        if not revision or not self.service._visible_revision(s, actor, entity.project_id, revision):
            fail("VKS_NOT_FOUND", "未找到当前版本文档", 404)
        return entity, analysis, selection, revision

    @staticmethod
    def _section_gap(reason):
        fail(
            "VKS_DOCUMENT_SECTIONS_UNRESOLVED",
            "文档修订的章节映射不完整或存在歧义；请核对冻结发布清单，不能以最新章节替代历史内容",
            409,
            {"reason": reason},
        )

    @classmethod
    def _mapped_sections(cls, s, document, artifact_id, ids):
        if not isinstance(ids, list) or any(not isinstance(rid, str) for rid in ids) or len(ids) != len(set(ids)):
            cls._section_gap("invalid_mapping")
        # Keep the exact revisions and their identities alive for this transaction;
        # SQLAlchemy's weak identity map otherwise turns each check into another SELECT.
        from .reading import ReadingService

        retained = s.info.setdefault("vks_prefetched", {})
        missing = [rid for rid in ids if (Revision, rid) not in retained]
        retained.update({(Revision, row.id): row for row in ReadingService(None).revision_rows(s, missing)})
        rows = [retained.get((Revision, rid)) or s.get(Revision, rid) for rid in ids]
        identities = set()
        for row in rows:
            entity = (retained.get((Entity, row.entity_id)) or s.get(Entity, row.entity_id)) if row else None
            if (
                not row
                or not entity
                or entity.type != "section"
                or entity.project_id != document.project_id
                or row.project_id != document.project_id
                or row.artifact_id != artifact_id
                or row.metadata_json.get("document_key") != document.stable_key
                or row.entity_id in identities
            ):
                cls._section_gap("invalid_mapping")
            identities.add(row.entity_id)
        return rows

    @classmethod
    def with_sections(cls, s, document, artifact, rows, metadata):
        """Membership participates in the immutable document revision's full hash."""
        ids = [row.id for row in rows]
        cls._mapped_sections(s, document, artifact.id if artifact else None, ids)
        return dict(metadata, section_revision_ids=ids, section_count=len(ids))

    @classmethod
    def _legacy_sections(cls, s, document, revision, rows):
        # A legacy set must be complete and match this exact document's bytes
        # and locators. Multiple revisions of one entity are never collapsed.
        rows = [
            row
            for row in rows
            if s.get(Entity, row.entity_id).type == "section"
            and row.metadata_json.get("document_key") == document.stable_key
        ]
        expected = revision.metadata_json.get("section_count")
        if expected == 0 and not rows:
            return []
        headings = parse_sections(revision.content, revision.name)
        if len(rows) != len(headings) or (expected is not None and len(rows) != expected):
            cls._section_gap("ambiguous_legacy_sections")
        ordinals = [row.metadata_json.get("ordinal") for row in rows]
        if (
            any(type(index) is not int for index in ordinals)
            or set(ordinals) != set(range(len(headings)))
            or len(set(ordinals)) != len(ordinals)
        ):
            cls._section_gap("ambiguous_legacy_sections")
        rows.sort(key=lambda row: row.metadata_json["ordinal"])
        cls._mapped_sections(s, document, revision.artifact_id, [row.id for row in rows])
        lines = revision.content.splitlines()
        for row, heading in zip(rows, headings):
            start, end = row.locator.get("startLine"), row.locator.get("endLine")
            if (
                not isinstance(start, int)
                or not isinstance(end, int)
                or start != heading["startLine"]
                or end < start
                or end > max(1, len(lines))
                or row.metadata_json.get("heading_path") != heading["heading_path"]
                or row.metadata_json.get("document_revision_id") not in (None, revision.id)
                or row.content.rstrip("\r\n") != "\n".join(lines[start - 1 : end]).rstrip("\r\n")
            ):
                cls._section_gap("invalid_legacy_sections")
        return rows

    @classmethod
    def _membership_mapping(cls, document, revision):
        metadata = document_structure(revision)
        ids = metadata["section_revision_ids"]
        if (
            not isinstance(ids, list)
            or any(not isinstance(rid, str) for rid in ids)
            or len(ids) != len(set(ids))
            or metadata.get("section_count") != len(ids)
        ):
            cls._section_gap("invalid_mapping")
        key = (document.id, document.project_id, document.stable_key, revision.id, revision.artifact_id, tuple(ids))
        return ids, key

    @classmethod
    def prefetch_section_members(cls, s, documents):
        """Validate complete maps in one SQL query, retaining per-document results.

        Invalid maps are deliberately left uncached: the ordinary resolver
        rejects only the affected item, without failing its healthy neighbours.
        No chapter bodies or permission decisions enter this snapshot cache.
        """
        facts = s.info.get("vks_graph_read_facts")
        if s.bind.dialect.name != "sqlite" or not (
            facts or s.info.get("vks_read_only") or s.info.get("vks_completion_batch")
        ):
            return
        from sqlalchemy import and_, func, true

        from .reading import chunks
        from .service import DomainError

        cache = s.info.setdefault("vks_mapped_section_members", set())
        pending = {}
        for document, revision in documents:
            if not document or document.type != "document" or "section_revision_ids" not in document_structure(revision):
                continue
            try:
                ids, key = cls._membership_mapping(document, revision)
            except DomainError:
                continue
            if key not in cache:
                pending[key] = {
                    "pid": document.project_id,
                    "key": document.stable_key,
                    "artifact": revision.artifact_id,
                    "ids": ids,
                }
        if facts:
            for key in facts.validated(s, (key for key in pending if key[1] == facts.project)):
                cache.add(key)
                pending.pop(key)
        # Bound the JSON input for large manuals while combining small ones.
        size = 400 if sum(len(row["ids"]) for row in pending.values()) <= 20000 else 200
        for batch in chunks(pending, size):
            # Keep the per-document join predicates small. Including the
            # whole ID array in values.c.value makes SQLite parse a long
            # manual again for every single chapter.
            headers = [{k: v for k, v in pending[key].items() if k != "ids"} for key in batch]
            values = (
                func.json_each(canonical(headers))
                .table_valued("key", "value")
                .alias("documents")
            )
            groups = canonical([pending[key]["ids"] for key in batch])
            ids = func.json_each(groups, func.printf("$[%d]", values.c.key)).table_valued("value").alias("members")
            pid = func.json_extract(values.c.value, "$.pid")
            artifact = func.json_extract(values.c.value, "$.artifact")
            key = func.json_extract(values.c.value, "$.key")
            counts = s.execute(
                select(values.c.key, func.count(Entity.id), func.count(func.distinct(Entity.id)))
                .select_from(values)
                .outerjoin(ids, true())
                .outerjoin(
                    Revision,
                    and_(
                        Revision.id == ids.c.value,
                        Revision.project_id == pid,
                        Revision.artifact_id.is_not_distinct_from(artifact),
                        Revision.metadata_json["document_key"].as_string() == key,
                    ),
                )
                .outerjoin(
                    Entity, and_(Entity.id == Revision.entity_id, Entity.project_id == pid, Entity.type == "section")
                )
                .group_by(values.c.key)
            )
            for index, count, distinct in counts:
                mapping_key = batch[int(index)]
                if count == distinct == len(pending[mapping_key]["ids"]):
                    cache.add(mapping_key)
                    if facts and mapping_key[1] == facts.project:
                        facts.remember(mapping_key)

    @classmethod
    def section_members(cls, s, document, revision, wanted):
        """Check the ENTIRE exact mapping in SQL without hydrating every body.

        This has the same project, kind, artifact, document-key and unique
        identity checks as _mapped_sections. Legacy mappings retain their full
        resolver. Only the small requested membership set is returned.
        """
        if "section_revision_ids" not in document_structure(revision) or s.bind.dialect.name != "sqlite":
            return {row.id for row in cls._sections(s, document, revision)} & set(wanted)
        ids, key = cls._membership_mapping(document, revision)
        from sqlalchemy import func

        cache = s.info.setdefault("vks_mapped_section_members", set())
        scoped = s.info.get("vks_read_only") or s.info.get("vks_completion_batch")
        if not scoped or key not in cache:
            values = func.json_each(canonical(ids)).table_valued("value")
            count, distinct = s.execute(
                select(func.count(), func.count(func.distinct(Revision.entity_id)))
                .join(Entity, Entity.id == Revision.entity_id)
                .where(
                    Revision.id.in_(select(values.c.value)),
                    Entity.type == "section",
                    Entity.project_id == document.project_id,
                    Revision.project_id == document.project_id,
                    Revision.artifact_id == revision.artifact_id,
                    Revision.metadata_json["document_key"].as_string() == document.stable_key,
                )
            ).one()
            if count != len(ids) or distinct != len(ids):
                cls._section_gap("invalid_mapping")
            if scoped:
                cache.add(key)
        return set(ids) & set(wanted)

    @classmethod
    def _frozen_legacy_candidates(cls, s, document, revision):
        """Reuse verified manifest membership within the current read snapshot."""
        from .reading import ReadingService

        cache = s.info.setdefault("vks_legacy_release_members", {}) if s.info.get("vks_read_only") else {}
        project_id = document.project_id
        if project_id not in cache:
            releases = []
            for release in s.scalars(select(Release).where(Release.project_id == project_id, Release.storage_format == "legacy_manifest")):
                ids = [choice["entity_revision_id"] for choice in release.manifest_json["selections"]]
                releases.append((release, ids, set(ids)))
            cache[project_id] = (releases, {})
        releases, members = cache[project_id]
        for release, ids, unique_ids in releases:
            if revision.id not in unique_ids:
                continue
            if release.id not in members:
                if digest(canonical(release.manifest_json)) != release.manifest_sha256:
                    cls._section_gap("invalid_release_mapping")
                rows = {row.id: row for row in ReadingService(None).revision_rows(s, ids)}
                if len(rows) != len(unique_ids):
                    cls._section_gap("invalid_release_mapping")
                by_document = defaultdict(list)
                for rid in ids:
                    row = rows[rid]
                    entity = s.get(Entity, row.entity_id)
                    if entity is None:
                        cls._section_gap("invalid_release_mapping")
                    key = row.metadata_json.get("document_key")
                    if entity.type == "section" and isinstance(key, str):
                        by_document[key].append(row)
                members[release.id] = by_document
            yield members[release.id].get(document.stable_key, ())

    @classmethod
    def _sections(cls, s, document, revision, aid=None):
        metadata = document_structure(revision)
        if "section_revision_ids" in metadata:
            rows = cls._mapped_sections(
                s, document, revision.artifact_id, metadata["section_revision_ids"]
            )
            if metadata.get("section_count") != len(rows):
                cls._section_gap("invalid_mapping")
            return rows
        # Frozen releases are authoritative for legacy revisions. All matching
        # releases must agree; neither newest nor earliest wins a conflict.
        frozen_sets = {}
        for candidates in cls._frozen_legacy_candidates(s, document, revision):
            rows = cls._legacy_sections(s, document, revision, candidates)
            frozen_sets[tuple(row.id for row in rows)] = rows
        if len(frozen_sets) > 1:
            cls._section_gap("conflicting_release_mappings")
        if frozen_sets:
            return next(iter(frozen_sets.values()))
        candidates = list(
            s.scalars(
                select(Revision).where(
                    Revision.project_id == document.project_id, Revision.artifact_id == revision.artifact_id
                )
            )
        )
        linked = [row for row in candidates if row.metadata_json.get("document_revision_id") == revision.id]
        if linked:
            return cls._legacy_sections(s, document, revision, linked)
        if aid:
            # Only a writer explicitly operating on this selected draft may
            # use its selections to construct a NEW mapped document revision.
            selected = s.get(Selection, (aid, document.id))
            if selected and selected.entity_revision_id == revision.id:
                rows = list(
                    s.scalars(
                        select(Revision)
                        .join(Selection, Selection.entity_revision_id == Revision.id)
                        .where(Selection.analysis_set_id == aid)
                    )
                )
                return cls._legacy_sections(s, document, revision, rows)
        return cls._legacy_sections(s, document, revision, candidates)

    def _revision(self, s, entity, artifact, name, content, locator, metadata):
        from .diagram_statistics import record_document_count

        payload = {
            "artifact_id": artifact.id,
            "name": name,
            "content": content,
            "locator": locator,
            "metadata": metadata,
            "schema_version": "1.0",
        }
        fingerprint = digest(canonical(payload))
        known = s.info.get("vks_known_revisions", {}).get((entity.id, fingerprint))
        if known is not None:
            return known
        raw = content.encode("utf-8")
        if self.service.catalogue_writes and len(raw) > INLINE_LIMIT and entity.type in {"document", "section"}:
            storage = {"inline_content": "", "external_content_hash": self.service.objects.put(s, raw).hash}
        else:
            storage = {"inline_content": content}
        if s.info.get("vks_completion_batch") and s.bind.dialect.name == "sqlite":
            from sqlalchemy.dialects.sqlite import insert

            statement = (
                insert(Revision)
                .values(
                    id=uid(),
                    project_id=entity.project_id,
                    entity_id=entity.id,
                    artifact_id=artifact.id,
                    name=name,
                    **storage,
                    locator=locator,
                    metadata_json=metadata,
                    content_sha256=fingerprint,
                    semantic_content_sha256=digest(content),
                )
                .on_conflict_do_nothing(index_elements=["entity_id", "content_sha256"])
                .returning(Revision)
            )
            created = s.scalar(statement)
            if created is not None:
                if entity.type == "document":
                    record_document_count(s, created.id, content)
                s.info.setdefault("vks_prefetched", {})[(Revision, created.id)] = created
                s.info.setdefault("vks_known_revisions", {})[(entity.id, fingerprint)] = created
                return created
        existing = s.scalar(
            select(Revision).where(Revision.entity_id == entity.id, Revision.content_sha256 == fingerprint)
        )
        if existing:
            return existing
        revision = Revision(
            id=uid(),
            project_id=entity.project_id,
            entity_id=entity.id,
            artifact_id=artifact.id,
            name=name,
            **storage,
            locator=locator,
            metadata_json=metadata,
            content_sha256=fingerprint,
            semantic_content_sha256=digest(content),
        )
        s.add(revision)
        s.flush()
        if entity.type == "document":
            record_document_count(s, revision.id, content)
        return revision

    def _artifact(
        self, s, analysis, document, old, markdown, generation=None, *, pending_sources=None, input_revisions=(),
    ):
        from .draft_policy import intersect
        from .reading import artifact_policy, revision_policy

        raw = markdown.encode("utf-8")
        content_hash = self.service._put_object(raw)
        source = s.get(Artifact, old.artifact_id) if old.artifact_id else None
        source_policy = artifact_policy(s, source) if source else {}
        inherited_policy = {
            "requires_source_read": bool(source and source_policy.get("requires_source_read")),
            "requires_trace_read": bool(source and source_policy.get("requires_trace_read")),
            "allow_platform_llm": source_policy.get("allow_platform_llm") if source else False,
            "allow_external": source_policy.get("allow_external") if source else False,
            "model_policy_version": 2,
            "sensitivity": source.sensitivity if source else "internal",
        }
        provenance = list(source.metadata_json.get("input_revision_provenance", [])) if source else []
        if generation or input_revisions:
            provenance.extend({
                "revision_id": row.id,
                "entity_id": row.entity_id,
                "sha256": row.content_sha256,
                "artifact_id": row.artifact_id,
                **revision_policy(s, row),
            } for row in (old, *input_revisions))
            provenance.extend((generation or {}).get("input_revision_provenance", []))
            provenance = list({entry["revision_id"]: entry for entry in provenance}.values())
            inherited_policy["requires_source_read"] |= any(row["requires_source_read"] for row in provenance)
            inherited_policy["requires_trace_read"] |= any(row["requires_trace_read"] for row in provenance)
        for artifact_id in {row.artifact_id for row in input_revisions}:
            evidence = s.get(Artifact, artifact_id) if artifact_id else None
            policy = artifact_policy(s, evidence) if evidence else {}
            if evidence and evidence.sensitivity == "confidential":
                inherited_policy["sensitivity"] = "confidential"
            for flag in ("allow_platform_llm", "allow_external"):
                inherited_policy[flag] = intersect(inherited_policy[flag], policy.get(flag) if evidence else False)
            if policy.get("allow_external") is False:
                inherited_policy["allow_platform_llm"] = False
        if provenance:
            inherited_policy["input_revision_provenance"] = provenance
        if generation:
            inherited_policy["interactive_generation"] = generation
        # Equal bytes may have an older, weaker disclosure/model policy. Keep
        # the logical draft source stable while selecting a distinct immutable
        # snapshot when inherited policy changes, even for a content rollback.
        provider_revision = content_hash + "-" + digest(canonical(inherited_policy))[:16]
        source_key = "document-draft-" + document.id
        path = old.locator.get("path") or (
            s.get(Artifact, old.artifact_id).relative_path if old.artifact_id else "documents/" + document.id + ".md"
        )
        snapshot_hash = digest(canonical([{"path": path, "sha256": content_hash, "size_bytes": len(raw)}]))
        snapshot = s.scalar(
            select(SourceSnapshot).where(
                SourceSnapshot.project_id == document.project_id,
                SourceSnapshot.source_key == source_key,
                SourceSnapshot.provider_revision == provider_revision,
                SourceSnapshot.content_sha256 == snapshot_hash,
            )
        )
        if not snapshot:
            snapshot = SourceSnapshot(
                id=uid(),
                project_id=document.project_id,
                source_key=source_key,
                provider="local",
                provider_revision=provider_revision,
                content_sha256=snapshot_hash,
                role="documentation",
                service_key="drafts",
            )
            s.add(snapshot)
            s.flush()
        if not s.get(AnalysisSource, (analysis.id, snapshot.id)):
            s.add(AnalysisSource(analysis_set_id=analysis.id, source_snapshot_id=snapshot.id, role="documentation"))
        already_selected = any(row.get("source_snapshot_id") == snapshot.id for row in analysis.sources)
        already_pending = pending_sources is not None and any(
            row.get("source_snapshot_id") == snapshot.id for row in pending_sources
        )
        if not already_selected and not already_pending:
            source_entry = {
                "source_snapshot_id": snapshot.id,
                "source_id": source_key,
                "provider": "local",
                "provider_revision": provider_revision,
                "content_sha256": snapshot_hash,
                "role": "documentation",
                "service_key": "drafts",
            }
            if pending_sources is None:
                analysis.sources = [*analysis.sources, source_entry]
            else:
                pending_sources.append(source_entry)
        artifact = s.scalar(
            select(Artifact).where(
                Artifact.project_id == document.project_id,
                Artifact.snapshot_id == snapshot.id,
                Artifact.relative_path == path,
            )
        )
        if not artifact:
            artifact = Artifact(
                id=uid(),
                project_id=document.project_id,
                snapshot_id=snapshot.id,
                relative_path=path,
                sha256=content_hash,
                size_bytes=len(raw),
                kind="markdown",
                media_type="text/markdown",
                sensitivity=inherited_policy["sensitivity"],
                object_key=content_hash,
                metadata_json={
                    "encoding": "utf-8",
                    "source_kind": "platform_draft",
                    "original_artifact_id": old.metadata_json.get("original_artifact_id", old.artifact_id),
                    "requires_source_read": inherited_policy["requires_source_read"],
                    "requires_trace_read": inherited_policy["requires_trace_read"],
                    "model_policy_version": inherited_policy["model_policy_version"],
                    **{flag: inherited_policy[flag] for flag in ("allow_platform_llm", "allow_external")
                       if inherited_policy[flag] is not None},
                    **({"input_revision_provenance": provenance} if provenance else {}),
                    **({"interactive_generation": generation} if generation else {}),
                },
            )
            s.add(artifact)
            s.flush()
        return artifact

    def prepare_draft(self, s, actor, analysis, document, old, payload, *, generation=None, restore=None):
        from .document_references import Document, _document, chapter_identity_map

        markdown = payload.get("markdown")
        if markdown is None:
            markdown = old.content
        if len(markdown.encode()) > MAX_DRAFT_BYTES:
            fail("VKS_LIMIT_EXCEEDED", "文档草稿超过大小限制", 413)
        previous = self._sections(s, document, old, analysis.id)
        previous_source = _document(s, document, old, previous)
        by_id = {r.entity_id: r for r in previous}
        aliases = {r.id: r.entity_id for r in previous}
        requested = {aliases.get(value, value) for value in payload.get("locked_section_ids", [])}
        if requested - by_id.keys():
            fail("VKS_INVALID_INPUT", "锁定章节不属于当前文档")
        locked = set(old.metadata_json.get("locked_section_ids", []))
        if not actor.human and requested != locked:
            fail("VKS_FORBIDDEN", "机器身份不能更改人工章节锁", 403)
        patches = payload.get("reference_patches") or []
        remaps = payload.get("section_identity_map") or []
        properties = payload.get("property_patches") or []
        embeds = payload.get("embed_patches") or []
        metadata_only = bool(
            markdown == old.content and not remaps and requested == locked and not generation
            and (patches or properties or embeds or payload.get("batch"))
        )
        preserve_artifact = bool(
            (metadata_only or remaps and markdown == old.content) and previous_source.artifact and not generation
        )
        metadata = dict(old.metadata_json, row_version=old.metadata_json.get("row_version", 1) + 1)
        prior_by_key = {revision.entity_id: key for key, revision in previous_source.sections.items()}
        section_entities = {}
        if restore is not None:
            restored = self._sections(s, document, restore)
            restored_by_id = {row.entity_id: row for row in restored}
            if any(
                key not in restored_by_id or restored_by_id[key].content != by_id[key].content for key in locked
            ):
                fail("VKS_STATE_CONFLICT", "恢复会改变人工锁定章节", 409)
            if sorted(locked) != sorted(restore.metadata_json.get("locked_section_ids", [])):
                fail("VKS_STATE_CONFLICT", "恢复会改变人工章节锁", 409)
            source = _document(s, document, restore, restored)
            return DraftEdit(
                previous_source, source, previous, restored, {}, True, False,
                [], [], [], restore_revision=restore,
            )
        if metadata_only:
            return DraftEdit(
                previous_source,
                Document(
                    document, SimpleNamespace(
                        id=None, content=markdown, semantic_content_sha256=digest(markdown),
                        locator=old.locator, metadata_json=metadata, name=old.name,
                    ), previous_source.artifact, previous_source.namespace, previous_source.path, previous_source.sections,
                ),
                previous, previous, {}, True, True, patches, properties, embeds,
            )

        sections = parse_sections(markdown, old.name)
        if remaps:
            explicit, claimed = chapter_identity_map(s, actor, self.service, document, previous, sections, remaps)
            remaining = [i for i in range(len(sections)) if i not in explicit]
            inferred, _, ambiguities = match_sections(
                [row for row in previous if row.entity_id not in claimed], [sections[i] for i in remaining],
            )
            matched = dict(explicit)
            matched.update({remaining[i]: row for i, row in inferred.items()})
            ambiguities = [dict(item, ordinal=remaining[item["ordinal"]]) for item in ambiguities]
        else:
            matched, _, ambiguities = match_sections(previous, sections)
        assert_section_locks(previous, sections, matched, locked & requested)
        metadata.update(
            original_artifact_id=old.metadata_json.get("original_artifact_id", old.artifact_id),
            locked_section_ids=sorted(requested),
            section_count=len(sections),
            identity_ambiguities=ambiguities,
        )
        if not preserve_artifact:
            metadata["source_kind"] = "platform_draft"
            metadata.pop("reference_native_source", None)
            metadata.pop("reference_native_anchors", None)
        projected_sections = {}
        markdown_sha256 = digest(markdown)
        for index, row in enumerate(sections):
            prior = matched.get(index)
            entity_id = prior.entity_id if prior else str(uuid5(
                NAMESPACE_URL, f"vks:{analysis.id}:{old.id}:{markdown_sha256}:{index}",
            ))
            key = prior_by_key[entity_id] if prior else document.stable_key + ".section." + entity_id
            if not prior:
                section_entities[entity_id] = Entity(
                    id=entity_id, project_id=document.project_id, type="section", stable_key=key,
                )
            if (
                preserve_artifact and prior and prior.content == row["content"]
                and prior.locator.get("startLine") == row["startLine"]
                and prior.locator.get("endLine") == row["endLine"]
                and (entity_id in requested) == (entity_id in locked)
            ):
                projected_sections[key] = prior
                continue
            projected_sections[key] = SimpleNamespace(
                id=str(uuid5(NAMESPACE_URL, f"vks:preview:{old.id}:{entity_id}")),
                entity_id=entity_id, name=row["title"], content=row["content"],
                semantic_content_sha256=digest(row["content"]),
                metadata_json={
                    "document_key": document.stable_key,
                    "heading_path": row["heading_path"],
                    "ordinal": row["ordinal"],
                    "body_fingerprint": row["body_fingerprint"],
                    "identity_origin": prior.metadata_json.get("identity_origin", "inherited") if prior else "new",
                    "manual_lock": entity_id in requested,
                },
                locator={
                    "kind": "document_section", "sectionKey": key,
                    "startLine": row["startLine"], "endLine": row["endLine"],
                },
            )
        source = Document(
            document,
            SimpleNamespace(
                id=None, content=markdown, semantic_content_sha256=markdown_sha256,
                name=old.name if preserve_artifact else next(
                    (section["title"] for section in sections if section["headingEndLine"] > 0), sections[0]["title"],
                ),
                locator=old.locator, metadata_json=metadata,
            ),
            previous_source.artifact if preserve_artifact else SimpleNamespace(sha256=markdown_sha256),
            previous_source.namespace, previous_source.path, projected_sections,
        )
        return DraftEdit(
            previous_source, source, previous, list(projected_sections.values()), section_entities,
            preserve_artifact, metadata_only, patches, properties, embeds, generation,
        )

    def validate_draft(self, s, actor, analysis, edit, *, before=None, after=None, acknowledge=None, prepared=None):
        from .document_references import prepare_edit

        if edit.restore_revision is not None:
            return dict(edit.restore_revision.metadata_json)
        source, previous = edit.source, edit.previous
        metadata = dict(source.revision.metadata_json)
        ref_metadata = prepare_edit(
            self.service, s, actor, analysis, source, previous, edit.reference_patches,
            unchanged=edit.metadata_only, before=before, after=after, acknowledge=acknowledge, prepared=prepared,
        )
        metadata.update(ref_metadata)
        if edit.property_patches:
            from .knowledge_properties import prepare_property_edit

            metadata.update(prepare_property_edit(
                self.service, s, actor, analysis, source.entity, previous.revision, edit.chapters, edit.property_patches,
            ))
        from .document_embeds import prepare_embed_edit

        metadata.update(prepare_embed_edit(
            self.service, s, actor, analysis, source, previous, edit.embed_patches,
            reference_metadata=ref_metadata, resolver=after,
        ))
        source.revision.metadata_json = metadata
        return metadata

    def install_draft(
        self, s, actor, analysis, edit, metadata, *, change_set_id=None, pending_sources=None, input_revisions=(),
    ):
        document, old = edit.source.entity, edit.previous.revision
        markdown = edit.source.revision.content
        artifact = edit.source.artifact if edit.preserve_artifact else self._artifact(
            s, analysis, document, old, markdown, generation=edit.generation, pending_sources=pending_sources,
            input_revisions=input_revisions,
        )
        if artifact is None:
            fail("VKS_REFERENCE_INDEX_INVALID", "原始文档制品无法定位", 409)
        metadata = dict(metadata, row_version=old.metadata_json.get("row_version", 1) + 1)
        if change_set_id:
            metadata["change_set_id"] = change_set_id
        if edit.restore_revision is not None:
            metadata["restores_revision_id"] = edit.restore_revision.id
        previous_by_id = {row.entity_id: row for row in edit.old_chapters}
        old_to_new, evidence_for_revision = {}, {}
        inline_excerpts = {}
        if edit.section_entities:
            s.add_all(edit.section_entities.values())
            s.flush()
        chapters = []
        for row in edit.chapters:
            prior = previous_by_id.pop(row.entity_id, None)
            if isinstance(row, Revision):
                chapter = row
            else:
                entity = edit.section_entities.get(row.entity_id) or s.get(Entity, row.entity_id)
                chapter = self._revision(s, entity, artifact, row.name, row.content, row.locator, row.metadata_json)
            chapters.append(chapter)
            if prior and prior.id == chapter.id:
                continue
            selected = s.get(Selection, (analysis.id, chapter.entity_id))
            if selected:
                selected.entity_revision_id = chapter.id
            else:
                s.add(Selection(
                    analysis_set_id=analysis.id, entity_id=chapter.entity_id, entity_revision_id=chapter.id,
                ))
            if prior:
                old_to_new[prior.id] = chapter.id
            if edit.restore_revision is not None:
                continue
            if self.service.catalogue_writes:
                excerpt_hash = chapter.external_content_hash
                if excerpt_hash is None:
                    raw_excerpt = row.content.encode("utf-8")
                    excerpt_hash = digest(raw_excerpt)
                    if len(raw_excerpt) <= INLINE_LIMIT:
                        inline_excerpts[excerpt_hash] = raw_excerpt
                    else:
                        # A reused legacy revision can still have an inline body.
                        self.service.objects.put(s, raw_excerpt)
                excerpt = {"inline_excerpt": "", "external_excerpt_hash": excerpt_hash}
            else:
                excerpt = {"inline_excerpt": row.content}
            evidence = Evidence(
                id=uid(), project_id=document.project_id, analysis_set_id=analysis.id, artifact_id=artifact.id,
                stable_key="document-edit." + chapter.id, evidence_kind="manual", content_sha256=artifact.sha256,
                locator={
                    "relative_path": artifact.relative_path,
                    "line_start": row.locator["startLine"], "line_end": row.locator["endLine"],
                },
                **excerpt, claim="人员或授权编辑者保存的独立 Markdown 草稿章节",
            )
            s.add(evidence)
            evidence_for_revision[chapter.id] = evidence.id
        from .reading import chunks

        for group in chunks(inline_excerpts, size=200):
            self.service.objects.store_inline_batch(s, {key: inline_excerpts[key] for key in group})
        metadata = self.with_sections(s, document, artifact, chapters, metadata)
        if "reference_sidecar" in metadata and metadata["reference_sidecar"]["markdown_sha256"] != digest(markdown):
            metadata.pop("reference_sidecar")
            metadata.pop("reference_sidecar_sha256", None)
        locator = edit.source.revision.locator if edit.preserve_artifact else {"kind": "file", "path": artifact.relative_path}
        new = self._revision(s, document, artifact, edit.source.revision.name, markdown, locator, metadata)
        s.get(Selection, (analysis.id, document.id)).entity_revision_id = new.id
        old_to_new[old.id] = new.id
        for row in previous_by_id.values():
            selected = s.get(Selection, (analysis.id, row.entity_id))
            if selected:
                s.delete(selected)
        s.flush()
        self.service.audit(s, actor, document.project_id, "workspace.document.save", new.id)
        return new, chapters, old_to_new, {row.id for row in previous_by_id.values()}, evidence_for_revision

    @staticmethod
    def update_draft_relations(s, analysis, installed, *, metadata_only=False):
        old_to_new = {old: new for _, _, mappings, _, _ in installed for old, new in mappings.items()}
        removed = set().union(*(chapter_ids for _, _, _, chapter_ids, _ in installed))
        evidence = {rid: eid for _, _, _, _, rows in installed for rid, eid in rows.items()}
        affected = old_to_new.keys() | removed
        from .reading import chunks

        query = select(Relation).where(Relation.analysis_set_id == analysis.id, Relation.relation_type != "references")
        # Each direction has a covering prefix. An OR here can make SQLite
        # scan the entire analysis. A moved pair must still advance only once.
        relations = {
            relation.id: relation
            for ids in chunks(affected)
            for column in (Relation.from_revision_id, Relation.to_revision_id)
            for relation in s.scalars(query.where(column.in_(ids)))
        }
        preserved = False
        for relation in relations.values():
            old_from, old_to = relation.from_revision_id, relation.to_revision_id
            relation.from_revision_id = old_to_new.get(old_from, old_from)
            relation.to_revision_id = old_to_new.get(old_to, old_to)
            relation.row_version += 1
            if metadata_only:
                continue
            if (old_from == relation.from_revision_id and old_from not in removed and old_to not in removed
                    and relation.to_revision_id in evidence and relation.relation_type == "supported_by_section"):
                from .navigation_repair import unchanged_reference

                if unchanged_reference(s, analysis, relation, old_to, relation.to_revision_id):
                    preserved = True
                    continue
            relation.validity_status = "broken" if old_from in removed or old_to in removed else "stale"
            if relation.causal_basis == "correlated_runtime":
                relation.causal_basis = "not_established"
            extra = [evidence[rid] for rid in (relation.from_revision_id, relation.to_revision_id) if rid in evidence]
            relation.evidence_ids = list(dict.fromkeys([*relation.evidence_ids, *extra]))
        return preserved

    def save_draft(self, actor, eid, payload, version, *, session=None, validate=None, generation=None):
        from .document_references import refresh_index
        from .knowledge_maintenance_events import record_document_change

        with nullcontext(session) if session is not None else self.service.db() as s:
            document, analysis, _, old = self._selected_document(s, actor, eid, payload["analysis_set_id"])
            if analysis.state == "frozen":
                fail("VKS_STATE_CONFLICT", "已发布文档不可修改，请先创建草稿", 409)
            if old.id != payload["base_revision_id"]:
                fail("VKS_VERSION_CONFLICT", "文档修订已更新，请比较后重新保存", 412)
            self.service._version(old.metadata_json.get("row_version", 1), version)
            guarded = bool({"section_identity_map", "reference_patches", "property_patches", "embed_patches"} & payload.keys())
            expected = payload.get("expected_selection_version")
            if guarded or expected is not None:
                self.service._version(analysis.selection_version, expected)
            if validate:
                validate(s)
            if session is None and not validate:
                from .versioning.tracking import track_document

                track_document(self.service, s, analysis.project_id, analysis.id)
            edit = self.prepare_draft(s, actor, analysis, document, old, payload, generation=generation)
            metadata = self.validate_draft(s, actor, analysis, edit)
            from .versioning.models import ProjectHead

            versioned = self.service.catalogue_writes or s.get(ProjectHead, analysis.project_id) is not None
            if (versioned and generation is None and not payload.get("section_identity_map")
                    and edit.source.revision.content == old.content):
                old_fields = {key: value for key, value in old.metadata_json.items() if key != "row_version"}
                new_fields = {key: value for key, value in metadata.items() if key != "row_version"}
                unchanged_locks = set(metadata.get("locked_section_ids", [])) == set(old_fields.get("locked_section_ids", []))
                if (edit.metadata_only and new_fields == old_fields) or (
                    unchanged_locks and not (edit.reference_patches or edit.property_patches or edit.embed_patches)
                ):
                    return self._dto(s, document, old, analysis.id, sections=edit.old_chapters)
            installed = self.install_draft(s, actor, analysis, edit, metadata)
            preserved = self.update_draft_relations(s, analysis, [installed], metadata_only=edit.metadata_only)
            analysis.selection_version += 1
            empty_edit = None
            if not (metadata.get("reference_sidecar") or {}).get("declarations"):
                empty_edit = (
                    tuple((row.entity_id, row.id) for row in (old, *edit.old_chapters)),
                    tuple((row.entity_id, row.id) for row in (installed[0], *installed[1])),
                )
            refresh_index(self.service, s, analysis, empty_edit=empty_edit)
            final = s.get(Revision, s.get(Selection, (analysis.id, document.id)).entity_revision_id)
            if preserved:
                from .knowledge_prototype_review import carry_explanations

                carry_explanations(self.service, s, actor, analysis.project_id, analysis.id, [(old, final)])
            record_document_change(self.service, s, actor, analysis, revision_ids=[final.id])
            from .integration_sync import record

            record(s, analysis.project_id, "document", final.id, stable_id=document.id, scope_id=analysis.id)
            return self._dto(s, document, final, analysis.id, sections=installed[1])

    def _dto(self, s, document, revision, aid=None, *, sections=None):
        from .reading import ReadingService

        if sections is None:
            sections = self._sections(s, document, revision, aid)
        ReadingService(self.service).preload_document_bodies(s, [revision, *sections])
        return {
            "document_id": document.id,
            "entity_revision_id": revision.id,
            "content_sha256": revision.content_sha256,
            "body_sha256": revision.semantic_content_sha256 or digest(revision.content),
            "markdown": revision.content,
            "sections": [self.service.entity_dto(s, r, True) for r in sections],
            "row_version": revision.metadata_json.get("row_version", 1),
            "original_artifact_id": revision.metadata_json.get("original_artifact_id", revision.artifact_id),
            "identity_ambiguities": revision.metadata_json.get("identity_ambiguities", []),
            **({"selection_version": analysis.selection_version} if aid and (analysis := s.get(Analysis, aid)) else {}),
        }

    def read_revision(self, actor, eid, rid):
        with self.service.db() as s:
            document, revision = s.get(Entity, eid), s.get(Revision, rid)
            if not document or not revision or document.type != "document" or revision.entity_id != eid:
                fail("VKS_NOT_FOUND", "未找到文档修订", 404)
            self.service.require(s, actor, document.project_id)
            if not self.service._visible_revision(s, actor, document.project_id, revision):
                fail("VKS_NOT_FOUND", "未找到文档修订", 404)
            if not self.service._can(s, actor, document.project_id, "knowledge:edit"):
                from .models import Release

                releases = s.scalars(select(Release).where(Release.project_id == document.project_id, Release.storage_format == "legacy_manifest"))
                if not any(
                    any(x["entity_revision_id"] == rid for x in rel.manifest_json["selections"]) for rel in releases
                ):
                    fail("VKS_NOT_FOUND", "未找到文档修订", 404)
            return self._dto(s, document, revision)

    @staticmethod
    def assert_publishable(s, analysis):
        from .service import DomainError

        blockers = []
        selected_sections = {}
        for row in s.scalars(
            select(Revision)
            .join(Selection, Selection.entity_revision_id == Revision.id)
            .where(Selection.analysis_set_id == analysis.id)
        ):
            key = row.metadata_json.get("document_key")
            if key and s.get(Entity, row.entity_id).type == "section":
                selected_sections.setdefault(key, set()).add(row.id)
        for selection in s.scalars(select(Selection).where(Selection.analysis_set_id == analysis.id)):
            revision = s.get(Revision, selection.entity_revision_id)
            entity = s.get(Entity, selection.entity_id)
            if entity.type != "document":
                continue
            try:
                expected = {row.id for row in DocumentService._sections(s, entity, revision)}
                current = selected_sections.get(entity.stable_key, set())
                if expected != current:
                    blockers.append("文档修订与当前章节选择不一致：" + entity.id)
            except DomainError:
                blockers.append("文档历史章节映射存在缺口：" + entity.id)
        return blockers


def install_documents(app, service, actor, envelope, API="/api/v1"):
    """Document reads and saves are installed by the shared API."""
