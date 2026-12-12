"""Chat identities follow authorized immutable sources, not generated bindings."""

import re
from dataclasses import replace

from sqlalchemy import event
from vks_api.interactive import InteractiveKnowledgeService
from vks_api.models import Analysis, Artifact, Revision, Selection

from tests.interactive import test_materials
from tests.interactive.test_document_navigation import zip_docs

materials = test_materials.materials


def prepared(materials):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    package = test_materials.stage(
        service,
        owner,
        manager,
        pid,
        aid,
        "documents",
        zip_docs(
            [
                ("guide.md", "# Guide\n\nVisible intro.\n\n## Removed\n\nA selected chapter."),
                ("private.md", "# Private\n\nRestricted corpus."),
            ]
        ),
        filename="docs.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    links = InteractiveKnowledgeService(service)
    return service, owner, pid, aid, links


def test_binding_counter_does_not_change_sources_but_independent_chapter_removal_does(materials):
    service, owner, pid, aid, links = prepared(materials)
    first = links.catalog(owner, pid, aid)
    doc = next(doc for doc in first["documents"] if doc["name"] == "Guide")
    article = links.document(owner, pid, doc["revision_id"], aid)
    removed = next(section for section in article["sections"] if section["name"] == "Removed")
    with service.db() as db:
        db.get(Analysis, aid).selection_version += 1
    count_only = links.catalog(owner, pid, aid)
    assert count_only["selection_version"] > first["selection_version"]
    assert count_only["source_fingerprint"] == first["source_fingerprint"]
    with service.db() as db:
        revision = db.get(Revision, removed["revision_id"])
        db.delete(db.get(Selection, (aid, revision.entity_id)))
        db.get(Analysis, aid).selection_version += 1
    changed = links.catalog(owner, pid, aid)
    assert changed["documents"] == first["documents"], "The immutable document revision itself was retained"
    assert changed["source_fingerprint"] != first["source_fingerprint"]


def test_source_fingerprint_filters_permissions_before_hashing_and_loads_no_chapter_body(materials):
    service, owner, pid, aid, links = prepared(materials)
    # Keep draft edit/read scope while deliberately dropping source/trace grants.
    limited = replace(owner, scopes=frozenset({"knowledge:read", "knowledge:edit"}))
    first = links.catalog(owner, pid, aid)
    private = next(doc for doc in first["documents"] if doc["name"] == "Private")
    with service.db() as db:
        revision = db.get(Revision, private["revision_id"])
        db.get(Artifact, revision.artifact_id).sensitivity = "confidential"
    public = links.catalog(limited, pid, aid)
    assert [doc["name"] for doc in public["documents"]] == ["Guide"]
    with service.db() as db:
        # The private source is not part of the limited reader's identity.
        revision = db.get(Revision, private["revision_id"])
        revision.content_sha256 = "f" * 64
    assert links.catalog(limited, pid, aid)["source_fingerprint"] == public["source_fingerprint"]
    statements = []
    with links.reader.reading.db() as db:
        _, _, choices, _ = links.reader.scope(db, owner, pid, aid, None)
        documents = links._rows(db, owner, pid, choices, types={"document"})
        packages = links._packages(db, owner, pid, choices)

        def capture(_conn, _cursor, statement, _parameters, _context, _many):
            statements.append(statement)

        event.listen(service.engine, "before_cursor_execute", capture)
        try:
            cached = links._source_fingerprint(db, owner, pid, choices, documents, packages)
            db.info.pop(("vks_mapped_chapters", pid), None)
            assert links._source_fingerprint(db, owner, pid, choices, documents, packages) == cached
        finally:
            event.remove(service.engine, "before_cursor_execute", capture)
    assert statements and not any(re.search(r"\bentity_revision\.content\b", statement) for statement in statements)
    assert not any(re.search(r"\bartifact\.metadata_json\b", statement) for statement in statements)


def test_saved_catalog_batches_members_and_rechecks_source_and_trace_policies(materials):
    _, service, owner, manager, projects = materials
    pid, aid = projects[0]
    entries = [
        (
            f"{name}.md",
            f"# {name}\n\nIntroduction.\n\n" + "".join(f"## Rule {i}\n\nSection {i} content.\n\n" for i in range(39)),
        )
        for name in ("Public", "Source", "Trace")
    ]
    package = test_materials.stage(
        service,
        owner,
        manager,
        pid,
        aid,
        "documents",
        zip_docs(entries),
        name="Policy test package",
        filename="permissions.zip",
    )
    test_materials.activate(service, owner, manager, pid, aid, [package])
    release = manager.checkpoint(owner, pid, aid, "Fixed catalog", "catalog-query-budget")["id"]
    links = InteractiveKnowledgeService(service)
    reader = replace(owner, scopes=frozenset({"knowledge:read"}))
    statements = []

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    event.listen(service.engine, "before_cursor_execute", capture)
    try:
        initial = links.catalog(reader, pid, release_id=release)
    finally:
        event.remove(service.engine, "before_cursor_execute", capture)
    assert len(statements) < 60
    assert initial == links.catalog(owner, pid, release_id=release)
    assert len(initial["packages"]) == 1
    documents = {row["name"]: row["revision_id"] for row in initial["documents"]}
    with service.db() as db:
        source = db.get(Artifact, db.get(Revision, documents["Source"]).artifact_id)
        source.sensitivity = "confidential"
        trace = db.get(Artifact, db.get(Revision, documents["Trace"]).artifact_id)
        trace.metadata_json = {**trace.metadata_json, "requires_trace_read": True}
    for capabilities, names in [
        (set(), ["Public"]),
        ({"source:read"}, ["Public", "Source"]),
        ({"trace:read"}, ["Public", "Trace"]),
        ({"source:read", "trace:read"}, ["Public", "Source", "Trace"]),
    ]:
        actor = replace(reader, scopes=reader.scopes | capabilities)
        catalog = links.catalog(actor, pid, release_id=release)
        nav = catalog["navigation"]["packages"]
        assert [row["name"] for row in catalog["documents"]] == names
        assert [row["name"] for row in nav[0]["categories"][0]["children"]] == names
        if len(capabilities) < 2:
            assert catalog["packages"] == []
            assert nav[0]["name"] == "项目文档"
            assert catalog["source_fingerprint"] != initial["source_fingerprint"]
        else:
            assert catalog == initial
