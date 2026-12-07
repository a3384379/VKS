"""Build compensating graph changes from authorized immutable snapshots."""

from dataclasses import dataclass
from types import SimpleNamespace

from pydantic import ValidationError
from sqlalchemy import select

from .business_graph_contracts import BusinessGraphInput
from .business_graphs import graph_gap_key
from .graph_evolution_contracts import EvidenceTransfer, GraphChangeGroup, RevertCitation, RevertField
from .graph_evolution_projection import contains_statement, group_id
from .graph_evolution_repairs import inspect_citations, unique_passage
from .service import DomainError, canonical, sha
from .versioning.graphs import graph_revision, graph_workspace
from .versioning.models import CommitChange
from .versioning.service import VersionService
from .versioning.state_tree import StateTree

COLLECTIONS = {
    "modules": ("module", "label"), "scenarios": ("scenario", "label"), "steps": ("step", "label"),
    "transitions": ("transition", "outcome"), "data_objects": ("data_object", "label"),
    "effects": ("effect", "condition"), "impacts": ("impact", "label"), "gaps": ("gap", "question"),
    "evidence": ("evidence", "claim"),
}
ROOT_FIELDS = ("title", "default_scenario_key", "evidence_keys")
MEMBERSHIP_FIELDS = frozenset({
    "evidence_keys", "step_keys", "transition_keys", "terminal_steps", "source_effect_keys", "correlation_keys",
})
NO_VALUE = object()


def unavailable():
    return DomainError("VKS_NOT_FOUND", "未找到可读取的历史图谱修订", 404)


def _field_value(value):
    if value is NO_VALUE:
        return ""
    if isinstance(value, dict):
        return next((value[key] for key in ("claim", "action", "label", "question", "outcome", "condition") if value.get(key)), "")
    return value if isinstance(value, str) else canonical(value)


def _merge_field(field, expected, desired, current):
    if current == desired:
        return current, "already_present"
    if current == expected:
        return desired, "change"
    if field in MEMBERSHIP_FIELDS and isinstance(current, list) and set(expected) != set(desired):
        removed = set(expected) - set(desired)
        added = set(desired) - set(expected)
        result = [key for key in current if key not in removed]
        for ordinal, key in enumerate(desired):
            if key in added and key not in result:
                next_key = next((later for later in desired[ordinal + 1:] if later in result), None)
                result.insert(result.index(next_key) if next_key is not None else len(result), key)
        return result, "already_present" if current == result else "change"
    if field == "action" and all(isinstance(value, str) for value in (expected, desired, current)):
        if current.startswith(expected + "\n") and current != expected:
            return desired + current[len(expected):], "change"
        # An already removed terminal rule can have later supplements. A
        # replacement in the core text still conflicts.
        if current.startswith(desired + "\n") and expected.startswith(desired + "\n") and not contains_statement(
            current, expected[len(desired) + 1:],
        ):
            return current, "already_present"
    return current, "conflict"


def _key(graph, collection, row):
    return "gap-" + graph_gap_key(graph.graph_key, row) if collection == "gaps" else row.key


@dataclass
class Source:
    ref: str
    record: dict
    graph: BusinessGraphInput
    origin: object
    evidence_identity: dict
    source_rows: dict
    data: dict

    def records(self, collection):
        return {_key(self.graph, collection, row): value
                for row, value in zip(getattr(self.graph, collection), self.data[collection], strict=True)}

    def citation(self, key):
        original = next(item for item in self.graph.evidence if item.key == key)
        document = self.source_rows[str(original.document_revision_id)][1]
        section = self.source_rows[str(original.section_revision_id)][1]
        return RevertCitation(
            release_id=self.origin.release.id, document_label=document.name, section_label=section.name,
            section_revision_id=section.id, passage=unique_passage(document, section, original.claim),
        )


@dataclass
class RevertPlan:
    group: GraphChangeGroup
    graph: BusinessGraphInput | None
    refs: list[str]
    transfers: list[EvidenceTransfer]
    sources: list[Source]


def _source_rows(evolution, s, actor, pid, graph, origin):
    refs = {str(value) for item in graph.evidence for value in (item.document_revision_id, item.section_revision_id)}
    rows = {row.id: (entity.id, row) for entity, row in evolution._rows(s, actor, pid, origin.choices, refs)}
    if not refs <= rows.keys():
        raise unavailable()
    return rows


def read_record(evolution, s, actor, pid, tree, ref, graph_key, *, revision_id=None):
    if not ref:
        raise unavailable()
    record = tree.record(ref)
    if (record["project_id"], record["graph_key"]) != (pid, graph_key):
        raise unavailable()
    if revision_id and record["revision_id"] != str(revision_id):
        raise unavailable()
    proposal = graph_revision(evolution.service, s, pid, record)
    analysis, release, choices = evolution._release(s, actor, pid, record["release_id"])
    graph = proposal.graph
    evolution._visible(s, actor, pid, choices, graph.evidence)
    origin = SimpleNamespace(analysis=analysis, release=release, choices=choices)
    # Historical prototype locators can contain private references even when
    # the document citations are public. Check them before returning field text.
    resolve, _ = evolution.graphs.reference_resolvers(s, actor, pid, analysis, release, choices)
    if not evolution.graphs._menu_page(s, actor, pid, choices, graph.menu) or any(
        resolve(item) is None for module in graph.modules for item in module.prototype_refs
    ):
        raise unavailable()
    rows = _source_rows(evolution, s, actor, pid, graph, origin)
    identity = {item.key: (rows[str(item.document_revision_id)][0], rows[str(item.section_revision_id)][0], item.claim)
                for item in graph.evidence}
    return Source(ref, record, graph, origin, identity, rows, graph.model_dump(mode="json"))


def historical_sources(evolution, s, actor, pid, change, *, references=False, retained_refs=()):
    versions = VersionService(evolution.service)
    tree = StateTree(evolution.service.objects, s)
    if change.source_release_id:
        rid = str(change.source_release_id)
        versions.authorize_read_scope(s, actor, pid, rid)
        evolution._release(s, actor, pid, rid)
        frozen = versions._named(s, pid, rid)
        commit = versions._commit(s, pid, frozen.commit_id) if frozen.commit_id else None
    else:
        versions.authorize_read_scope(s, actor, pid, None)
        from .graph_offline_replay import replayed_source_commit

        commit = replayed_source_commit(versions, s, pid, change, retained_refs)
    root = commit.root_hash if commit else None
    if not graph_workspace(tree, pid, root):
        raise unavailable()
    source = read_record(evolution, s, actor, pid, tree, tree.find(pid, root, "graphs", change.graph_key),
                         change.graph_key, revision_id=change.source_revision_id)
    predecessor = source.record.get("previous_graph_ref")
    if change.mode == "undo" and not predecessor:
        predecessor = s.scalar(select(CommitChange.before_ref).where(
            CommitChange.project_id == pid, CommitChange.collection == "graphs", CommitChange.stable_id == change.graph_key,
            CommitChange.sequence <= commit.sequence, CommitChange.after_ref == source.ref,
        ).order_by(CommitChange.sequence.desc()).limit(1))
    wanted = read_record(evolution, s, actor, pid, tree, predecessor, change.graph_key) if (
        change.mode == "undo" and predecessor
    ) else None
    if references:
        resolve_history_impacts(evolution, s, actor, pid, tree, root, source)
        if wanted:
            resolve_history_impacts(evolution, s, actor, pid, tree, root, wanted)
    return source, wanted


def resolve_history_impacts(evolution, s, actor, pid, tree, root, source):
    # For a public saved version, never disclose a cross-module target whose
    # underlying graph and cited documents have become inaccessible.
    if source.graph.impacts:
        _, resolve = evolution.graphs.reference_resolvers(
            s, actor, pid, source.origin.analysis, source.origin.release, source.origin.choices, selection=(tree, root),
        )
        if not all(resolve(item) for item in source.graph.impacts):
            raise unavailable()


def normalize(evolution, s, actor, pid, source, target):
    from .business_graph_contracts import GraphPrototypeRef

    old = source.graph.menu
    origin_page = evolution.graphs._menu_page(s, actor, pid, source.origin.choices, old)
    if not evolution.graphs._same_menu_slot(origin_page, target.page):
        raise DomainError("VKS_INVALID_SCOPE", "历史图谱与当前原型已不是同一个菜单", 422)
    for item in source.data["modules"]:
        for ref in item["prototype_refs"]:
            if ref["page_ref"] == old.page_ref and ref["package_key"] == str(old.package_key):
                ref["page_ref"] = target.menu.page_ref
            elif ref["page_ref"]:
                original = evolution.graphs._menu_page(s, actor, pid, source.origin.choices,
                                                       GraphPrototypeRef.model_validate(ref))
                current = [page for page in evolution.graphs.previews._html_pages(
                    s, actor, pid, target.choices, package_key=ref["package_key"],
                ) if evolution.graphs._same_menu_slot(original, page)]
                if len(current) == 1:
                    ref["page_ref"] = current[0].page["page_ref"]
    source.data.update(release_id=target.release.id, manifest_sha256=target.release.manifest_sha256,
                       menu=target.menu.model_dump(mode="json"))


def _change(fields, kind, key, label, field, expected, desired, current):
    result, state = _merge_field(field, expected, desired, current)
    fields.append(RevertField(
        kind=kind, key=key, label=label, field=field, state=state,
        before=_field_value(current)[:2000], after=_field_value(desired if state == "conflict" else result)[:2000],
    ))
    return result


def _merge_row(fields, kind, key, label, expected, desired, current):
    if not all(isinstance(item, dict) for item in (expected, desired, current)):
        return _change(fields, kind, key, label, "record", expected, desired, current)
    result = dict(current)
    for name, value in desired.items():
        if expected[name] != value:
            result[name] = _change(fields, kind, key, label, name, expected[name], value, current[name])
    return result


def _merge_evidence(fields, key, expected, desired, current):
    before = expected.evidence_identity.get(key, NO_VALUE) if expected else NO_VALUE
    after = desired.evidence_identity.get(key, NO_VALUE)
    actual = current.evidence_identity.get(key, NO_VALUE) if current else NO_VALUE
    if before == after:
        return current if actual is not NO_VALUE else None
    result, state = _merge_field("citation", before, after, actual)
    fields.append(RevertField(
        kind="evidence", key=key, label=(after if after is not NO_VALUE else before)[2], field="citation",
        before=actual[2] if actual is not NO_VALUE else "", after=after[2] if after is not NO_VALUE else "", state=state,
        before_citation=current.citation(key) if actual is not NO_VALUE else None,
        after_citation=desired.citation(key) if after is not NO_VALUE else None,
    ))
    if result is NO_VALUE:
        return None
    # Keep the active anchor when it already carries the same cited fact.
    return current if result is actual else desired


def merge(current, expected, desired, fields):
    data = dict((current or desired).data)
    roots = (expected.data, desired.data, current.data) if current and expected else None
    if roots:
        for name in ROOT_FIELDS:
            before, after, actual = (part[name] for part in roots)
            if before != after:
                data[name] = _change(fields, "graph", desired.graph.graph_key, data["title"], name, before, after, actual)
    else:
        _change(fields, "graph", desired.graph.graph_key, data["title"], "record", NO_VALUE, data["title"], NO_VALUE)
    evidence_sources = {}
    for name, (kind, label) in COLLECTIONS.items():
        previous, wanted, active = (item.records(name) if item else {} for item in (expected, desired, current))
        result = {}
        order = (*wanted, *active) if expected is current else (*active, *wanted, *previous)
        for key in dict.fromkeys(order):
            before, after, actual = (rows.get(key, NO_VALUE) for rows in (previous, wanted, active))
            if name == "evidence":
                owner = _merge_evidence(fields, key, expected, desired, current)
                if owner:
                    result[key] = (active if owner is current else wanted)[key]
                    evidence_sources[key] = owner
            else:
                shown = next(value[label] for value in (actual, after, before) if value is not NO_VALUE)
                value = actual if before == after else _merge_row(fields, kind, key, shown, before, after, actual)
                if value is not NO_VALUE:
                    result[key] = value
        data[name] = list(result.values())
    if current:
        still_used = set(data["evidence_keys"])
        for name in COLLECTIONS.keys() - {"evidence", "modules"}:
            for row in data[name]:
                still_used.update(row["evidence_keys"])
        current_evidence = current.records("evidence")
        for field in fields:
            if field.kind == "evidence" and field.state == "change" and field.key in still_used and (
                field.key not in evidence_sources and field.key in current_evidence
            ):
                # A later change can reuse a citation that was first added by
                # this revision. Its dependent field still needs the citation.
                evidence_sources[field.key] = current
                data["evidence"].append(current_evidence[field.key])
                field.state = "already_present"
                field.after = field.before
                field.after_citation = field.before_citation
    return data, evidence_sources


def plan_reversion(evolution, s, actor, pid, selection, current, target, change, history):
    source, predecessor = history
    wanted = predecessor if change.mode == "undo" else source
    expected = source if change.mode == "undo" else current
    provenance = [item for item in (source, predecessor) if item]
    fields = []
    transfers = []
    graph = None
    blocked = None
    if wanted is None:
        blocked = "此修订之前没有可恢复的图谱，无法生成反向差异。"
    else:
        try:
            for item in (current, source, predecessor):
                if item:
                    normalize(evolution, s, actor, pid, item, target)
            data, owners = merge(current, expected, wanted, fields)
            if any(field.state == "conflict" for field in fields):
                raise DomainError("VKS_STATE_CONFLICT", "后续编辑已改动同一字段，请核对冲突后重新准备。", 409)
            anchors = {item.ref: inspect_citations(evolution, s, actor, pid, item.graph, item.origin, target)
                       for item in {row.ref: row for row in owners.values()}.values()}
            for index, ref in enumerate(data["evidence"]):
                owner = owners[ref["key"]]
                aligned = anchors[owner.ref][ref["key"]]
                if aligned.current is None:
                    raise DomainError("VKS_INVALID_EVIDENCE", "部分历史依据无法在目标资料保存版核对，请先补证。", 422)
                data["evidence"][index] = aligned.current.model_dump(mode="json")
                if aligned.current != aligned.original:
                    transfers.append(EvidenceTransfer(
                        origin_release_id=owner.graph.release_id, original=aligned.original, current=aligned.current,
                        previous_passage=aligned.review.previous_passage, current_passage=aligned.review.aligned_passage,
                    ))
            graph = BusinessGraphInput.model_validate(data)
            evolution.authoring._validate_links(s, actor, pid, target, graph, selection=selection)
            evolution._visible(s, actor, pid, evolution.graphs._active_choices(s, actor, pid), graph.evidence)
        except ValidationError:
            graph = None
            blocked = "反向变更将破坏当前图谱的步骤、连通性或依赖，请先处理相关字段。"
        except DomainError as error:
            if error.status not in (404, 409, 422):
                raise
            graph = None
            blocked = error.message if error.status != 404 else "部分图谱依据已无法在当前资料中读取。"
    changes = sum(field.state == "change" for field in fields)
    conflicts = sum(field.state == "conflict" for field in fields)
    group = GraphChangeGroup(
        id=group_id(change), change=change,
        step_label="反向应用历史修订" if change.mode == "undo" else "恢复历史图谱",
        document_label=source.graph.title, section_label="图谱修订",
        content_sha256=source.record["payload_hash"], before=current.graph.title if current else "工作区没有这张图谱",
        before_fingerprint=sha(canonical([str(change.source_revision_id), [field.model_dump(mode="json") for field in fields]])),
        after=f"拟修改 {changes} 项 · 冲突 {conflicts} 项",
        blocked_reason=blocked, already_present=not blocked and changes == 0,
        revert_fields=fields,
    )
    if group.already_present and current:
        graph = current.graph
    return RevertPlan(group, graph, [item.ref for item in provenance], transfers, provenance)
