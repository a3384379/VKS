from concurrent.futures import ThreadPoolExecutor
from threading import Event
import pytest
from sqlalchemy import event, select
from vks_api.documents import DocumentService
from vks_api.knowledge import KnowledgeService
from vks_api.models import Analysis, Artifact, Entity, Evidence, Job, Relation, Revision, Selection
from vks_api.reading import PUBLIC_FIELDS, UNKNOWN, ReadingService, explanation_relation, project_prototype_metadata
from vks_api.reading import relation_is_visible, relation_policy
from vks_api.service import DomainError, Service, uid


@pytest.fixture
def ctx(tmp_path):
    service = Service(tmp_path / "store")
    _, owner = service.login(service.bootstrap_token)
    project = service.create_project(owner, {"key": "charge-demo", "name": "Read behavior"}, "project")
    job = service.demo_import(owner, project["id"], "import")
    service.process_job(job["id"])
    workspace = service.workspace(owner, project["id"])
    yield (service, owner, project, workspace, job)
    service.stop_worker()
    service.engine.dispose()


def publish(ctx):
    service, owner, project, workspace, _ = ctx
    for relation in workspace["relations"]:
        service.set_relation_state(owner, relation["id"], {"excluded": "confirm" == "reject"}, relation["row_version"])
    candidate = service.save_snapshot(
        owner, project["id"], {"analysis_set_id": workspace["selected_analysis_set"]["id"]}, "candidate"
    )
    ticket = None
    return candidate


def test_context_graph_and_search_do_not_load_whole_workspace(ctx, monkeypatch):
    service, owner, project, workspace, _ = ctx
    monkeypatch.setattr(
        service,
        "workspace",
        lambda *args, **kwargs: pytest.fail("Local reads must not materialize the whole workspace"),
    )
    queries = []
    event.listen(service.engine, "before_cursor_execute", lambda *args: queries.append(args[2]))
    aid = workspace["selected_analysis_set"]["id"]
    action = workspace["actions"][0]["entity_id"]
    context = service.action_context(owner, project["id"], action, analysis_set_id=aid, max_nodes=5)
    assert len(context["entities"]) <= 5
    assert len(queries) < 40
    graph = service.graph(owner, project["id"], action, analysis_set_id=aid, max_nodes=1)
    assert len(graph["nodes"]) == 1 and graph["truncated"]
    assert service.search(owner, project["id"], {"query": "开票", "analysis_set_id": aid})


def test_v2_paths_are_closed_fixed_and_recheck_current_evidence_policies(ctx, monkeypatch):
    from vks_api.workbench_v2 import explanation

    service, owner, project, workspace, _ = ctx
    release = publish(ctx)
    action = workspace["actions"][0]["entity_id"]
    monkeypatch.setattr(service, "workspace", lambda *a, **k: pytest.fail("V2 explanations must stay bounded"))
    before = explanation(service, owner, project["id"], action, release_id=release["id"])
    assert before["release_id"] == release["id"] and before["paths"]
    nodes = {row["entity_revision_id"] for row in before["entities"]}
    relations = {row["id"]: row for row in before["relations"]}
    evidence = {row["id"] for row in before["evidence"]}
    assert nodes == {before["action_revision_id"]} | {rid for path in before["paths"] for rid in path["revision_ids"]}
    assert set(relations) == {rid for path in before["paths"] for rid in path["relation_ids"]}
    for path in before["paths"]:
        assert 1 <= len(path["relation_ids"]) <= 3
        assert set(path["evidence_ids"]) <= evidence
        for i, rid in enumerate(path["relation_ids"]):
            edge = relations[rid]
            assert edge["excluded"] is False and edge["validity_status"] == "valid"
            assert set(path["revision_ids"][i : i + 2]) == {edge["from_revision_id"], edge["to_revision_id"]}
    token = service.create_token(
        owner, project["id"], {"name": "V2 reader", "scopes": ["knowledge:read"], "expires_in_days": 1}
    )
    limited = service.authenticate(token["token"], "token")
    public_before = explanation(service, limited, project["id"], action, release_id=release["id"])
    doc = workspace["documents"][0]
    with service.db() as db:
        db.get(Artifact, doc["artifact_id"]).sensitivity = "confidential"
    after = explanation(service, limited, project["id"], action, release_id=release["id"])
    hidden = {row["entity_revision_id"] for row in public_before["entities"] if row["type"] in ("document", "section")}
    assert hidden and (not hidden & {row["entity_revision_id"] for row in after["entities"]})
    assert explanation(service, owner, project["id"], action, release_id=release["id"]) == before
    service.revoke_token(owner, project["id"], token["id"])
    with pytest.raises(DomainError) as exc:
        explanation(service, limited, project["id"], action, release_id=release["id"])
    assert exc.value.status == 401


def test_fixed_release_cache_never_caches_grants_or_new_artifact_policies(ctx):
    service, owner, project, workspace, _ = ctx
    release = publish(ctx)
    token = service.create_token(
        owner, project["id"], {"name": "limited", "scopes": ["knowledge:read"], "expires_in_days": 1}
    )
    limited = service.authenticate(token["token"], "token")
    action = workspace["actions"][0]["entity_id"]
    first = service.action_context(limited, project["id"], action, release_id=release["id"])
    assert service._read_cache_metrics["misses"] == 1
    doc = workspace["documents"][0]
    with service.db() as db:
        db.get(Artifact, doc["artifact_id"]).sensitivity = "confidential"
    second = service.action_context(limited, project["id"], action, release_id=release["id"])
    hidden_ids = {e["entity_revision_id"] for e in first["entities"] if e["type"] in ("document", "section")}
    assert hidden_ids
    assert not hidden_ids & {e["entity_revision_id"] for e in second["entities"]}
    assert service._read_cache_metrics["hits"] >= 1
    service.revoke_token(owner, project["id"], token["id"])
    with pytest.raises(DomainError) as exc:
        service.action_context(limited, project["id"], action, release_id=release["id"])
    assert exc.value.status == 401


def test_old_release_remains_fixed_after_clone_and_chapter_edit(ctx):
    service, owner, project, workspace, _ = ctx
    release = publish(ctx)
    action = workspace["actions"][0]["entity_id"]
    before = service.action_context(owner, project["id"], action, release_id=release["id"])
    clone = KnowledgeService(service).clone(
        owner, project["id"], workspace["selected_analysis_set"]["id"], "New draft", "clone"
    )
    doc = workspace["documents"][0]
    DocumentService(service).save_draft(
        owner,
        doc["entity_id"],
        {
            "analysis_set_id": clone["id"],
            "base_revision_id": doc["entity_revision_id"],
            "markdown": "# Replaced\nNew draft only\n",
            "locked_section_ids": [],
        },
        1,
    )
    after = service.action_context(owner, project["id"], action, release_id=release["id"])
    assert before == after


def test_read_transaction_has_consistent_snapshot_and_releases_writer(ctx):
    service, owner, project, workspace, _ = ctx
    aid = workspace["selected_analysis_set"]["id"]
    started = Event()

    def update():
        with service.db() as db:
            analysis = db.get(Analysis, aid)
            analysis.selection_version += 1
            db.flush()
            started.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with ReadingService(service).db() as db:
            service.require(db, owner, project["id"])
            version = db.scalar(select(Analysis.selection_version).where(Analysis.id == aid))
            future = pool.submit(update)
            assert started.wait(2)
            assert db.scalar(select(Analysis.selection_version).where(Analysis.id == aid)) == version
        future.result(timeout=5)
    with ReadingService(service).db() as db:
        assert db.scalar(select(Analysis.selection_version).where(Analysis.id == aid)) == version + 1


def test_visible_selection_belongs_to_the_exact_project_and_entity(ctx):
    service, owner, project, workspace, _ = ctx
    other = service.create_project(owner, {"key": "elsewhere", "name": "Other"}, "other-project")
    sample = workspace["documents"][0]
    eid, rid = sample["entity_id"], sample["entity_revision_id"]
    reader = ReadingService(service)
    token = service.create_token(owner, project["id"], {"name": "reader", "scopes": ["knowledge:read"]})
    restricted = service.authenticate(token["token"], "token")
    with reader.db() as s:
        assert reader.visible_ids(s, owner, other["id"], {eid: rid}) == {}
        for actor in (owner, restricted):
            assert reader.visible_ids(s, actor, project["id"], {"wrong-identity": rid}) == {}


def test_private_job_diagnostics_and_counts_are_filtered_on_both_read_paths(ctx):
    service, owner, project, workspace, job = ctx
    with service.db() as db:
        row = db.get(Job, job["id"])
        row.result_json = dict(
            row.result_json,
            issues=[{"artifact_path": "backend/private/Secret.java", "message": "Private source gap"}],
            analysis_metrics={"private_files": 17},
            accepted_count=17,
            snapshot_ids=["private-snapshot"],
        )
        row.issue_count = 1
        row.error_json = {
            "code": "VKS_INVALID_INPUT",
            "message": "backend/private/Secret.java failed",
            "details": {"path": "backend/private/Secret.java"},
        }
    token = service.create_token(
        owner, project["id"], {"name": "editor", "scopes": ["knowledge:read", "knowledge:edit"], "expires_in_days": 1}
    )
    limited = service.authenticate(token["token"], "token")
    result = service.get_job(limited, job["id"])
    assert result["diagnostics_restricted"]
    assert not {"issues", "analysis_metrics", "accepted_count", "snapshot_ids"} & result.get("result", {}).keys()
    assert "issue_count" not in result and "Secret.java" not in str(result)
    public = service.workspace(limited, project["id"], workspace["selected_analysis_set"]["id"])
    assert "Secret.java" not in str(public["jobs"])


def test_search_preserves_unicode_casefold_metadata_and_literal_wildcards(ctx):
    service, owner, project, workspace, _ = ctx
    document = workspace["documents"][0]
    with service.db() as db:
        old = db.get(Revision, document["entity_revision_id"])
        entity = db.get(Entity, old.entity_id)
        artifact = db.get(Artifact, old.artifact_id)
        new = DocumentService(service)._revision(
            db,
            entity,
            artifact,
            "Straße special%word",
            "Unicode search",
            old.locator,
            dict(old.metadata_json, only_metadata="专属术语"),
        )
        db.get(Selection, (workspace["selected_analysis_set"]["id"], entity.id)).entity_revision_id = new.id
    for term in ("STRASSE", "专属术语", "special%word"):
        results = service.search(
            owner, project["id"], {"analysis_set_id": workspace["selected_analysis_set"]["id"], "query": term}
        )
        assert any((row["entity"]["entity_id"] == document["entity_id"] for row in results)), term
    assert not service.search(
        owner, project["id"], {"query": "special_word", "analysis_set_id": workspace["selected_analysis_set"]["id"]}
    )


def test_limited_workspace_cannot_mutate_shared_release_fact_evidence(ctx):
    from vks_api.models import Evidence, Relation, uid

    service, owner, project, workspace, _ = ctx
    public_relation = next(
        (
            row
            for row in workspace["relations"]
            if next((e["type"] for e in workspace["entities"] if e["entity_revision_id"] == row["from_revision_id"]))
            == "action"
        )
    )
    seed_entity = next(
        (
            e["entity_id"]
            for e in workspace["entities"]
            if e["entity_revision_id"] == public_relation["from_revision_id"]
        )
    )
    private_artifact = next((e["artifact_id"] for e in workspace["entities"] if e["type"] == "symbol"))
    private_id = uid()
    with service.db() as db:
        artifact = db.get(Artifact, private_artifact)
        db.add(
            Evidence(
                id=private_id,
                project_id=project["id"],
                analysis_set_id=workspace["selected_analysis_set"]["id"],
                artifact_id=private_artifact,
                stable_key="private-provenance",
                evidence_kind="manual",
                content_sha256=artifact.sha256,
                locator={"relative_path": artifact.relative_path},
                excerpt="Private synthetic provenance",
                claim="Synthetic cache isolation test",
            )
        )
        relation = db.get(Relation, public_relation["id"])
        relation.evidence_ids = [*relation.evidence_ids, private_id]
    refreshed = service.workspace(owner, project["id"], workspace["selected_analysis_set"]["id"])
    release = publish((service, owner, project, refreshed, ctx[4]))
    before = service.graph(owner, project["id"], seed_entity, release_id=release["id"])
    assert private_id in next((edge["evidence_ids"] for edge in before["edges"] if edge["id"] == public_relation["id"]))
    token = service.create_token(
        owner, project["id"], {"name": "limited workspace", "scopes": ["knowledge:read"], "expires_in_days": 1}
    )
    limited = service.authenticate(token["token"], "token")
    restricted = service.workspace(limited, project["id"], release_id=release["id"])
    assert all((private_id not in edge["evidence_ids"] for edge in restricted["relations"]))
    after = service.graph(owner, project["id"], seed_entity, release_id=release["id"])
    assert before == after


def test_permission_cache_does_not_survive_reused_session_transaction(ctx):
    service, owner, project, _, _ = ctx
    token = service.create_token(
        owner,
        project["id"],
        {"name": "reused transaction", "scopes": ["knowledge:read", "source:read"], "expires_in_days": 1},
    )
    reader = service.authenticate(token["token"], "token")
    with service.Session() as session:
        session.info["vks_read_only"] = True
        with session.begin():
            assert service._can(session, reader, project["id"], "source:read")
        service.revoke_token(owner, project["id"], token["id"])
        with session.begin():
            assert not service._can(session, reader, project["id"], "source:read")


def eager_graph(reader, s, actor, pid, eid, aid, rid, depth, max_nodes, kinds, extended, policy=None):
    """Reference expands every eligible neighbor before applying the node cap."""
    analysis, release = reader.baseline(s, actor, pid, aid, rid)
    choices, index = reader.selections(s, analysis, release)
    visible = reader.visible_ids(s, actor, pid, choices)
    allowed = set(visible.values())
    evidence = reader.visible_evidence(s, actor, pid, analysis.id, index.evidence_ids if index else None)
    source, trace = reader.permissions(s, actor, pid)
    frontier = selected = {visible.get(eid, eid)}
    truncated = False

    def usable(edge):
        return (
            (not kinds or edge["relation_type"] in kinds)
            and (policy is None or explanation_relation(edge, policy))
            and relation_is_visible(edge, allowed, evidence, s=s, source_allowed=source, trace_allowed=trace)
        )

    for _ in range(depth):
        neighbors = {
            target
            for edge in reader.edge_rows(s, analysis.id, index, frontier=frontier) if usable(edge)
            for target in (edge["from_revision_id"], edge["to_revision_id"])
        } - selected
        available = max_nodes - len(selected)
        truncated |= len(neighbors) > available
        frontier = set(sorted(neighbors)[:available])
        selected |= frontier
        if not frontier:
            break
    nodes = project_prototype_metadata(s, pid, [
        reader.service.entity_dto(s, row, True) for row in reader.revision_rows(s, selected)
    ])
    if not extended:
        nodes = [{key: node[key] for key in PUBLIC_FIELDS} for node in nodes]
    edges = [
        dict(edge, evidence_ids=[key for key in edge["evidence_ids"] if key in evidence])
        for edge in reader.edge_rows(s, analysis.id, index, selected=selected) if usable(edge)
    ]
    return dict(
        nodes=sorted(nodes, key=lambda row: row["entity_revision_id"]),
        edges=sorted(edges, key=lambda row: row["id"]),
        truncated=truncated, unknowns=list(UNKNOWN),
    ), analysis, release


def test_bounded_graph_and_search_match_eager_permission_filtered_reads(ctx, monkeypatch):
    from vks_api.workbench_v2 import explanation

    service, owner, project, workspace, _ = ctx
    pid, aid = project["id"], workspace["selected_analysis_set"]["id"]
    action = next(row for row in workspace["actions"] if row["name"] == "确认开票")
    action_id, revision_id = action["entity_id"], action["entity_revision_id"]
    with service.db() as s:
        technical = s.scalar(select(Relation).where(
            Relation.from_revision_id == revision_id, Relation.relation_type == "may_call"
        ))
        original = s.get(Evidence, technical.evidence_ids[0])
        artifact = s.get(Artifact, original.artifact_id)
        for path in ("model-relations/test.json", "test-model-input.txt"):
            s.add(Artifact(
                id=uid(), project_id=pid, snapshot_id=artifact.snapshot_id, relative_path=path,
                sha256=artifact.sha256, size_bytes=artifact.size_bytes, kind="fixture",
                media_type=artifact.media_type, sensitivity="internal", object_key=artifact.object_key,
                metadata_json={},
            ))
        s.flush()
        root, dependency = [s.scalar(select(Artifact).where(Artifact.relative_path == name)) for name in (
            "model-relations/test.json", "test-model-input.txt"
        )]
        source_evidence = Evidence(
            id=uid(), project_id=pid, analysis_set_id=aid, artifact_id=dependency.id,
            stable_key="test.policy.dependency", evidence_kind="manual", content_sha256=dependency.sha256,
        )
        s.add(source_evidence)
        root.metadata_json = {"input_provenance": [{
            "artifact_id": dependency.id, "evidence_id": source_evidence.id, "sha256": dependency.sha256,
            "requires_source_read": False, "requires_trace_read": False,
        }]}
        technical.metadata_json = {"generation_kind": "model", "model_provenance_artifact_ids": [root.id]}
        technical.evidence_ids = [*technical.evidence_ids, original.id, source_evidence.id]
        target = technical.to_revision_id
        source_id, generated_id = dependency.id, technical.id
        s.add_all([
            Relation(project_id=pid, analysis_set_id=aid, from_revision_id=revision_id, to_revision_id=target,
                     relation_type="depends_on", evidence_ids=[original.id], validity_status="stale"),
            Relation(project_id=pid, analysis_set_id=aid, from_revision_id=target, to_revision_id=revision_id,
                     relation_type="depends_on", evidence_ids=[original.id], excluded=True),
            Relation(project_id=pid, analysis_set_id=aid, from_revision_id=revision_id, to_revision_id=target,
                     relation_type="observed_during", evidence_ids=[original.id], reason="AI 语义候选：legacy input"),
        ])

    def reference_policy(reader, s, pid, aid, ids, source, trace):
        return {
            key for key in ids
            if reader.policy_visible("knowledge", "internal", relation_policy(s, {"id": key}), source, trace)
        }

    def reads(actor, baseline):
        return {
            "graph": [service.graph(actor, pid, action_id, depth=3, max_nodes=limit, **baseline)
                      for limit in (1, 2, 5, 100)],
            "may_call_only": service.graph(actor, pid, action_id, max_nodes=1, relation_types=["may_call"], **baseline),
            "context": [service.action_context(actor, pid, action_id, depth=3, max_nodes=2,
                                               relation_policy=policy, **baseline)
                        for policy in ("valid", "outdated", "all")],
            "explanation": explanation(service, actor, pid, action_id, **baseline),
            "search": service.search(actor, pid, {"query": "开票", **baseline}),
        }

    def compare(actor, baseline):
        actual = reads(actor, baseline)
        with monkeypatch.context() as patch:
            patch.setattr(ReadingService, "_graph", eager_graph)
            patch.setattr(ReadingService, "_visible_relation_ids", reference_policy)
            assert actual == reads(actor, baseline)
        return actual

    readers = []
    for scopes in ([], ["source:read"], ["trace:read"], ["source:read", "trace:read"]):
        issued = service.create_token(owner, pid, {
            "name": str(scopes), "scopes": ["knowledge:read", "knowledge:edit", *scopes],
        })
        readers.append((service.authenticate(issued["token"], "token"), issued["id"], scopes))
    for actor, _, _ in readers:
        compare(actor, {"analysis_set_id": aid})
    release = service.save_snapshot(owner, pid, {"analysis_set_id": aid}, "comparison")
    baseline = {"release_id": release["id"]}
    for actor, _, scopes in readers:
        before = compare(actor, baseline)
        assert generated_id in {edge["id"] for edge in before["graph"][-1]["edges"]}
        assert before["may_call_only"]["truncated"]
    with service.db() as s:
        dependency = s.get(Artifact, source_id)
        dependency.sensitivity = "confidential"
        dependency.kind = "trace"
    for actor, token_id, scopes in readers:
        after = compare(actor, baseline)
        assert (generated_id in {edge["id"] for edge in after["graph"][-1]["edges"]}) == (len(scopes) == 2)
        assert after["may_call_only"]["truncated"] == (len(scopes) == 2)
        service.revoke_token(owner, pid, token_id)
        with pytest.raises(DomainError) as exc:
            reads(actor, baseline)
        assert exc.value.status == 401


def test_50k_saved_graph_context_and_search_use_batched_policy_and_bounded_neighbors(tmp_path, monkeypatch):
    from scripts.benchmark_reads import seed
    from vks_api.workbench_v2 import explanation

    monkeypatch.setenv("VKS_TASK_MODE", "external")
    service = Service(tmp_path / "store", database_url=f"sqlite:///{tmp_path / 'synthetic.db'}")
    try:
        owner, pid, rid, action = seed(service)
        limited = service.create_token(owner, pid, {"name": "Policy budget reader", "scopes": ["knowledge:read"]})
        reader = service.authenticate(limited["token"], "token")
        with ReadingService(service).db() as s:
            _, release = ReadingService(service).baseline(s, reader, pid, release_id=rid)
            ReadingService(service).index(s, release)

        queries = []
        touched = []
        original = ReadingService._visible_relation_ids

        def measured(reader, s, pid, aid, ids, source, trace):
            ids = list(ids)
            touched.extend(ids)
            return original(reader, s, pid, aid, ids, source, trace)

        monkeypatch.setattr(ReadingService, "_visible_relation_ids", measured)
        event.listen(service.engine, "before_cursor_execute", lambda *args: queries.append(args[2].lower()))
        for operation in (
            lambda: service.action_context(reader, pid, action, release_id=rid),
            lambda: explanation(service, reader, pid, action, release_id=rid),
            lambda: service.search(reader, pid, {"query": "action-1", "release_id": rid}),
        ):
            queries.clear()
            touched.clear()
            assert operation()
            assert len(queries) <= 150
            assert all("where relation.id =" not in statement for statement in queries)
            assert len(touched) < 4_000  # 50,000 stored edges, including high-degree shared APIs.
    finally:
        service.stop_worker()
        service.engine.dispose()
