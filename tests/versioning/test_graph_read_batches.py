"""Snapshot-local graph reads must preserve authorization and historical identity."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, load_only
from vks_api import graph_gap_rules as rules
from vks_api import knowledge_assessments as receipts
from vks_api.business_graph_contracts import GraphEvidence, GraphEvidenceInput
from vks_api.graph_progress_evidence import project_evidence
from vks_api.models import Artifact, Entity, Revision, document_structure
from vks_api.object_store import ObjectCatalog
from vks_api.prototype_previews import PrototypePreviews
from vks_api.reading import ReadingService
from vks_api.service import Service


@pytest.fixture
def database():
    engine = create_engine("sqlite://")
    try:
        for model in (Artifact, Entity, Revision, ObjectCatalog):
            model.__table__.create(engine)
        yield engine
    finally:
        engine.dispose()


def artifact(key, gap, timestamp, release="r"):
    return Artifact(
        id=key, project_id="p", snapshot_id=release, relative_path=key,
        sha256="a" * 64, object_key="a" * 64, size_bytes=1, created_at=str(timestamp).zfill(4),
        kind=receipts.ASSESSMENT_KIND, metadata_json={"graph_key": "graph", "gap_key": gap},
    )


def test_receipt_page_skips_superseded_inputs_but_preserves_history_and_barriers(database, monkeypatch):
    with Session(database) as s:
        # The newest 64 rows leave another subject pending on the next page.
        s.add_all(artifact(f"hidden-{n}", "hidden", 100 + n) for n in range(65))
        s.add_all([
            artifact("active", "active", 55), artifact("older", "active", 54),
            artifact("tied-a", "tied", 50), artifact("tied-b", "tied", 50),
            artifact("later", "other", 40, "different"), artifact("prior", "other", 35),
            artifact("restricted", "history", 20), artifact("readable", "history", 19),
        ])
        s.commit()

    warmed, projected = [], []

    def project(service, s, actor, pid, rid, **kwargs):
        projected.append(rid)
        if rid in {"hidden-64", "restricted"}:
            raise receipts._missing()
        return rid

    def prefetch(service, s, actor, pid, ids, *, check_quotes):
        assert check_quotes
        warmed.extend(ids)

    monkeypatch.setattr(receipts, "_project_receipt", project)
    monkeypatch.setattr(receipts, "prefetch_receipts", prefetch)
    keys = {gap: ("r", "graph", gap) for gap in ("hidden", "active", "tied", "other", "history")}
    with Session(database, info={"vks_read_only": True}) as s:
        result = receipts.latest_assessments(
            None, s, None, "p", keys.values(), active=set(keys.values()) - {keys["history"]},
        )
    assert result == {keys["active"]: "active", keys["history"]: "readable"}
    assert warmed == projected == ["hidden-64", "active", "restricted", "readable"]


@pytest.mark.parametrize("count", [500, 501])
def test_batch_keeps_direct_artifact_checks_at_join_boundary(database, count):
    rows = [f"r{i}" for i in range(count)]
    with Session(database) as s:
        source = artifact("source", "test", 0)
        source.kind = "document"
        source.metadata_json = {"requires_source_read": True}
        s.add(source)
        for rid in rows:
            s.add(Entity(id=rid, stable_key=rid, type="section", project_id="p"))
            s.add(Revision(
                id=rid, entity_id=rid, project_id="p", artifact_id="source", name=rid,
                content_sha256="b" * 64, semantic_content_sha256="c" * 64,
                metadata_json={"reference_sidecar": {"complete": True}}, locator={"chapter": rid},
            ))
        s.commit()
    queries = []
    event.listen(database, "before_cursor_execute", lambda c, cur, sql, *args: queries.append(sql))
    info = {
        "vks_read_batch": True, "vks_read_only": True, "vks_skip_provenance_prefetch": True,
        "vks_graph_read_facts": SimpleNamespace(releases={"r": True}),
    }
    service = SimpleNamespace(_can=lambda s, actor, pid, scope: actor == "owner")
    with Session(database, info=info) as s:
        loaded = ReadingService(service).revision_rows(s, rows)
        assert {r.id for r in loaded} == set(rows)
        assert all(r.metadata_json["reference_sidecar"]["complete"] for r in loaded)
        assert all(Service._visible_revision(service, s, "owner", "p", r) for r in loaded)
        assert not any(Service._visible_revision(service, s, "reader", "p", r) for r in loaded)
        assert len(queries) == (1 if count == 500 else 2)
        assert ("JOIN artifact" in queries[0]) == (count == 500)
        assert loaded[-1].locator == {"chapter": loaded[-1].id}


def test_merged_legacy_evidence_does_not_join_on_module_local_keys():
    doc = uuid4()
    refs = {
        name: GraphEvidenceInput(key="local", claim=name, document_revision_id=doc,
                                 section_revision_id=uuid4(), content_sha256="a" * 64)
        for name in ("first", "second", "hidden", "indexed")
    }
    rows = {str(doc): SimpleNamespace(kind="document", status="", name="doc", entity_id="doc")}
    for name, ref in refs.items():
        rows[str(ref.section_revision_id)] = SimpleNamespace(
            kind="section", status="", name=name, digest=ref.content_sha256, entity_id=name,
        )
    facts = SimpleNamespace(project="p", witnesses={str(doc): {str(refs["indexed"].section_revision_id)}},
                            new_evidence=set())

    def verify(s, candidates, sources):
        assert {ref.claim for ref in sources} == {"first", "second", "hidden"}
        return {
            ref.key: GraphEvidence(**ref.model_dump(exclude={"content_sha256"}), label=ref.claim, document_label="doc")
            for ref in sources if ref.claim != "hidden"
        }

    graphs = SimpleNamespace(links=SimpleNamespace(_visible_rows=lambda *args, **kwargs: []), _project_evidence=verify)
    result = project_evidence(graphs, SimpleNamespace(info={"vks_read_only": True}), None, "p", refs, rows, facts)
    assert set(result) == {"first", "second", "indexed"}
    for name, (_, section, evidence) in result.items():
        assert (section, evidence.label, evidence.key) == (name, name, "local")
        assert evidence.section_revision_id == refs[name].section_revision_id
    assert len(facts.new_evidence) == 2


def test_menu_filter_keeps_duplicates_and_never_publishes_a_partial_package(monkeypatch):
    previews = PrototypePreviews.__new__(PrototypePreviews)
    package = {"id": "pkg", "sha256": "a" * 64, "format": "html"}
    previews.links = SimpleNamespace(_packages=lambda *args, **kwargs: [package])
    monkeypatch.setattr(previews, "_package_visible", lambda s, actor, *args: actor == "owner")
    pages = [{"page_ref": ref, "frame_path": [i]} for i, ref in enumerate(("left", "right", "right"))]
    monkeypatch.setattr(previews, "_registered_pages", lambda s, package: pages)
    session, targets = SimpleNamespace(info={"vks_read_only": True}), {}

    def read(actor, ref):
        return list(previews._html_pages(session, actor, "p", {}, page_ref=ref, shared_targets=targets))

    matches = read("owner", "right")
    assert [row.page["frame_path"] for row in matches] == [[1], [2]]
    assert not targets
    assert len(read("owner", None)) == 3
    assert not read("reader", "right") and not read("owner", "missing")


@pytest.mark.parametrize("quote,passage", [
    ("允许仓库查询", "禁止通过仓库编号查询库存"),
    ("允许通过仓库编号查询库存", "禁止仓库查询"),
    ("允许释放库存", "禁止释放库存"),
    ("退款上限为10元", "退款上限为20元"),
])
def test_rule_shortlist_preserves_instruments_bounds_and_first_witness(quote, passage):
    pair = rules.find_conflict(["允许打印清单", quote, quote], [passage, passage], paths=["first", "second"])
    assert pair and (pair[0].index, pair[1].index, pair[1].path) == (1, 0, "first")


@pytest.mark.parametrize("prefix", ["按", "依据", "使用", "通过", "根据"])
def test_mixed_instrument_witnesses_keep_original_order(prefix):
    expanded = f"允许{prefix}仓库编号查询库存"
    compact = "允许仓库查询"
    for first, second in [(expanded, compact), (compact, expanded)]:
        match = rules.find_conflict(["允许打印", first, second], ["禁止仓库查询"])
        assert match and (match[0].index, match[0].text) == (1, first)


def test_graph_structure_never_replaces_canonical_metadata(database):
    from vks_api.document_embeds import may_have_embeds
    from vks_api.documents import DocumentService

    meta = {
        "section_revision_ids": ["chapter"], "section_count": 1, "status": "removed",
        "reference_native_anchors": {"a": ["b"]},
        "reference_sidecar": {"declarations": [{"href": "vks:embed/wiki/example"}]},
    }
    with Session(database) as s:
        for rid in ("doc", "other"):
            s.add(Entity(id=rid, stable_key=rid, type="document", project_id="p"))
            s.add(Revision(
                id=rid, entity_id=rid, project_id="p", name=rid, content_sha256="a" * 64,
                semantic_content_sha256="b" * 64, metadata_json=meta,
            ))
        s.commit()
    queries = []
    event.listen(database, "before_cursor_execute", lambda c, cur, sql, *args: queries.append(sql))
    info = {"vks_read_batch": True, "vks_read_only": True, "vks_graph_read_facts": SimpleNamespace(releases={"r": True})}
    with Session(database, info=info) as s:
        reading = ReadingService(None)
        rows = reading.revision_rows(s, ["doc", "other"], graph_documents=True)
        count = len(queries)
        assert len(rows) == 2
        for row in rows:
            shape = document_structure(row)
            assert shape["status"] == "removed" and "reference_native_anchors" not in shape
            assert DocumentService._membership_mapping(s.get(Entity, row.entity_id), row)[0] == ["chapter"]
            assert "metadata_json" not in vars(row)
        assert len(queries) == count
        reading.preload_reference_metadata(s, rows)
        assert all(may_have_embeds(row) and row.metadata_json == meta for row in rows)
        assert len(queries) == count + 1
        assert not s.dirty
    with Session(database) as s:
        # Partial ORM loads outside the graph batch must never try to load a
        # query expression as a column or skip reference and embed checks.
        doc = s.scalar(select(Revision).where(Revision.id == "doc").options(load_only(Revision.id)))
        assert document_structure(doc) == meta
        s.expire(doc)
        assert may_have_embeds(doc)


def test_read_batch_includes_legacy_rule_context_without_unrelated_questions():
    from vks_api.business_graphs import graph_gap_key
    from vks_api.graph_review_validation import review_input_keys

    first, other = [
        SimpleNamespace(target_key="module", question=key, missing_evidence=[], evidence_keys=[key])
        for key in ("proof", "unrelated")
    ]
    graph = SimpleNamespace(
        graph_key="module", gaps=[first, other], evidence_keys=["context"], menu=SimpleNamespace(label="Menu"),
        default_scenario_key="default", steps=[], transitions=[], effects=[], impacts=[], data_objects=[], scenarios=[],
    )
    key = graph_gap_key(graph.graph_key, first)
    assert review_input_keys(graph, {}) == set()
    assert review_input_keys(graph, {"auto_resolved_gaps": {key: "proof"}}) == {"proof", "context"}
    record = {"gap_judgments": {key: {"inputs": ["pin"], "answerability": "answerable"}}}
    assert review_input_keys(graph, record) == {"context", "proof", "pin"}


@pytest.mark.parametrize("owner", [False, True])
def test_history_prefetch_preserves_scope_order_and_stops_on_denial(monkeypatch, owner):
    groups, authorized = [], []
    service = SimpleNamespace(owner_id="me", _can=lambda *args: True)
    actor = SimpleNamespace(human=owner, id="me")
    session = SimpleNamespace(info={"vks_read_only": True})

    def prefetch(service, s, actor, pid, ids, *, check_quotes):
        groups.append((tuple(ids), check_quotes))

    def authorize(service, s, actor, pid, key):
        authorized.append(key)
        if key == "66":
            raise receipts.DomainError("VKS_FORBIDDEN", "denied", 403)

    monkeypatch.setattr(receipts, "prefetch_receipts", prefetch)
    monkeypatch.setattr(receipts, "authorize_history_id", authorize)
    ids = [str(n) for n in range(145)]
    with pytest.raises(receipts.DomainError, match="denied"):
        receipts.authorize_history_ids(service, session, actor, "p", iter(ids))
    assert authorized == ids[:67]
    assert groups == [(tuple(ids[:64]), not owner), (tuple(ids[64:128]), not owner)]
    session.info.clear()
    receipts.authorize_history_ids(service, session, actor, "p", ids[:2])
    assert len(groups) == 2 and authorized[-2:] == ids[:2]


def test_read_batch_groups_source_snapshots_and_rechecks_scenario_policy(database):
    from vks_api.knowledge import SourceSnapshot
    from vks_api.reading import artifact_policy, revision_policy

    SourceSnapshot.__table__.create(database)
    with Session(database) as s:
        for i in range(4):
            snap = f"source-{i}"
            s.add(SourceSnapshot(
                id=snap, project_id="p", source_key=f"material.{i}", provider="test",
                provider_revision="one", content_sha256="c" * 64, role="test",
            ))
            row = artifact(f"a{i}", "g", i, snap)
            row.kind, row.relative_path = "markdown", "documents/test.md"
            s.add(row)
        parent = artifact("root", "g", 9)
        parent.metadata_json = {
            "prototype_input_artifact_ids": [f"a{i}" for i in range(4)],
            "journey_binding_revisions": ["r"],
        }
        s.add(parent)
        s.add(Entity(id="e", project_id="p", stable_key="test", type="scenario"))
        s.add(Revision(
            id="r", entity_id="e", project_id="p", name="scenario",
            content_sha256="a" * 64, semantic_content_sha256="b" * 64,
            metadata_json={"dsl": {"explanation_graph": {"states": [{"evidenceOrigin": "observed"}]}}},
        ))
        s.commit()
    queries = []
    event.listen(database, "before_cursor_execute", lambda c, cur, sql, *args: queries.append(sql))
    with Session(database, info={"vks_graph_read_facts": True, "vks_read_only": True}) as s:
        ReadingService._preload_policy_records(s, "p", {"root"})
        # A legacy material with no matching input uploads stays restricted.
        assert all(artifact_policy(s, s.get(Artifact, f"a{i}"))["requires_source_read"] for i in range(4))
        assert sum("FROM source_snapshot" in sql for sql in queries) == 1
        scenario = s.get(Revision, "r")
        assert "metadata_json" not in vars(scenario)
        assert revision_policy(s, scenario)["requires_trace_read"]
