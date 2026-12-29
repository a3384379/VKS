"""Authenticated graph assessments tied to the actual question and evidence used."""

from __future__ import annotations

import json
from itertools import batched
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, tuple_

from .business_graph_contracts import GraphAssessmentState
from .business_graph_supplements import GraphSupplements
from .business_graphs import BusinessGraphService
from .document_reference_contracts import LogicalKey
from .knowledge_evidence import require_current_evidence_pack, validate_evidence_ref
from .knowledge_workbench_contracts import Assessment, AssessmentQuote, OriginEvent
from .knowledge_workbench_scope import resolve_scope
from .models import Analysis, Artifact, Entity, KnowledgeOriginEvent, Project, Revision, now, uid
from .reading import ReadingService
from .service import DomainError, canonical, sha

ASSESSMENT_KIND = "knowledge_assessment"
EVALUATOR_VERSION = "vks-gap-assessment/2"
CONFIG_FIELDS = (
    "endpoint",
    "model_id",
    "protocol",
    "max_input_tokens",
    "max_output_tokens",
    "allow_external",
    "allow_source",
)


class AssessmentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    graph_release_id: UUID
    graph_key: LogicalKey
    gap_key: LogicalKey
    pack_id: UUID
    answerability: Literal["answerable", "insufficient", "conflicting", "unknown"]
    reason: str = Field(min_length=1, max_length=1500)
    quotes: list[AssessmentQuote] = Field(default_factory=list, max_length=8)
    evaluator_version: str = Field(min_length=1, max_length=96)


def _missing():
    return DomainError("VKS_TARGET_UNAVAILABLE", "当前范围无法读取此图谱判断或依据", 404)


def _stale():
    return DomainError("VKS_EVIDENCE_STALE", "图谱问题、引文或评估配置已有变化，请重新判断", 412)


def graph_question(service, s, actor, pid, graph_release_id, graph_key, gap_key, validate=None):
    """Validate writes with the same visible named graph used to authorize the question."""
    cache = s.info.setdefault("vks_maintenance_graphs", {}) if s.info.get("vks_read_only") else {}
    key = (actor, pid, graph_release_id, graph_key, validate is not None)
    if key not in cache:
        graphs = BusinessGraphService(service)
        result = GraphSupplements(graphs)._graph(s, actor, pid, graph_release_id, graph_key, contexts=validate is not None)
        if result and (selection := graphs._selected_graphs(s, actor, pid, str(graph_release_id), None)):
            # project_gaps only knows the text-derived fallback. Edited and newly
            # created questions can have a different permanent ID in this snapshot.
            from .graph_review_identity import review_selection

            tree, root = selection
            ref = tree.find(pid, root, "graphs", graph_key)
            if not ref:
                raise _missing()
            record = tree.record(ref)
            if record.get("project_id") != pid or record.get("graph_key") != graph_key:
                raise _missing()
            identities = review_selection(service, s, pid, record)["gap_ids"]
            for name, projected in result[2].items():
                if name not in identities:
                    raise _missing()
                projected.gap_id = identities[name]
        cache[key] = result
    data = cache[key]
    if not data:
        raise _missing()
    gap = data[2].get(gap_key)
    if gap is None:
        # Cross-module impacts must resolve against the entire named version.
        from .business_graph_overview import gap_overview

        overview = gap_overview(
            BusinessGraphService(service), actor, pid, graph_release_id, None,
            graph_keys={graph_key}, session=s, include_supplement_status=False, include_checklist=False,
        )
        gap = next((g for m in overview.modules if m.graph_key == graph_key for g in m.gaps if g.key == gap_key), None)
        if gap is None:
            raise _missing()
    from .document_embeds import may_have_embeds
    from .knowledge_evidence import _embed_fingerprint

    analysis, release = ReadingService(service).baseline(s, actor, pid, release_id=graph_release_id, graph=True)
    supporting = []
    for evidence in gap.evidence:
        document = _readable_revision(service, s, actor, pid, str(evidence.document_revision_id))
        section = _readable_revision(service, s, actor, pid, str(evidence.section_revision_id))
        composite = (
            _embed_fingerprint(
                service,
                s,
                actor,
                analysis,
                release,
                s.get(Entity, document.entity_id),
                document,
                section,
            )
            if may_have_embeds(document)
            else None
        )
        supporting.append(
            {
                "document_revision_id": document.id,
                "section_revision_id": section.id,
                "content_sha256": section.semantic_content_sha256,
                "claim": evidence.claim,
                "composite_content_fingerprint": composite,
            }
        )
    if not supporting:
        raise _missing()
    if validate is not None:
        validate(gap, data)
    return gap, sorted(supporting, key=canonical)


def model_fingerprint(config):
    from .business_graph_gap_ai import STRUCTURED_INSTRUCTIONS

    return sha(
        canonical(
            {key: config[key] for key in CONFIG_FIELDS if key in config}
            | {"contract": EVALUATOR_VERSION, "prompt_sha256": sha(STRUCTURED_INSTRUCTIONS)}
        )
    )


def _question_fingerprint(gap, supporting):
    return sha(canonical([gap.question, gap.missing_evidence, supporting]))


def _ref_signature(ref):
    # Selection version is a concurrency guard. A new selection can still
    # contain all the exact inputs used by a previous assessment.
    return {key: value for key, value in ref.items() if key != "source_scope"} | {
        "source_baseline": ref["source_scope"].get("release_id") or ref["source_scope"].get("analysis_set_id"),
    }


def _input_fingerprint(question, evidence, evaluator, config):
    return sha(canonical([question, [_ref_signature(ref) for ref in evidence], evaluator, config]))


def matches_model_inputs(service, s, actor, pid, receipt, gap, supporting, items, config):
    """Only reuse a current assessment for the same ordered, checked model inputs."""
    return receipt.get("actor_id") == actor.id and same_model_material(
        service, s, actor, pid, receipt, gap, supporting, items, config)


def same_model_material(service, s, actor, pid, receipt, gap, supporting, items, config):
    """Equal materials alone may veto a second send, never authorize reuse."""
    if (receipt["origin"] != "service_model" or receipt["validity"] != "current"
            or receipt["subject"]["gap_key"] != gap.key):
        return False
    question = _question_fingerprint(gap, supporting)
    model = model_fingerprint(config)
    sources = [item["source"] for item in items]
    if any(item["quote"] != item["source"].get("quote") for item in items):
        return False
    expected = _input_fingerprint(question, sources, EVALUATOR_VERSION, model)
    if receipt["input_fingerprint"] == expected:
        return True
    # A new selection can reissue revision IDs. Verify the original fingerprint
    # before comparing the authorized replacement of every input, in order.
    record = _stored_receipt(service, s, actor, pid, receipt["assessment_id"])
    original = record["used_evidence"]
    if (len(original) != len(sources) or receipt["input_fingerprint"] !=
            _input_fingerprint(question, original, EVALUATOR_VERSION, model)):
        return False
    _authorize_receipt_inputs(service, s, actor, pid, record)
    effective = []
    _current_refs(service, s, actor, pid, original, effective=effective)
    return expected == _input_fingerprint(question, effective, EVALUATOR_VERSION, model)


def _checkpoint_event(s, pid, actor, pack, receipt, origin, graph_release_id):
    aid = pack["scope"].get("analysis_set_id")
    if not aid or receipt["origin"] not in {"service_model", "external_agent"}:
        return
    s.add(
        KnowledgeOriginEvent(
            id=uid(),
            project_id=pid,
            analysis_set_id=aid,
            actor_id=actor.id,
            kind="assessment_current",
            input_sha256=receipt["input_fingerprint"],
            inputs_json={
                "assessment_id": receipt["assessment_id"],
                "graph_release_id": graph_release_id,
                "graph_key": receipt["subject"]["graph_key"],
                "gap_key": receipt["subject"]["gap_key"],
                "selection_version": pack["scope"]["selection_version"],
                "origin": origin.model_dump(mode="json") if origin else None,
            },
        )
    )


def save_assessment(
    service,
    s,
    actor,
    pid,
    request,
    *,
    model_config=None,
    run_id=None,
    origin: OriginEvent | None = None,
    used_item_ids=None,
    permission_check=None,
    review_context=None,
):
    """Register current evidence and derive provenance from the authenticated entry point."""
    service.require(s, actor, pid, "knowledge:edit")
    # Use the graph publisher's project lock so independent receipts and the
    # judgment's observed receipt frontier have one transactional order.
    if s.bind.dialect.name != "sqlite":
        s.scalar(select(Project.id).where(Project.id == pid).with_for_update())
    graph_release_id = request["graph_release_id"]
    gap, supporting = graph_question(service, s, actor, pid, graph_release_id, request["graph_key"], request["gap_key"])
    pack = require_current_evidence_pack(service, s, actor, pid, request["pack_id"])
    items = {
        item["item_id"]: item for item in pack["items"] if used_item_ids is None or item["item_id"] in used_item_ids
    }
    if permission_check is not None:
        permission_check(s, gap, supporting, items)
    quotes = request.get("quotes", [])
    chosen = []
    for citation in quotes:
        item = items.get(citation["item_id"])
        if citation["pack_id"] != pack["pack_id"] or item is None or citation["quote"] not in item["quote"]:
            raise DomainError("VKS_INVALID_EVIDENCE", "引文必须逐字来自本次证据包的可读片段", 422)
        chosen.append(item["source"])
    if request["answerability"] == "answerable" and not chosen:
        raise DomainError("VKS_INVALID_EVIDENCE", "可回答判断需要原文引文", 422)
    if request["answerability"] == "conflicting" and len({citation["item_id"] for citation in quotes}) < 2:
        raise DomainError("VKS_INVALID_EVIDENCE", "冲突判断需要至少两条原文引文", 422)
    evidence = [item["source"] for item in items.values()]
    question = _question_fingerprint(gap, supporting)
    evaluator = EVALUATOR_VERSION if model_config is not None else request["evaluator_version"]
    model = model_fingerprint(model_config) if model_config is not None else None
    input_fingerprint = _input_fingerprint(question, evidence, evaluator, model)
    assessment_source = "service_model" if model_config is not None else "manual" if actor.human else "external_agent"
    record = Assessment(
        assessment_id=uid(),
        origin=assessment_source,
        subject={"graph_key": request["graph_key"], "gap_key": request["gap_key"]},
        input_fingerprint=input_fingerprint,
        answerability=request["answerability"],
        validity="current",
        reason=request["reason"],
        quotes=quotes,
        evidence_refs=chosen,
        evaluator_version=evaluator,
        model_config_fingerprint=model,
        actor_id=actor.id,
        run_id=run_id or uid(),
        created_at=now(),
    ).model_dump(mode="json")
    data = {
        "version": 1,
        "receipt": record,
        "graph_release_id": graph_release_id,
        "question": question,
        "input_scope": pack["scope"],
        "used_evidence": evidence,
        **({"review_context": review_context} if review_context else {}),
        "supporting": supporting,
    }
    raw = canonical(data).encode()
    digest = service._put_object(raw)
    aid = pack["scope"].get("analysis_set_id")
    s.add(
        Artifact(
            id=record["assessment_id"],
            project_id=pid,
            snapshot_id=graph_release_id,
            relative_path=f"assessments/{record['assessment_id']}.json",
            sha256=digest,
            size_bytes=len(raw),
            kind=ASSESSMENT_KIND,
            media_type="application/json",
            sensitivity="internal",
            object_key=digest,
            metadata_json={
                "analysis_set_id": aid,
                "graph_key": request["graph_key"],
                "gap_key": request["gap_key"],
                "origin": assessment_source,
                "fingerprint": input_fingerprint,
            },
        )
    )
    _checkpoint_event(s, pid, actor, pack, record, origin, graph_release_id)
    service.audit(s, actor, pid, "knowledge.assessment.create", record["assessment_id"])
    return record


def submit_assessment(service, actor, pid, form, key):
    with service.db() as s:
        service.require(s, actor, pid, "knowledge:edit")
        supplied = form.model_dump(mode="json")
        result = service.idem(
            s,
            actor,
            pid,
            "knowledge.assessment.submit",
            key,
            supplied,
            lambda: save_assessment(service, s, actor, pid, supplied),
        )
        return _project_receipt(service, s, actor, pid, result["assessment_id"])


def _prefetch_equivalents(reading, s, pid, visible, refs, quotes):
    """Warm candidate pairs only from selections already read in this snapshot."""
    selections = s.info.get("vks_selection_maps", {})
    if not selections or not refs:
        return []
    rows = {row.id: row for row in visible}
    targets = set()
    for ref in refs:
        baseline = ref.get("source_scope")
        if not isinstance(baseline, dict) or baseline.get("project_id") != pid or ref.get("scope_relation") != "root":
            continue
        aid = baseline.get("analysis_set_id")
        choices = selections.get(aid) if isinstance(aid, str) else None
        doc = rows.get(ref["document_revision_id"])
        old = rows.get(ref.get("section_revision_id"))
        if not choices or not doc or not old or doc.entity_id != ref.get("document_id"):
            continue
        current, chapter = choices.get(doc.entity_id), choices.get(old.entity_id)
        if current and chapter and (current, chapter) != (doc.id, old.id):
            targets.update((current, chapter))
            quotes.update((old.id, chapter))
    return reading.revision_rows(s, targets - rows.keys(), metadata_only=True) if targets else []


def prefetch_receipts(service, s, actor, pid, ids, *, check_quotes=False):
    """Warm this snapshot only. Each projection still authorizes all inputs."""
    from .graph_read_facts import active
    from .object_store import ObjectCatalog
    from .reading import ReadingService, lookup_batches

    if not s.info.get("vks_read_only") or not service._can(s, actor, pid, "knowledge:read"):
        return
    facts = active(s, pid)
    for batch in lookup_batches(s, set(ids)):
        artifacts = s.scalars(select(Artifact).where(
            Artifact.project_id == pid, Artifact.kind == ASSESSMENT_KIND, Artifact.id.in_(batch)
        )).all()
        if not artifacts:
            continue
        s.scalars(select(ObjectCatalog).where(ObjectCatalog.hash.in_(
            {a.object_key for a in artifacts}
        ))).all()
        revisions, releases, quotes = set(), set(), set()
        refs = []
        for artifact in artifacts:
            try:
                record = _stored_receipt(service, s, actor, pid, artifact.id)
                revisions.update(_receipt_revisions(record))
                releases.add(record["graph_release_id"])
                if check_quotes:
                    quotes.update(ref.get("section_revision_id") or ref["document_revision_id"]
                                  for ref in record["used_evidence"] if ref.get("source_span"))
                    refs.extend(record["used_evidence"])
            except (DomainError, KeyError, TypeError):
                # Only surface errors for receipts actually projected.
                continue
        reading = ReadingService(service)
        rows = reading.revision_rows(s, revisions, metadata_only=True)
        if check_quotes:
            from .documents import DocumentService

            visible = [row for row in rows if row.project_id == pid and service._visible_revision(s, actor, pid, row)]
            candidates = _prefetch_equivalents(reading, s, pid, visible, refs, quotes)
            visible.extend(row for row in candidates
                           if row.project_id == pid and service._visible_revision(s, actor, pid, row))
            reading.preload_reference_metadata(s, visible)
            DocumentService.prefetch_section_members(s, ((s.get(Entity, row.entity_id), row) for row in visible))
            # Legacy documents without a declaration sidecar need a content
            # check for embeds. Load their catalog rows with the cited quotes.
            reading.preload_document_bodies(s, (
                row for row in visible if row.id in quotes or (
                    row.metadata_json.get("section_revision_ids") is not None
                    and row.metadata_json.get("reference_sidecar", {}).get("declarations") is None
                )
            ))
        if facts and (missing := releases - facts.releases.keys()):
            facts.prepare_history(s, missing, selections=False)


def _stored_receipt(service, s, actor, pid, assessment_id):
    service.require(s, actor, pid, "knowledge:read")
    artifact = s.get(Artifact, assessment_id)
    if not artifact or artifact.project_id != pid or artifact.kind != ASSESSMENT_KIND:
        raise _missing()
    try:
        raw = service.read_artifact(artifact)
        if len(raw) != artifact.size_bytes or sha(raw) != artifact.sha256:
            raise ValueError("Invalid stored digest")
        saved = json.loads(raw)
        subject = {key: artifact.metadata_json.get(key) for key in ("graph_key", "gap_key")}
        if (saved["version"] != 1 or saved["receipt"]["assessment_id"] != assessment_id
                or saved["receipt"]["subject"] != subject or saved["graph_release_id"] != artifact.snapshot_id):
            raise ValueError("Invalid stored receipt")
        return saved
    except (OSError, ValueError, KeyError) as error:
        raise DomainError("VKS_INTEGRITY_ERROR", "图谱判断摘要不匹配", 409) from error


def _readable_revision(service, s, actor, pid, revision_id):
    row = s.get(Revision, revision_id)
    if not row or not service._visible_revision(s, actor, pid, row):
        raise _missing()
    return row


def _current_refs(service, s, actor, pid, refs, *, effective=None, failures=None, collect_all=False):
    """In snapshot mode keep independent, verified mappings even if another input is stale.

    Model reuse and decision paths always fail fast and never see partial effective inputs.
    """
    from .assessment_inheritance import equivalent_ref
    from .knowledge_evidence import _selected_scope

    scopes = {}
    selections = s.info.setdefault("vks_evidence_scope", {}) if s.info.get("vks_read_only") else {}
    mapped = set()
    for original in refs:
        ref = original
        baseline = original["source_scope"]
        try:
            if aid := baseline.get("analysis_set_id"):
                if aid not in scopes:
                    _, _, scopes[aid] = resolve_scope(service, s, actor, pid, {"analysis_set_id": aid})
                ref = dict(original, source_scope=scopes[aid])
                _, _, choices = _selected_scope(service, s, actor, pid, scopes[aid], selections)
                ref = equivalent_ref(service, s, actor, pid, choices, ref)
            validate_evidence_ref(service, s, actor, pid, ref, scopes=selections)
        except DomainError as error:
            if failures is None or effective is not None or error.code not in {
                "VKS_TARGET_UNAVAILABLE", "VKS_NOT_FOUND", "VKS_EVIDENCE_STALE", "VKS_INVALID_INPUT",
            }:
                raise
            if "evidence_changed" not in failures:
                failures.append("evidence_changed")
            if not collect_all:
                break
            continue
        old = original["document_revision_id"], original.get("section_revision_id")
        new = ref["document_revision_id"], ref.get("section_revision_id")
        if old != new:
            mapped.add((*old, *new))
        if effective is not None:
            effective.append(ref)
    return [list(pair) for pair in sorted(mapped)]


def _authorize_receipt_inputs(service, s, actor, pid, record):
    scopes = [ref["source_scope"] for ref in record["used_evidence"]]
    if record.get("input_scope"):
        scopes.append(record["input_scope"])
    checked = set()
    for baseline in scopes:
        if baseline["project_id"] != pid:
            raise _missing()
        aid, rid = baseline.get("analysis_set_id"), baseline.get("release_id")
        if (aid, rid) in checked:
            continue
        checked.add((aid, rid))
        if aid:
            analysis = s.get(Analysis, aid)
            if not analysis or analysis.project_id != pid or not service._can(s, actor, pid, "knowledge:edit"):
                raise _missing()
        else:
            _, release, _ = resolve_scope(service, s, actor, pid, {"release_id": rid})
            if release.manifest_sha256 != baseline["manifest_sha256"]:
                raise _missing()
    ids = _receipt_revisions(record)
    return tuple(_readable_revision(service, s, actor, pid, rid) for rid in sorted(ids))


def _receipt_revisions(record):
    return {
        rid
        for item in [*record["supporting"], *record["used_evidence"]]
        for rid in (item["document_revision_id"], item.get("section_revision_id"))
        if rid
    }


def _receipt_question(service, s, actor, pid, record, validate=None):
    receipt = record["receipt"]
    try:
        return graph_question(
            service,
            s,
            actor,
            pid,
            record["graph_release_id"],
            receipt["subject"]["graph_key"],
            receipt["subject"]["gap_key"],
            validate,
        )
    except DomainError as error:
        if error.code in {"VKS_NOT_FOUND", "VKS_TARGET_UNAVAILABLE", "VKS_SAVED_SCOPE_REQUIRED", "VKS_FORBIDDEN"}:
            raise _missing() from error
        raise


def _history_owner(service, s, actor, pid):
    return (actor.human and actor.id == service.owner_id
            and service._can(s, actor, pid, "source:read") and service._can(s, actor, pid, "trace:read"))


def authorize_history_ids(service, s, actor, pid, ids):
    """Warm bounded groups, preserving order and every individual authorization."""
    for batch in batched(ids, 64):
        if len(batch) > 1 and s.info.get("vks_read_only"):
            prefetch_receipts(service, s, actor, pid, batch, check_quotes=not _history_owner(service, s, actor, pid))
        for assessment_id in batch:
            authorize_history_id(service, s, actor, pid, assessment_id)


def authorize_history_id(service, s, actor, pid, assessment_id):
    """Project a receipt identifier without recomputing answer freshness for a full-access owner."""
    if not _history_owner(service, s, actor, pid):
        require_current_assessment(service, s, actor, pid, assessment_id, current=False)
        return
    from .versioning.service import VersionService

    record = _stored_receipt(service, s, actor, pid, assessment_id)
    versions = VersionService(service)
    versions.authorize_read_scope(s, actor, pid, record["graph_release_id"])
    versions._named(s, pid, record["graph_release_id"])
    _authorize_receipt_inputs(service, s, actor, pid, record)


def input_revisions(service, s, actor, pid, assessment_id):
    """Return exact authorized inputs for an assessment-derived revision."""
    record = _stored_receipt(service, s, actor, pid, assessment_id)
    _receipt_question(service, s, actor, pid, record)
    return _authorize_receipt_inputs(service, s, actor, pid, record)


def _project_receipt(service, s, actor, pid, assessment_id, *, mapped=None, reasons=None, for_write=False):
    from .business_graph_gap_ai import gap_model_config

    record = _stored_receipt(service, s, actor, pid, assessment_id)
    receipt = record["receipt"]
    _authorize_receipt_inputs(service, s, actor, pid, record)
    if for_write:
        if (receipt["validity"] != "current" or receipt["origin"] not in {"service_model", "external_agent"}
                or receipt["answerability"] != "answerable"):
            raise _stale()
        effective = []
        replacements = _current_refs(service, s, actor, pid, record["used_evidence"], effective=effective)

        def authorize(gap, named):
            _check_write_authority(service, s, actor, pid, record, gap, named, effective)

        gap, supporting = _receipt_question(service, s, actor, pid, record, authorize)
    else:
        gap, supporting = _receipt_question(service, s, actor, pid, record)
    # An assessment can fail several independent guards. Preserve the original
    # receipt and report only coarse causes, never model settings or source IDs.
    failures = []
    if _question_fingerprint(gap, supporting) != record["question"]:
        failures.append("assessment_input_changed")
    if not for_write:
        replacements = _current_refs(
            service, s, actor, pid, record["used_evidence"], failures=failures, collect_all=mapped is not None,
        )
    if mapped is not None:
        mapped.extend(replacements)
    if receipt["origin"] == "service_model":
        fingerprints = s.info.setdefault("vks_receipt_models", {}) if s.info.get("vks_read_only") else {}
        key = actor, pid
        try:
            if key not in fingerprints:
                fingerprints[key] = model_fingerprint(gap_model_config(service, actor, pid, session=s))
            if fingerprints[key] != receipt["model_config_fingerprint"]:
                failures.append("model_changed")
        except DomainError as error:
            if error.code not in {"VKS_MODEL_NOT_CONFIGURED", "VKS_INVALID_INPUT"}:
                raise
            failures.append("model_unavailable")
    if failures:
        if reasons is not None:
            reasons[assessment_id] = failures
        return dict(receipt, validity="stale")
    return receipt


def read_assessment(service, actor, pid, assessment_id):
    with ReadingService(service).db() as s:
        return _project_receipt(service, s, actor, pid, assessment_id)


def _check_write_authority(service, s, actor, pid, saved, gap, named, effective):
    """Recheck at document planning and apply, including after another batch item."""
    from .assessment_inheritance import _latest_pin, review_index, review_pins
    from .maintenance_evidence import validate_named_answer, validate_prepared_answer

    receipt = saved["receipt"]
    rid = receipt["assessment_id"]
    graph, key = (receipt["subject"][field] for field in ("graph_key", "gap_key"))
    if not _latest_pin(s, pid, graph, key, {"assessment_id": rid}):
        raise _stale()
    aid = saved["input_scope"].get("analysis_set_id")
    if receipt["origin"] == "service_model" and receipt["actor_id"] != actor.id:
        raise _stale()
    graphs = BusinessGraphService(service)
    selected = graphs._selected_graphs(s, actor, pid, None, aid) if aid else None
    if not selected:
        if not validate_named_answer(service, s, actor, pid, gap, saved, effective, named):
            raise _stale()
        return
    tree, root = selected
    ref = tree.find(pid, root, "graphs", graph)
    if not ref:
        raise _stale()
    record = tree.record(ref)
    pin = review_pins(review_index(tree, pid, root), record).get("assessment_pins", {}).get(key)
    if not pin and record.get("gap_reviews", {}).get(key) == "proof_changed":
        # A read-only historical link is just as restrictive before the
        # maintenance task persists it. Never authorize from a prior proof.
        from .assessment_inheritance import predecessor_pins

        pin = predecessor_pins(service, s, actor, pid, record).get(key)
    if (not gap.gap_id or record.get("gap_ids", {}).get(key) != gap.gap_id
            or key in record.get("gap_judgments", {}) or key in record.get("gap_invalidations", {})
            or (pin and pin["assessment_id"] == rid and (pin.get("history_only") or pin.get("expanded_inputs")))):
        raise _stale()
    if receipt["origin"] == "service_model":
        from .graph_gap_review import GapReview, gap_model_config, prepare
        from .graph_review_comparison import context_hash

        config = gap_model_config(service, actor, pid, background=True, session=s)
        form = GapReview(analysis_set_id=aid, graph_key=graph, gap_ids=[gap.gap_id])
        prepared = prepare(graphs, s, actor, pid, form, config)
        item = prepared[2].get(key)
        if not item or saved.get("review_context") != context_hash(item, gap.gap_id, prepared[0][key][:3]):
            raise _stale()
        index = prepared[3][key]
        for name, pos in index.inputs.items():
            if pos >= len(effective):
                raise _stale()
            source = effective[pos]
            if (source["scope_relation"] != "root" or source["source_scope"].get("analysis_set_id") != aid
                    or (source["document_revision_id"], source.get("section_revision_id")) != index.revisions[name]
                    or source.get("quote") != index.excerpts[pos]):
                raise _stale()
        if not validate_prepared_answer(service, s, actor, pid, gap, saved, effective, prepared):
            raise _stale()
    elif not validate_named_answer(service, s, actor, pid, gap, saved, effective, named):
        raise _stale()


def require_current_assessment(service, s, actor, pid, assessment_id, *, target=None, current=True):
    receipt = _project_receipt(service, s, actor, pid, assessment_id, for_write=current)
    if current and receipt["validity"] != "current":
        raise _stale()
    if target is not None:
        keys = ("document_revision_id", "section_revision_id", "content_sha256", "composite_content_fingerprint")
        if not any(all(ref.get(field) == target.get(field) for field in keys) for ref in receipt["evidence_refs"]):
            raise _stale()
    return receipt


def latest_assessments(service, s, actor, pid, subjects, mappings=None, reasons=None, active=()):
    """Never promote a superseded answer in a managed workspace.

    An exact historical release can still show its latest readable receipt.
    Its permissions may legitimately exclude later draft-only materials.
    """
    from .assessment_inheritance import _latest_pin

    graph = Artifact.metadata_json["graph_key"].as_string()
    gap = Artifact.metadata_json["gap_key"].as_string()
    subject_key = tuple_(Artifact.snapshot_id, graph, gap)
    position = tuple_(Artifact.created_at, Artifact.id)
    found = {}
    for batch in batched(dict.fromkeys(subjects), 128):
        pending = set(batch)
        before = None
        while pending:
            query = select(Artifact.id, Artifact.created_at, Artifact.snapshot_id, graph, gap).where(
                Artifact.project_id == pid,
                Artifact.kind == ASSESSMENT_KIND,
                Artifact.snapshot_id.in_({key[0] for key in pending}),
                subject_key.in_(pending),
            )
            if before:
                query = query.where(position < before)
            rows = s.execute(query.order_by(Artifact.created_at.desc(), Artifact.id.desc()).limit(64)).all()
            # Only the first row of an active subject can pass the barrier.
            # Keep every candidate for historical releases in descending order.
            candidates = []
            seen = set()
            for row in rows:
                key = tuple(row[2:])
                if key in active:
                    if key in seen:
                        continue
                    seen.add(key)
                    if not _latest_pin(s, pid, key[1], key[2], {"assessment_id": row.id}):
                        pending.remove(key)
                        continue
                candidates.append(row)
            if (facts := s.info.get("vks_graph_read_facts")) and facts.project == pid:
                facts.prepare_graphs(service, s, {(row[2], row[3]) for row in candidates})
            prefetch_receipts(service, s, actor, pid, (row[0] for row in candidates), check_quotes=True)
            for rid, _, release_id, graph_key, gap_key in candidates:
                key = (release_id, graph_key, gap_key)
                if key in pending:
                    try:
                        mapped = [] if mappings is not None else None
                        found[key] = _project_receipt(service, s, actor, pid, rid, mapped=mapped, reasons=reasons)
                        if mappings is not None:
                            mappings[rid] = mapped
                    except DomainError as error:
                        if error.code != "VKS_TARGET_UNAVAILABLE":
                            raise
                        if key in active:
                            pending.remove(key)
                    else:
                        pending.remove(key)
            if len(rows) < 64:
                break
            before = (rows[-1].created_at, rows[-1].id)
    return found


def project_assessment_states(service, s, actor, pid, targets, mappings=None):
    # Workspace judgments are bound to the actual graph and its selected sources.
    by_key = {
        (target.release.id, target.graph_key, gap.key): gap
        for target in targets for gap in target.gaps if gap.assessment_state is None
        # Missing or inaccessible judgment inputs do not authorize fallback
        # to a different evaluation sharing only the graph and question key.
        and not (getattr(target, "workspace_graph", None) and gap.key in target.workspace_graph[1].get("gap_judgments", {}))
    }
    reasons = {}
    active = {(target.release.id, target.graph_key, gap.key) for target in targets
              if getattr(target, "workspace_graph", None) for gap in target.gaps}
    assessments = latest_assessments(service, s, actor, pid, by_key, mappings, reasons, active)
    from .assessment_inheritance import pinned_receipt, predecessor_pins

    pending = []
    for target in targets:
        if not getattr(target, "workspace_graph", None):
            continue
        pins = target.workspace_graph[1].get("assessment_pins", {})
        if any(
            g.key not in pins and
            (target.release.id, target.graph_key, g.key) in by_key
            and (target.release.id, target.graph_key, g.key) not in assessments for g in target.gaps
        ):
            recovered = predecessor_pins(service, s, actor, pid, target.workspace_graph[1], target.workspace_graph[0])
            pins = {**recovered, **pins}
        for gap in target.gaps:
            key = target.release.id, target.graph_key, gap.key
            if key in by_key and key not in assessments and gap.key in pins:
                pending.append((key, pins[gap.key]))
    if len(pending) > 1:
        prefetch_receipts(service, s, actor, pid, (pin["assessment_id"] for _, pin in pending), check_quotes=True)
    for key, pin in pending:
        if key in assessments:
            continue
        prior = pinned_receipt(service, s, actor, pid, key[1], key[2], pin,
                               frozen=False, mappings=mappings, reasons=reasons)
        if prior:
            assessments[key] = prior
    for key, assessment in assessments.items():
        by_key[key].assessment_state = GraphAssessmentState(
            stale_reasons=reasons.get(assessment["assessment_id"], []),
            **{
                field: assessment[field]
                for field in (
                    "assessment_id",
                    "origin",
                    "answerability",
                    "validity",
                )
            }
        )


def project_legacy_states(gaps):
    """Only the final closed status can lack an assessment's provenance."""
    for gap in gaps:
        if gap.assessment_state is None and gap.status == "已核实":
            gap.assessment_state = GraphAssessmentState(origin="legacy", answerability="unknown", validity="unknown")
