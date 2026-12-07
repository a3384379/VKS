"""Business issues have their own scope, evidence and append-only history."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Header, Query, Request
from pydantic import Field, model_validator
from sqlalchemy import select, tuple_

from .business_graph_contracts import GraphDigest, GraphLabel, GraphRecord, GraphText
from .graph_evolution_contracts import Passage, ShortText
from .graph_evolution_evidence import resolve_saved_passages
from .graph_evolution_models import GraphBusinessIssue, GraphBusinessIssueRevision
from .prototype_contracts import PrototypeEnvelope
from .service import Actor, DomainError

IssueState = Literal["candidate", "confirmed", "remediating", "closed"]


class BusinessScope(GraphRecord):
    workflow: ShortText
    environment: ShortText
    configuration: ShortText
    applicable_version: ShortText


class IssueEvidenceInput(GraphRecord):
    release_id: UUID
    passage: Passage
    scope: BusinessScope
    kind: Literal["requirement", "observation", "verification"]
    outcome: Literal["requirement_unmet", "requirement_met"] | None = None

    @model_validator(mode="after")
    def valid_outcome(self):
        expected = {"requirement": None, "observation": "requirement_unmet", "verification": "requirement_met"}
        if self.outcome != expected[self.kind]:
            raise ValueError("Evidence role and observed outcome disagree")
        return self

    def identity(self):
        return self.release_id, self.passage.document_revision_id, self.passage.section_revision_id

    def observation_identity(self):
        # Selecting the same sentence twice across saved versions is one observation.
        item = self.passage
        return item.section_revision_id, item.start, item.end


class IssueEvidence(IssueEvidenceInput):
    document_label: str
    section_label: str
    content_sha256: GraphDigest


class IssueFields(GraphRecord):
    title: GraphLabel
    scope: BusinessScope
    impact: GraphText
    assignee: ShortText
    verification_plan: GraphText


class GraphIssueInput(IssueFields):
    evidence: list[IssueEvidenceInput] = Field(min_length=1, max_length=12)


class GraphIssueUpdate(GraphRecord):
    expected_version: int = Field(ge=1)
    state: IssueState
    reason: ShortText
    evidence: list[IssueEvidenceInput] = Field(default_factory=list, max_length=12)


class GraphIssueView(IssueFields):
    id: UUID
    version: int
    state: IssueState
    evidence: list[IssueEvidence]
    reason: str
    updated_at: str


class GraphIssuePage(GraphRecord):
    items: list[GraphIssueView]
    next_cursor: UUID | None = None


class GraphIssueHistory(GraphRecord):
    items: list[GraphIssueView]
    next_before: int | None = None


def missing():
    return DomainError("VKS_NOT_FOUND", "未找到可读取的业务问题", 404)


class GraphIssues:
    def __init__(self, evolution):
        self.evolution = evolution
        self.service = evolution.service

    @staticmethod
    def _row(s, pid, issue_id):
        row = s.get(GraphBusinessIssue, str(issue_id))
        if row is None or row.project_id != pid:
            raise missing()
        return row

    def _evidence(self, s, actor, pid, scope, sources):
        if any(item.scope != scope for item in sources):
            raise DomainError("VKS_INVALID_EVIDENCE", "制度、观察和复测必须对应同一业务范围与配置", 422)
        grouped = {}
        quotes = {}
        for item in sources:
            previous = grouped.get(item.observation_identity())
            quote_identity = (item.passage.section_revision_id, item.kind, item.passage.quote)
            if previous and previous.kind != item.kind:
                raise DomainError("VKS_INVALID_EVIDENCE", "同一段证据不能同时充当制度、现状或复测", 422)
            if quote_identity not in quotes:
                quotes[quote_identity] = item
                grouped[item.observation_identity()] = item
        unique = list(quotes.values())
        if len(unique) > 24:
            raise DomainError("VKS_LIMIT_EXCEEDED", "单个业务问题最多保留 24 段证据", 413)

        resolved = resolve_saved_passages(self.evolution, s, actor, pid, unique)
        evidence = []
        for item in unique:
            document, section = resolved[item.identity()]
            if isinstance(item, IssueEvidence) and item.content_sha256 != section.content_sha256:
                raise DomainError("VKS_INVALID_EVIDENCE", "业务问题引文的章节摘要发生变化", 422)
            evidence.append(IssueEvidence(
                **item.model_dump(exclude={"document_label", "section_label", "content_sha256"}),
                document_label=document.name, section_label=section.name, content_sha256=section.content_sha256,
            ))
        return evidence

    def _view(self, s, actor, pid, row, revision):
        if revision is None:
            raise missing()
        record = GraphIssueView.model_validate(revision.content)
        record.evidence = self._evidence(s, actor, pid, record.scope, record.evidence)
        return record

    def _append(self, s, actor, pid, row, fields, evidence, reason):
        from .models import now

        result = GraphIssueView(
            **fields.model_dump(), id=row.id, state=row.state, version=row.version,
            evidence=evidence, reason=reason, updated_at=now(),
        )
        s.add(GraphBusinessIssueRevision(
            issue_id=row.id, version=row.version, actor_id=actor.id, reason=reason,
            content=result.model_dump(mode="json"),
        ))
        self.service.audit(s, actor, pid, "graph.issue." + row.state, row.id, metadata={"version": row.version})
        return {"id": row.id, "version": row.version}

    def _replay(self, s, actor, pid, receipt):
        row = self._row(s, pid, receipt["id"])
        current = s.get(GraphBusinessIssueRevision, (row.id, row.version))
        current_view = self._view(s, actor, pid, row, current)
        if row.version == receipt["version"]:
            return current_view
        return self._view(s, actor, pid, row, s.get(GraphBusinessIssueRevision, (row.id, receipt["version"])))

    def create(self, actor, pid, form, key):
        with self.evolution.authoring.generator._write_session(pid) as s:
            self.service.require(s, actor, pid, "knowledge:edit")

            def create():
                evidence = self._evidence(s, actor, pid, form.scope, form.evidence)
                if {item.kind for item in evidence} != {"requirement"}:
                    raise DomainError("VKS_INVALID_EVIDENCE", "候选须记录适用制度，现状和复测依据在核实时登记", 422)
                row = GraphBusinessIssue(project_id=pid, state="candidate", version=1)
                s.add(row)
                s.flush()
                fields = IssueFields.model_validate(form.model_dump(exclude={"evidence"}))
                return self._append(s, actor, pid, row, fields, evidence, "登记待核实候选")

            receipt = self.service.idem(s, actor, pid, "graph.issue.create", key, form.model_dump(mode="json"), create)
            return self._replay(s, actor, pid, receipt)

    def update(self, actor, pid, issue_id, form, key):
        with self.evolution.authoring.generator._write_session(pid) as s:
            self.service.require(s, actor, pid, "knowledge:edit")
            row = self._row(s, pid, issue_id)
            current = s.get(GraphBusinessIssueRevision, (row.id, row.version))
            view = self._view(s, actor, pid, row, current)

            def update():
                if form.expected_version != row.version:
                    raise DomainError("VKS_VERSION_CONFLICT", "业务问题已更新，请重新核对", 412)
                allowed = {
                    "candidate": {"candidate", "confirmed"}, "confirmed": {"confirmed", "remediating"},
                    "remediating": {"remediating", "closed"}, "closed": set(),
                }
                if form.state not in allowed[row.state]:
                    raise DomainError("VKS_STATE_CONFLICT", "当前业务问题状态无法执行此操作", 409)
                evidence = self._evidence(s, actor, pid, view.scope, [*view.evidence, *form.evidence])
                kinds = {item.kind for item in evidence}
                if form.state in ("confirmed", "remediating", "closed") and "observation" not in kinds:
                    raise DomainError("VKS_INVALID_EVIDENCE", "确认问题需要同一业务范围内的实际反证", 422)
                if form.state == "closed" and "verification" not in kinds:
                    raise DomainError("VKS_INVALID_EVIDENCE", "关闭前需要复测证据", 422)
                if form.state != "closed" and "verification" in kinds:
                    raise DomainError("VKS_INVALID_EVIDENCE", "复测依据须在核实并关闭问题时登记", 422)
                row.version += 1
                row.state = form.state
                fields = IssueFields(**{field: getattr(view, field) for field in IssueFields.model_fields})
                return self._append(s, actor, pid, row, fields, evidence, form.reason)

            payload = {"id": row.id, **form.model_dump(mode="json")}
            receipt = self.service.idem(s, actor, pid, "graph.issue.update", key, payload, update)
            return self._replay(s, actor, pid, receipt)

    def list(self, actor, pid, state, after, limit):
        with self.evolution.graphs.reading.db() as s:
            self.service.require(s, actor, pid)
            query = (
                select(GraphBusinessIssue, GraphBusinessIssueRevision)
                .join(GraphBusinessIssueRevision, (GraphBusinessIssueRevision.issue_id == GraphBusinessIssue.id)
                      & (GraphBusinessIssueRevision.version == GraphBusinessIssue.version))
                .where(GraphBusinessIssue.project_id == pid)
                .order_by(GraphBusinessIssue.created_at.desc(), GraphBusinessIssue.id.desc())
            )
            if state:
                query = query.where(GraphBusinessIssue.state == state)
            if after:
                cursor = self._row(s, pid, after)
                self._view(s, actor, pid, cursor, s.get(GraphBusinessIssueRevision, (cursor.id, cursor.version)))
                query = query.where(tuple_(GraphBusinessIssue.created_at, GraphBusinessIssue.id)
                                    < (cursor.created_at, cursor.id))
            items = []
            for row, revision in s.execute(query):
                try:
                    items.append(self._view(s, actor, pid, row, revision))
                except DomainError as error:
                    if error.status not in (403, 404, 422):
                        raise
                    continue
                if len(items) > limit:
                    break
            return GraphIssuePage(items=items[:limit], next_cursor=items[limit - 1].id if len(items) > limit else None)

    def history(self, actor, pid, identity, before, limit):
        with self.evolution.graphs.reading.db() as s:
            self.service.require(s, actor, pid)
            row = self._row(s, pid, identity)
            current = self._view(s, actor, pid, row, s.get(GraphBusinessIssueRevision, (row.id, row.version)))
            items = [current] if before is None else []
            stop = current.version if before is None else min(before, current.version + 1)
            for revision in s.scalars(select(GraphBusinessIssueRevision).where(
                GraphBusinessIssueRevision.issue_id == row.id, GraphBusinessIssueRevision.version < stop,
            ).order_by(GraphBusinessIssueRevision.version.desc())):
                try:
                    items.append(self._view(s, actor, pid, row, revision))
                except DomainError as error:
                    if error.status not in (403, 404, 422):
                        raise
                    continue
                if len(items) > limit:
                    break
            return GraphIssueHistory(items=items[:limit], next_before=items[limit - 1].version if len(items) > limit else None)


def install_graph_issues(app, evolution, actor, envelope, prefix):
    issues = GraphIssues(evolution)
    Principal = Annotated[Actor, Depends(actor)]
    Key = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=90)]

    @app.get(prefix + "/issues", response_model=PrototypeEnvelope[GraphIssuePage])
    def list_graph_issues(
        pid: UUID, request: Request, a: Principal, state: IssueState | None = None, after: UUID | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 30,
    ):
        return envelope(request, issues.list(a, str(pid), state, after, limit))

    @app.post(prefix + "/issues", response_model=PrototypeEnvelope[GraphIssueView], status_code=201)
    def create_graph_issue(pid: UUID, form: GraphIssueInput, key: Key, request: Request, a: Principal):
        return envelope(request, issues.create(a, str(pid), form, key))

    @app.patch(prefix + "/issues/{issue_id}", response_model=PrototypeEnvelope[GraphIssueView])
    def update_graph_issue(pid: UUID, issue_id: UUID, form: GraphIssueUpdate, key: Key, request: Request, a: Principal):
        return envelope(request, issues.update(a, str(pid), issue_id, form, key))

    @app.get(prefix + "/issues/{issue_id}/history", response_model=PrototypeEnvelope[GraphIssueHistory])
    def graph_issue_history(
        pid: UUID, issue_id: UUID, request: Request, a: Principal, before: Annotated[int | None, Query(ge=1)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 30,
    ):
        return envelope(request, issues.history(a, str(pid), issue_id, before, limit))
