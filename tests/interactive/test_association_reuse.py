"""Ranking invariance, permission fences and overlapping association requests."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event

import pytest
from sqlalchemy import select
from vks_api import ai_gateway, association_decisions
from vks_api.ai_gateway import ModelUsage
from vks_api.association_index import PostingPool
from vks_api.association_inference import response_for
from vks_api.interactive_ai import ChapterIndex, InteractiveAssistant, tokens
from vks_api.service import DomainError

from tests.interactive import test_renewal_lineage as lineage

materials = lineage.materials
schedule = lineage.schedule


def test_postings_use_only_current_rows_counts_and_order():
    rows = [{"name": str(n), "document_name": "资源", "revision_id": str(n),
             "content": ("换班" if n % 2 else "上岗") * (n % 3 + 1) + "单位记录"} for n in range(71)]
    pool = PostingPool()
    for subset in (rows, rows[:-2], rows[::-1], [*rows[:2], dict(rows[-1], content="更新排班")], []):
        fresh, shared = ChapterIndex(subset), ChapterIndex(subset, pool=pool)
        assert fresh.norms == shared.norms
        for query in ("换班 记录", "单位 更新排班", "上岗 换班", "无结果"):
            words = tokens(query)
            for word in words:
                assert tuple(fresh.postings.get(word, ())) == tuple(shared.postings.get(word))
            assert fresh.rank(words, preferred={"12"}) == shared.rank(words, preferred={"12"})
    assert 0 < pool.size <= pool.budget
    small = PostingPool(2)
    assert ChapterIndex(rows, pool=small).rank(tokens("上岗")) == ChapterIndex(rows).rank(tokens("上岗"))
    assert not small.parts


def test_default_explicit_preview_protects_existing_rule(schedule, monkeypatch):
    engine, actor, pid, aid, _, _, ordinary, rid, _ = schedule
    form = lineage.guided(engine, actor, pid, aid, ordinary)

    def model(*_):
        return response_for({"title": "排班", "section_revision_ids": [rid], "confidence": .95, "unknowns": [],
                             "explanation": "允许所有人员随时换班。[1]"}, "responses", (100, 20), [])

    monkeypatch.setattr(ai_gateway, "request_model", model)
    with pytest.raises(DomainError) as err:
        engine.reassociate(actor, pid, form, preview=True)
    assert err.value.code == "VKS_INVALID_EVIDENCE"
    assert engine.links.bindings(actor, pid, aid)[0]["point_revision_id"] == form.point_revision_id


def test_overlapping_renewals_pay_once_but_later_request_can_retry(schedule, monkeypatch):
    engine, actor, pid, aid, _, _, ordinary, _, _ = schedule
    form = lineage.guided(engine, actor, pid, aid, ordinary)
    second = InteractiveAssistant(engine.service)
    entered, registered = Event(), Event()
    calls = []
    register = association_decisions.participating

    @contextmanager
    def join(lock, current):
        with register(lock, current):
            if current is not form:
                registered.set()
            yield

    def model(*_):
        calls.append(1)
        entered.set()
        assert registered.wait(10)
        return response_for({"title": "排班", "section_revision_ids": [], "confidence": .1,
                             "unknowns": ["SCOPE_MISMATCH"], "explanation": "依据不适用"},
                            "responses", (100, 20), [])

    monkeypatch.setattr(association_decisions, "participating", join)
    monkeypatch.setattr(ai_gateway, "request_model", model)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(engine.reassociate, actor, pid, form, preview=True)
        assert entered.wait(10)
        other = pool.submit(second.reassociate, actor, pid, form.model_copy(), preview=True)
        assert not first.result()["can_confirm"] and not other.result()["can_confirm"]
    assert len(calls) == 1
    with engine.service.db() as s:
        records = list(s.scalars(select(ModelUsage).where(ModelUsage.project_id == pid)))
        assert [(r.state, r.input_tokens, r.output_tokens) for r in records] == [("succeeded", 100, 20)]
    assert not engine.reassociate(actor, pid, form.model_copy(), preview=True)["can_confirm"]
    assert len(calls) == 2


def test_navigation_hints_share_target_lock_without_collapsing_state():
    from vks_api.maintenance_targets import control_lock

    service = object()

    def lock(**updates):
        return control_lock(service, "p", "a", "source", {"route": "/one", "label": "资料", **updates})

    assert lock() is lock(open_steps=["list", "open"], state="")
    assert lock() is not lock(state="inactive")


def test_cancelled_frontend_does_not_cancel_overlapping_maintenance(schedule, monkeypatch):
    from vks_api.knowledge_prototype_review import verification_instruction
    from vks_api.maintenance_targets import control_lock
    from vks_api.models import Relation

    engine, actor, pid, aid, _, _, ordinary, _, proof = schedule
    service = engine.service
    form = lineage.guided(engine, actor, pid, aid, ordinary)
    with service.db() as s:
        s.get(Relation, form.binding_id).validity_status = "stale"
    form = lineage.guided(engine, actor, pid, aid, ordinary)
    maintenance = lineage.guided(engine, actor, pid, aid, ordinary, instruction=verification_instruction(False),
                                 additional_section_revision_ids=[proof])
    maintenance._maintenance = True
    maintenance._verified_entry = proof
    maintenance._maintenance_usage = []
    entered, registered, cancelled = Event(), Event(), Event()
    calls = []

    def model(_config, body):
        entered.set()
        assert registered.wait(10)
        calls.append(body)
        cancelled.set()
        return response_for({"title": "排班", "section_revision_ids": [], "confidence": .1,
                             "unknowns": ["SCOPE_MISMATCH"], "explanation": {"s1": "", "s2": ""}},
                            "responses", (100, 20), [])

    def live(_session):
        if cancelled.is_set():
            raise DomainError("VKS_CANCELLED", "已取消", 409)

    def background():
        lock = control_lock(service, pid, aid, ordinary.package_id, ordinary.target.model_dump())
        with association_decisions.participating(lock):
            registered.set()
            with lock:
                return InteractiveAssistant(service).reassociate(actor, pid, maintenance, preview=True)

    monkeypatch.setattr(ai_gateway, "request_model", model)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(engine.reassociate, actor, pid, form, preview=True, validate_scope=live)
        assert entered.wait(15)
        other = pool.submit(background)
        with pytest.raises(DomainError) as exc:
            first.result()
        assert exc.value.code == "VKS_CANCELLED"
        result = other.result()
    assert len(calls) == 1 and result["cached"] and not result["can_confirm"]
    assert maintenance._refusal == "SCOPE_MISMATCH" and maintenance._maintenance_usage == []
    with service.db() as s:
        records = list(s.scalars(select(ModelUsage).where(ModelUsage.project_id == pid)))
        assert [(r.input_tokens, r.output_tokens) for r in records] == [(100, 20)]


@pytest.mark.parametrize("before_send", [True, False])
def test_conflict_only_releases_budget_when_proven_unsent(schedule, monkeypatch, before_send):
    engine, actor, pid, aid, _, _, ordinary, _, _ = schedule
    form = lineage.guided(engine, actor, pid, aid, ordinary)
    sent = []

    def conflict(*args):
        raise DomainError("VKS_VERSION_CONFLICT", "关联已变化", 412)

    def send(*args):
        sent.append(True)
        conflict()

    if before_send:
        monkeypatch.setattr(engine, "_unchanged", conflict)
    monkeypatch.setattr(ai_gateway, "request_model", send)
    with pytest.raises(DomainError) as error:
        engine.reassociate(actor, pid, form, preview=True)
    assert error.value.code == "VKS_VERSION_CONFLICT"
    assert len(sent) == int(not before_send)
    with engine.service.db() as s:
        [record] = s.scalars(select(ModelUsage).where(ModelUsage.project_id == pid))
        if before_send:
            assert (record.state, record.input_tokens, record.output_tokens) == ("not_sent", 0, 0)
        else:
            assert record.state == "failed" and record.input_tokens + record.output_tokens == record.reservation_tokens
