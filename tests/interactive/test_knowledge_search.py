"""Synthetic end-to-end retrieval over saved, permission-filtered revisions."""

import json
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Barrier, Event, Thread
from time import monotonic
from urllib.parse import urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.types import LATEST_PROTOCOL_VERSION
from sqlalchemy import func, select
from vks_api import ai_gateway
from vks_api.ai_gateway import ModelPolicy
from vks_api.knowledge import KnowledgeService
from vks_api.knowledge_search import SearchControl
from vks_api.mcp_gateway import REQUIREMENTS_READONLY, APIBridge, create_http_app
from vks_api.models import Artifact, Job, Revision, uid
from vks_api.modules import ModuleService
from vks_api.oauth import OAuthGrant, OAuthIssuer, OAuthPrincipal
from vks_api.service import DomainError
from vks_api.vector_rag import RagSettings

from tests.interactive import test_knowledge, test_materials
from tests.interactive.test_document_navigation import zip_docs
from tests.mcp.test_requirements_readonly import connect
from tests.ui.test_frontend_browser import live_api

workspace = test_knowledge.workspace
materials = test_materials.materials
REAL_REQUEST_MODEL = ai_gateway.request_model


@pytest.fixture
def corpus(workspace):
    app, api, service, owner, pid, aid, _, _ = workspace
    current = service.workspace(owner, pid, aid)
    document = current["documents"][0]
    content = (
        "# 调整手册\n\n"
        "## 服务条款\n\n"
        + "登记过程先保存单据。\n" * 350
        + "偏远区域批量减免必须逐笔确认。\n\n"
        "| 条件 | 金额 |\n| --- | --- |\n| 海岛例外 | $F = P \\times R$ |\n\n"
        "## 通用条款\n\n服务申请需要核验账号。\n\n"
        "## 通用条款\n\n服务申请允许线下记录。\n\n"
        "## 另一种条款\n\n服务申请保留记录。\n\n"
        "## 其他条款\n\n服务申请使用原价。\n"
    )
    service.save_document(
        owner, document["entity_id"],
        {
            "analysis_set_id": aid,
            "base_revision_id": document["entity_revision_id"],
            "markdown": content,
        },
        service.get_document(owner, document["entity_id"], document["entity_revision_id"])["row_version"],
    )
    release = service.save_snapshot(owner, pid, {"analysis_set_id": aid}, uid())
    token = service.create_token(owner, pid, {"name": "Read only", "scopes": ["knowledge:read"]})
    return app, api, service, owner, pid, aid, release, token


def search(api, pid, release, token, query, **options):
    return api.post(
        f"/api/v1/projects/{pid}/search",
        headers={"Authorization": "Bearer " + token["token"]},
        json={"release_id": release["id"], "query": query, **options},
    )


def test_keyword_and_shared_studio_returns_real_end_of_section_and_locator(corpus, monkeypatch):
    _, api, service, _, pid, _, release, token = corpus
    service.studio_base_url = "http://127.0.0.1:5193/"
    monkeypatch.setattr(ai_gateway, "request_model", lambda *_: pytest.fail("keyword search called a model"))
    legacy = search(api, pid, release, token, "偏远区域批量减免")
    assert legacy.status_code == 200 and "retrieval" not in legacy.json()
    assert all("逐笔确认" not in hit["excerpt"] for hit in legacy.json()["data"])
    response = search(
        api, pid, release, token, "如果偏远区域发生批量减免的情形，哪些操作需要逐笔确认？",
        retrieval_mode="keyword", max_excerpt_chars=140,
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["scope"]["manifest_sha256"] == release["manifest_sha256"]
    assert data["retrieval"] == {"requested_mode": "keyword", "used_mode": "keyword", "truncated": True}
    hit = data["data"][0]
    assert hit["entity"]["name"] == "服务条款" and hit["source_kind"] == "original_section"
    assert "偏远区域批量减免必须逐笔确认。" in hit["excerpt"]
    assert hit["excerpt_truncated"] and hit["locator"]["section_revision_id"] == hit["entity"]["entity_revision_id"]
    assert hit["locator"]["document_revision_id"] == hit["document_revision_id"]
    assert hit["locator"]["release_id"] == release["id"]
    assert "section=" + hit["locator"]["section_revision_id"] in hit["studio_url"]
    documents = search(
        api, pid, release, token, "批量减免逐笔确认", retrieval_mode="keyword", kinds=["document"],
    ).json()["data"]
    assert len(documents) == 1 and documents[0]["entity"]["type"] == "document"
    assert documents[0]["locator"] == hit["locator"] and "逐笔确认" in documents[0]["excerpt"]
    studio = api.post(
        f"/api/v3/projects/{pid}/document-presentation/search",
        headers={"Authorization": "Bearer " + token["token"]},
        json={"release_id": release["id"], "query": "偏远区域 批量减免 逐笔确认"},
    )
    assert studio.status_code == 200, studio.text
    assert studio.json()["data"][0]["section"] == hit["locator"]["section_revision_id"]
    formula = search(api, pid, release, token, "海岛例外", retrieval_mode="keyword").json()["data"][0]
    assert "| 海岛例外 | $F = P \\times R$ |" in formula["excerpt"]
    titles = search(api, pid, release, token, "通用条款", retrieval_mode="keyword", kinds=["section"]).json()["data"]
    matching = [row for row in titles if row["match_kind"] == "exact"]
    assert len(matching) == 2 and len({row["locator"]["section_revision_id"] for row in matching}) == 2
    assert len({row["locator"]["document_revision_id"] for row in matching}) == 1


def test_keyword_candidates_preserve_results_without_reading_unrelated_bodies(corpus, monkeypatch):
    from vks_api.knowledge_search import KeywordLiterals
    from vks_api.reading import ReadingService

    _, api, service, _, pid, _, release, token = corpus
    original = ReadingService._search_rows
    reads = []

    def observe(self, *args, **kwargs):
        for row in original(self, *args, **kwargs):
            reads.append(len(row[3].encode()))
            yield row

    monkeypatch.setattr(ReadingService, "_search_rows", observe)
    options = {"retrieval_mode": "keyword", "kinds": ["document", "section"]}
    for query in ("海岛例外", "通用条款", "登记过程先保存", r"| $F = P \times R$ |"):
        service._search_assistant.keyword_indexes.clear()
        reads.clear()
        with monkeypatch.context() as building:
            building.setattr(
                KeywordLiterals, "matches",
                lambda *args: pytest.fail("cold search rescanned its compressed index"),
            )
            cold = search(api, pid, release, token, query, **options).json()
        cold_rows, cold_bytes = len(reads), sum(reads)
        reads.clear()
        warm = search(api, pid, release, token, query, **options).json()
        assert (cold["data"], cold["retrieval"], cold["scope"]) == (warm["data"], warm["retrieval"], warm["scope"])
        assert cold["data"]
        if query == "海岛例外":
            assert len(reads) == 1 < cold_rows and 0 < sum(reads) <= cold_bytes


def test_keyword_budget_overflow_preserves_literal_and_reference_results(corpus, monkeypatch):
    from vks_api import knowledge_search

    _, api, service, _, pid, _, release, token = corpus
    options = {"retrieval_mode": "keyword", "kinds": ["document", "section"], "include_references": True}
    queries = ("岛例", "通用条款", "不存在的字面词", "登记过程先保存")

    def results():
        return [
            {key: value for key, value in search(api, pid, release, token, query, **options).json().items()
             if key != "meta"}
            for query in queries
        ]

    expected = results()
    assert expected[0]["data"] and expected[1]["data"] and not expected[2]["data"]
    service._search_assistant.keyword_indexes.clear()
    monkeypatch.setattr(knowledge_search, "KEYWORD_LITERAL_BYTES", 800)
    assert results() == expected
    literals, _ = next(iter(service._search_assistant.keyword_indexes.values()))
    assert literals.fields and literals.unindexed


def test_keyword_excerpt_finds_the_dense_rule_after_earlier_isolated_terms(workspace):
    _, api, service, owner, pid, aid, _, _ = workspace
    original = service.workspace(owner, pid, aid)["documents"][0]
    entity_id, revision_id = original["entity_id"], original["entity_revision_id"]
    padding = "\n\n" + "Unrelated text. " * 35 + "\n\n"
    rule = "Rule: apply refund only when the adjustment exceeds the threshold."
    content = (
        "# Payments\n\nRefund introduction" + padding + "Adjustment glossary" + padding + "Threshold definition"
        + padding + rule
    )
    service.save_document(
        owner,
        entity_id,
        {"analysis_set_id": aid, "base_revision_id": revision_id, "markdown": content},
        service.get_document(owner, entity_id, revision_id)["row_version"],
    )
    release = service.save_snapshot(owner, pid, {"analysis_set_id": aid}, uid())
    reader = service.create_token(owner, pid, {"name": "excerpt reader", "scopes": ["knowledge:read"]})
    response = search(
        api, pid, release, reader, "refund adjustment threshold", retrieval_mode="keyword",
        kinds=["section"], max_excerpt_chars=100,
    )
    assert response.status_code == 200, response.text
    hit = response.json()["data"][0]
    assert rule in hit["excerpt"]
    assert hit["excerpt"] in content and hit["excerpt_truncated"]


def test_long_keyword_corpus_reuses_one_cold_index_and_reads_only_returned_bodies(workspace, monkeypatch):
    from vks_api import knowledge_search
    from vks_api.reading import ReadingService

    _, api, service, owner, pid, aid, _, _ = workspace
    doc = service.workspace(owner, pid, aid)["documents"][0]
    service.save_document(owner, doc["entity_id"], {
        "analysis_set_id": aid, "base_revision_id": doc["entity_revision_id"],
        "markdown": "# 账单手册\n\n## 长文核对\n\n" + "普通账单流程。\n" * 10_000 + "\n海岛减免核销。\n",
    }, service.get_document(owner, doc["entity_id"], doc["entity_revision_id"])["row_version"])
    release = service.save_snapshot(owner, pid, {"analysis_set_id": aid}, uid())
    token = service.create_token(owner, pid, {"name": "Audit reader", "scopes": ["knowledge:read"]})
    options = {"retrieval_mode": "keyword", "kinds": ["document", "section"], "limit": 1}
    queries = ("xyzNoSuchInvoice536", "海岛减免核销", "普通账单", "岛减")

    def result(query):
        response = search(api, pid, release, token, query, **options)
        assert response.status_code == 200, response.text
        return response.json()

    with monkeypatch.context() as baseline:
        baseline.setattr(knowledge_search, "_keyword_collect", lambda *args, **kwargs: None)
        expected = [result(query) for query in queries]

    index = knowledge_search.ChapterIndex
    builds = []

    def counted(*args, **kwargs):
        builds.append(1)
        return index(*args, **kwargs)

    monkeypatch.setattr(knowledge_search, "ChapterIndex", counted)
    start = Barrier(len(queries))

    def concurrent(query):
        start.wait(timeout=10)
        return result(query)

    with ThreadPoolExecutor(max_workers=len(queries)) as pool:
        cold = list(pool.map(concurrent, queries))
    assert builds == [1]
    original = ReadingService._search_rows
    reads = []

    def observe(*args, **kwargs):
        for row in original(*args, **kwargs):
            reads.append(len(row[3]))
            yield row

    monkeypatch.setattr(ReadingService, "_search_rows", observe)
    for query, base, first in zip(queries, expected, cold, strict=True):
        reads.clear()
        warm = result(query)
        for key in ("data", "retrieval", "scope"):
            assert warm[key] == first[key] == base[key]
        assert len(reads) == len(warm["data"])
    assert not expected[0]["data"]
    assert all(expected[i]["data"] for i in (1, 2, 3))


def test_keyword_caps_budgets_and_filters_before_ranking(corpus):
    _, api, service, owner, pid, aid, release, token = corpus
    draft_id = KnowledgeService(service).clone(owner, pid, aid, "Draft Search", uid())["id"]
    options = {"retrieval_mode": "keyword", "kinds": ["section"], "max_excerpt_chars": 10, "max_total_chars": 17}
    result = search(api, pid, release, token, "服务申请", **options).json()
    assert len(result["data"]) == 3
    assert sum(len(hit["excerpt"]) for hit in result["data"]) <= 17
    assert result["retrieval"]["truncated"]
    assert all(len(hit["excerpt"]) <= 10 and hit["excerpt_truncated"] for hit in result["data"])
    restricted = result["data"][0]["document_revision_id"]
    with service.db() as db:
        row = db.get(Revision, restricted)
        db.get(Artifact, row.artifact_id).sensitivity = "confidential"
    result = search(api, pid, release, token, "服务申请", **options).json()
    assert result["data"] == []
    assert not result["retrieval"]["truncated"]
    assert search(api, pid, release, token, "a" * 1001, retrieval_mode="keyword").status_code == 422
    assert search(api, pid, release, token, "服务申请", retrieval_mode="hybrid", limit=21).status_code == 422
    assert search(api, pid, release, token, "a" * 1001, limit=21).status_code == 200
    draft = api.post(
        f"/api/v1/projects/{pid}/search",
        headers={"Authorization": "Bearer " + token["token"]},
        json={"analysis_set_id": draft_id, "query": "服务申请", "retrieval_mode": "keyword"},
    )
    assert draft.status_code == 403


def test_reference_expansion_filters_targets_before_the_candidate_limit(materials):
    api, service, owner, manager, projects = materials
    pid, aid = projects[0]
    query = "batchretryentry"
    links = "\n".join(f"- [Rule {i}](rule-{i}.md#detail)" for i in range(20))
    raw = zip_docs([
        ("entry.md", f"# Entry\n\n{query}.\n\n{links}"),
        *((f"rule-{i}.md", f"# Rule {i}\n\n## Detail\n\nThreshold {i}.") for i in range(20)),
    ])
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", raw, filename="rules.zip")
    test_materials.activate(service, owner, manager, pid, aid, [package])
    documents = service.workspace(owner, pid, aid)["documents"]
    source = next(document for document in documents if document["name"] == "Entry")
    release = service.save_snapshot(owner, pid, {"analysis_set_id": aid}, uid())
    token = service.create_token(owner, pid, {"name": "module reader", "scopes": ["knowledge:read"]})
    references = api.post(
        f"/api/v4/projects/{pid}/document-references/query",
        headers={"Authorization": "Bearer " + token["token"]},
        json={
            "release_id": release["id"], "document_id": source["entity_id"],
            "revision_id": source["entity_revision_id"], "direction": "outgoing",
        },
    )
    assert references.status_code == 200, references.text
    occurrences = references.json()["data"]["items"]
    assert len(occurrences) == 20
    # Keep only one target past the unfiltered candidate limit in the module.
    edge = max(occurrences, key=lambda item: item["reference_id"])
    section_entities = []
    for label in ("source", "target"):
        document = service.get_document(owner, edge[f"{label}_document_id"], edge[f"{label}_document_revision_id"])
        section_entities.append(next(
            item["entity_id"] for item in document["sections"] if item["revision_id"] == edge[f"{label}_section_revision_id"]
        ))
    modules = ModuleService(service)
    module = modules.create(owner, pid, {"key": "retry-rules", "name": "Retry rules"})
    modules.set_members(owner, pid, module["id"], {
        "release_id": release["id"], "entity_ids": section_entities,
    }, module["row_version"])

    response = search(
        api, pid, release, token, query, retrieval_mode="keyword", kinds=["section"],
        include_references=True, limit=8, module_id=module["id"],
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["retrieval"]["reference_result_count"] == 1
    assert [hit["entity"]["entity_revision_id"] for hit in result["data"]] == [
        edge["source_section_revision_id"], edge["target_section_revision_id"],
    ]
    assert result["data"][1]["reference_path"]["reference_id"] == edge["reference_id"]


def test_saved_search_keeps_older_section_and_explicit_embedding_downgrade(corpus):
    _, api, service, owner, pid, aid, release, token = corpus
    aid = KnowledgeService(service).clone(owner, pid, aid, "Draft Revision", uid())["id"]
    document = service.workspace(owner, pid, aid)["documents"][0]
    revision = service.get_document(owner, document["entity_id"], document["entity_revision_id"])
    service.save_document(
        owner, document["entity_id"],
        {
            "analysis_set_id": aid,
            "base_revision_id": document["entity_revision_id"],
            "markdown": revision["markdown"].replace("逐笔确认", "统一核销"),
        },
        revision["row_version"],
    )
    latest = service.save_snapshot(owner, pid, {"analysis_set_id": aid}, uid())
    options = {"retrieval_mode": "auto", "kinds": ["section"]}
    old = search(api, pid, release, token, "偏远区域批量减免", **options).json()
    new = search(api, pid, latest, token, "偏远区域批量减免", **options).json()
    assert old["retrieval"]["degraded_reason"] == new["retrieval"]["degraded_reason"] == "embedding_disabled"
    assert "逐笔确认" in old["data"][0]["excerpt"] and "统一核销" in new["data"][0]["excerpt"]
    assert old["data"][0]["locator"]["section_revision_id"] != new["data"][0]["locator"]["section_revision_id"]


@pytest.fixture
def indexed(corpus, monkeypatch):
    _, _, service, owner, pid, _, _, _ = corpus
    calls = []

    def embed(config, body):
        assert config["protocol"] == "embeddings"
        calls.append(body["input"])
        assert body["model"].startswith("text-embedding")
        return {
            "usage": {"total_tokens": len(body["input"])},
            "data": [
                {
                    "index": index,
                    "embedding": ([1, 0] if "偏远区域" in value or "waiver" in value else [0, 1])
                    + [0] * (body["dimensions"] - 2),
                }
                for index, value in enumerate(body["input"])
            ],
        }

    monkeypatch.setattr(ai_gateway, "request_model", embed)
    with service.db() as db:
        policy = ModelPolicy(
            id=uid(),
            project_id=pid,
            settings={
                "enabled": True,
                "allow_external": True,
                "endpoint": "https://synthetic-provider.invalid/v1",
                "model_id": "unused-answer-model",
            },
        )
        db.add(policy)
    rag = service._search_assistant.rag
    rag.save(owner, pid, RagSettings(enabled=True, dimensions=64))
    return (*corpus, rag, calls)


def _query_count(rag):
    with rag.store.db() as db:
        return db.execute("SELECT COUNT(*) FROM queries").fetchone()[0]


def test_vector_lookup_uses_only_existing_exact_index_and_query_cache(indexed):
    _, api, service, owner, pid, _, release, token, rag, calls = indexed
    response = search(api, pid, release, token, "bulk waiver", retrieval_mode="hybrid")
    assert response.json()["retrieval"]["degraded_reason"] == "index_unavailable"
    assert not calls and _query_count(rag) == 0

    export = rag.export_index(owner, pid, release_id=release["id"])
    assert export["coverage"]["complete"]
    calls.clear()
    with service.db() as db:
        jobs_before = db.scalar(select(func.count(Job.id)))
        revisions_before = db.scalar(select(func.count(Revision.id)))
    keyword = search(api, pid, release, token, "bulk waiver", retrieval_mode="keyword").json()
    assert keyword["data"] == []
    response = search(api, pid, release, token, "bulk waiver", retrieval_mode="auto")
    assert response.status_code == 200, response.text
    result = response.json()
    assert calls == [["bulk waiver"]]
    assert result["retrieval"]["used_mode"] == "hybrid"
    semantic = result["data"][0]
    assert semantic["match_kind"] == "semantic" and "偏远区域批量减免" in semantic["excerpt"]
    assert _query_count(rag) == 1
    assert search(api, pid, release, token, "bulk waiver", retrieval_mode="auto").json()["data"] == result["data"]
    assert calls == [["bulk waiver"]]
    with service.db() as db:
        assert db.scalar(select(func.count(Job.id))) == jobs_before
        assert db.scalar(select(func.count(Revision.id))) == revisions_before

    # Same text in a different model/dimensional space cannot reuse query or
    # chapter vectors from the previous model.
    rag.save(owner, pid, RagSettings(enabled=True, model_id="text-embedding-other", dimensions=128))
    changed = search(api, pid, release, token, "bulk waiver", retrieval_mode="auto").json()
    assert changed["retrieval"]["degraded_reason"] == "index_unavailable"
    assert changed["data"] == [] and calls == [["bulk waiver"]]


def test_partial_invalid_index_and_provider_errors_degrade_safely(indexed, monkeypatch):
    _, api, _, owner, pid, _, release, token, rag, calls = indexed
    rag.export_index(owner, pid, release_id=release["id"])
    calls.clear()
    with rag.store.db() as db:
        db.execute("DELETE FROM chunks WHERE id IN (SELECT id FROM chunks WHERE project=? LIMIT 1)", (pid,))
    partial = search(api, pid, release, token, "服务申请", retrieval_mode="auto").json()
    assert partial["retrieval"]["degraded_reason"] == "index_partial"
    assert partial["retrieval"]["used_mode"] == "hybrid"

    def limited(_config, _body):
        raise DomainError("VKS_DEPENDENCY_UNAVAILABLE", "private provider details", 503, {"upstream_status": 429})

    monkeypatch.setattr(ai_gateway, "request_model", limited)
    response = search(api, pid, release, token, "批量减免", retrieval_mode="hybrid")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["retrieval"]["degraded_reason"] == "provider_unavailable" and data["data"]
    assert data["retrieval"]["used_mode"] == "keyword" and "private provider" not in response.text

    with rag.store.db() as db:
        db.execute("UPDATE chunks SET content='unverified search text' WHERE project=?", (pid,))
    response = search(api, pid, release, token, "批量减免", retrieval_mode="auto").json()
    assert response["retrieval"]["degraded_reason"] == "index_revision_mismatch"
    assert "unverified search text" not in json.dumps(response)


@pytest.mark.parametrize("revoke", ["credential", "visibility"])
def test_revocation_during_external_search_fails_closed(indexed, monkeypatch, revoke):
    _, api, service, owner, pid, _, release, token, rag, _ = indexed
    rag.export_index(owner, pid, release_id=release["id"])
    provider = ai_gateway.request_model
    start = _query_count(rag)

    def reclassify(config, body):
        if revoke == "credential":
            service.revoke_token(owner, pid, token["id"])
        else:
            with service.db() as db:
                artifacts = db.scalars(select(Artifact).where(Artifact.project_id == pid))
                for artifact in artifacts:
                    artifact.sensitivity = "confidential"
        return provider(config, body)

    monkeypatch.setattr(ai_gateway, "request_model", reclassify)
    response = search(api, pid, release, token, "bulk waiver", retrieval_mode="hybrid")
    assert response.status_code in (401, 412), response.text
    assert response.json()["error"]["code"] == (
        "VKS_UNAUTHENTICATED" if revoke == "credential" else "VKS_VERSION_CONFLICT"
    )
    assert "data" not in response.json() and _query_count(rag) == start


@pytest.mark.parametrize("invalidate", ["expiry", "key_rotation"])
def test_oauth_credential_revalidated_after_external_search(indexed, monkeypatch, invalidate):
    _, api, service, owner, pid, _, release, _, rag, calls = indexed
    rag.export_index(owner, pid, release_id=release["id"])
    calls.clear()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    public.update(kid="search-test", alg="RS256", use="sig")
    issuer_id = uid()
    principal_id = uid()
    issuer_url = "https://search-test.invalid"
    audience = "https://vks-test.invalid/mcp"
    with service.db() as db:
        db.add(OAuthIssuer(id=issuer_id, issuer=issuer_url, audience=audience, jwks={"keys": [public]}))
        db.flush()
        db.add(OAuthPrincipal(id=principal_id, issuer_id=issuer_id, subject="reader", client_id="search"))
        db.flush()
        db.add(
            OAuthGrant(
                id=uid(), principal_id=principal_id, project_id=pid, created_by=owner.id, scopes=["knowledge:read"]
            )
        )
    issued_at = datetime.now(UTC)
    expires_at = issued_at + timedelta(minutes=1)
    token = jwt.encode(
        {
            "iss": issuer_url,
            "aud": audience,
            "sub": "reader",
            "client_id": "search",
            "scope": "knowledge:read",
            "iat": int(issued_at.timestamp()),
            "exp": int(expires_at.timestamp()),
        },
        key,
        algorithm="RS256",
        headers={"kid": "search-test"},
    )
    provider = ai_gateway.request_model

    class ExpiredJWTClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (expires_at + timedelta(seconds=1)).astimezone(tz)

    def invalidate_credential(config, body):
        if invalidate == "expiry":
            monkeypatch.setattr(jwt.api_jwt, "datetime", ExpiredJWTClock)
        else:
            replacement = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            replacement_public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(replacement.public_key()))
            with service.db() as db:
                db.get(OAuthIssuer, issuer_id).jwks = {"keys": [{**replacement_public, "kid": "replacement"}]}
        return provider(config, body)

    monkeypatch.setattr(ai_gateway, "request_model", invalidate_credential)
    start = _query_count(rag)
    response = search(api, pid, release, {"token": token}, "bulk waiver", retrieval_mode="hybrid")
    assert calls == [["bulk waiver"]]
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "VKS_UNAUTHENTICATED"
    assert "data" not in response.json() and _query_count(rag) == start


def test_cancellation_reaches_worker_during_embedding(indexed, monkeypatch):
    _, _, service, owner, pid, _, release, _, rag, _ = indexed
    rag.export_index(owner, pid, release_id=release["id"])
    control, started = SearchControl(), Event()
    result = {}

    def mock(config, _body):
        started.set()
        assert control.cancelled.wait(3)
        config["_search_call"].check()
        pytest.fail("cancelled lookup reached the provider result")

    def work():
        try:
            service.search(
                owner, pid, {"release_id": release["id"], "query": "bulk waiver", "retrieval_mode": "hybrid"},
                control=control,
            )
        except DomainError as exc:
            result["code"] = exc.code

    monkeypatch.setattr(ai_gateway, "request_model", mock)
    worker = Thread(target=work)
    worker.start()
    try:
        assert started.wait(3)
        before = monotonic()
        control.cancel()
        worker.join(timeout=3)
    finally:
        control.cancel()
        worker.join(timeout=3)
    assert not worker.is_alive() and monotonic() - before < 3
    assert result["code"] == "VKS_CANCELLED" and _query_count(rag) == 0


@pytest.mark.parametrize("stop", ["timeout", "disconnect", "mcp_disconnect"])
def test_live_embedding_transport_closes_on_timeout_or_disconnect(indexed, monkeypatch, stop):
    app, api, service, owner, pid, _, release, token, rag, _ = indexed
    connected, closed = Event(), Event()

    class Observer(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            connected.set()
            self.connection.settimeout(8)
            if self.rfile.read(1) == b"":
                closed.set()

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Observer) as provider:
        thread = Thread(target=provider.serve_forever, daemon=True)
        thread.start()
        try:
            origin = f"http://127.0.0.1:{provider.server_port}"
            monkeypatch.setenv("VKS_MODEL_ALLOWED_ORIGINS", origin)
            monkeypatch.setenv("VKS_MODEL_ALLOW_LOOPBACK", "1")
            with service.db() as db:
                row = db.scalar(select(ModelPolicy).where(ModelPolicy.project_id == pid))
                row.settings = {**row.settings, "endpoint": origin + "/v1"}
            rag.export_index(owner, pid, release_id=release["id"])
            monkeypatch.setattr(ai_gateway, "request_model", REAL_REQUEST_MODEL)
            if stop == "timeout":
                monkeypatch.setattr("vks_api.knowledge_search.EMBEDDING_SECONDS", 0.75)
                started = monotonic()
                result = search(api, pid, release, token, "偏远区域", retrieval_mode="hybrid").json()
                assert monotonic() - started < 3
                assert connected.is_set()
                assert result["retrieval"]["used_mode"] == "keyword" and result["data"]
                assert result["retrieval"]["degraded_reason"] == "provider_unavailable"
            else:
                search_args = {
                    "release_id": release["id"], "query": "偏远区域", "retrieval_mode": "hybrid",
                }
                with ExitStack() as stack:
                    url = stack.enter_context(live_api(app))
                    path = f"/api/v1/projects/{pid}/search"
                    extra_headers = ""
                    body = json.dumps(search_args).encode()
                    if stop == "mcp_disconnect":
                        gateway = create_http_app(APIBridge(url), REQUIREMENTS_READONLY)
                        url = stack.enter_context(live_api(gateway))
                        path = "/mcp"
                        extra_headers = (
                            "Accept: application/json, text/event-stream\r\n"
                            f"Mcp-Protocol-Version: {LATEST_PROTOCOL_VERSION}\r\n"
                        )
                        body = json.dumps({
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {"name": "search_knowledge", "arguments": {"project_id": pid, **search_args}},
                        }).encode()
                    parsed = urlsplit(url)
                    with socket.create_connection((parsed.hostname, parsed.port), timeout=3) as client:
                        headers = (
                            f"POST {path} HTTP/1.1\r\n"
                            f"Host: {parsed.netloc}\r\n"
                            f"Authorization: Bearer {token['token']}\r\n"
                            f"{extra_headers}"
                            f"Content-Length: {len(body)}\r\nContent-Type: application/json\r\n\r\n"
                        )
                        client.sendall(headers.encode() + body)
                        assert connected.wait(3)
                    assert closed.wait(2)
            assert closed.wait(2) and _query_count(rag) == 0
        finally:
            provider.shutdown()
            thread.join(timeout=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_sdk_reads_enhanced_search_without_edit_or_export_scope(corpus, transport):
    app, _, _, _, pid, _, release, token = corpus
    with live_api(app) as url:
        async with connect(transport, url, token["token"]) as sdk:
            await sdk.initialize()
            result = await sdk.call_tool(
                "search_knowledge",
                {
                    "project_id": pid,
                    "release_id": release["id"],
                    "query": "偏远区域批量减免逐笔确认",
                    "retrieval_mode": "auto",
                    "kinds": ["section"],
                },
            )
            assert not result.isError, result
            public = result.structuredContent
            assert public["scope"]["release_id"] == release["id"]
            assert public["retrieval"]["degraded_reason"] == "embedding_disabled"
            hit = public["data"][0]
            assert hit["locator"]["document_revision_id"] == hit["document_revision_id"]
            assert "逐笔确认" in hit["excerpt"]


def test_saved_search_batches_artifact_access_and_document_membership(materials):
    from sqlalchemy import event

    web, service, owner, manager, projects = materials
    pid, aid = projects[0]
    corpus_size = 32
    archive = zip_docs(
        (f"rule-{i}.md", f"# Rule {i}\n\nkeyword{i:02d} [next](rule-{(i + 1) % corpus_size}.md)".encode())
        for i in range(corpus_size)
    )
    package = test_materials.stage(service, owner, manager, pid, aid, "documents", archive, filename="rules.zip")
    test_materials.activate(service, owner, manager, pid, aid, [package])
    saved = manager.checkpoint(owner, pid, aid, "Rules", uid())
    token = service.create_token(owner, pid, {"name": "rules reader", "scopes": ["knowledge:read"]})["token"]
    per_artifact = per_document = 0

    def count_individual_reads(_conn, _cursor, statement, _params, _context, _many):
        nonlocal per_artifact, per_document
        sql = " ".join(statement.lower().split())
        per_artifact += int("from artifact where artifact.id = " in sql)
        per_document += int("count(distinct(entity_revision.entity_id))" in sql and "json_each" in sql)

    event.listen(service.engine, "before_cursor_execute", count_individual_reads)
    try:
        catalog = web.get(
            f"/api/v3/projects/{pid}/interactive/catalog", params={"release_id": saved["id"]},
            headers={"Authorization": "Bearer " + token},
        )
        assert catalog.status_code == 200 and len(catalog.json()["data"]["documents"]) == corpus_size
        response = web.post(
            f"/api/v1/projects/{pid}/search",
            json={"release_id": saved["id"], "query": "keyword00", "kinds": ["section"],
                  "retrieval_mode": "keyword", "include_references": True},
            headers={"Authorization": "Bearer " + token},
        )
    finally:
        event.remove(service.engine, "before_cursor_execute", count_individual_reads)
    assert response.status_code == 200, response.text
    assert response.json()["data"][0]["entity"]["name"] == "Rule 0"
    assert per_artifact < corpus_size and per_document < corpus_size
