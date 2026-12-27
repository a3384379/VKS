"""Private derived reading editions, keyed by the visible evidence, outside the proof graph."""
import json
from threading import Lock
from typing import Literal
from uuid import UUID

from packages.private_files import read_private_file, write_private_file

from .business_graph_contracts import GraphDigest, GraphKey, GraphRecord
from .graph_digest import compose, digest, materials, gap_model_config
from .service import DomainError

_lock = Lock()


class EditionRequest(GraphRecord):
    analysis_set_id: UUID
    graph_key: GraphKey
    scene_key: GraphKey
    action: Literal["preview", "apply", "rollback"]
    version: GraphDigest | None = None


def folder(service, pid, graph, scene):
    return service.data_dir / "graph-readings" / digest([pid, graph, scene])


def read(path):
    try:
        return json.loads(read_private_file(path, 16 * 1024 * 1024))
    except FileNotFoundError:
        return {}


def save(path, value):
    raw = json.dumps(value, ensure_ascii=False).encode()
    if len(raw) > 16 * 1024 * 1024:
        raise DomainError("VKS_LIMIT_EXCEEDED", "整理内容过长", 422)
    path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    write_private_file(path, raw)


def signature(label, step, sources):
    return digest([label, step.model_dump(mode="json"), [
        [k, str(sources[k].document_revision_id), str(sources[k].section_revision_id), sources[k].claim]
        for k in step.evidence_keys if k in sources
    ]])


def signatures(scene):
    sources = {e.key: e for e in scene.evidence}
    return {step.key: signature(scene.label, step, sources) for step in scene.steps}


def display(step, facts, manual=False):
    # A user-authored action remains verbatim, including its Markdown.
    if manual or not facts:
        return step.model_copy(update={"knowledge": []})
    groups = {}
    for item in facts:
        groups.setdefault(item["kind"], []).append(item["fact"])
    paragraphs = []
    for title in ("操作", "条件", "规则", "异常", "结果"):
        if title in groups:
            lines = groups[title]
            body = lines[0] if len(lines) == 1 else "\n".join("- " + line for line in lines)
            paragraphs.append(body if len(groups) == 1 or title == "操作" else f"**{title}**\n\n{body}")
    action = "\n\n".join(paragraphs)
    if not 0 < len(action) <= 2000:
        raise DomainError("VKS_LIMIT_EXCEEDED", "整理结果超出节点说明长度", 422)
    return step.model_copy(update={"action": action, "knowledge": []})


def project(service, pid, graph, scene, steps, evidence):
    active = read(folder(service, pid, graph.graph_key, scene.key) / "active.json")
    if not active:
        return steps
    lettering = getattr(graph, "lettering", {}).get(scene.key, {})
    result = []
    for step in steps:
        if active["basis"].get(step.key) == signature(scene.label, step, evidence):
            edited = lettering.get(step.key)
            step = display(step, active["items"][step.key], bool(edited and edited.action))
        result.append(step)
    return result


def _reusable(graphs, actor, pid, aid, scene, prior):
    """Replay a prior step signature with old IDs only after checking both complete chapters."""
    from .business_graph_contracts import GraphEvidenceInput
    from .graph_review_sources import write_equivalence
    from .models import Revision

    sources = {e.key: e for e in scene.evidence}
    previous = prior.get("sources", {})
    result = {}
    with graphs.reading.db() as s:
        equivalent = None
        for step in scene.steps:
            signed = prior.get("basis", {}).get(step.key)
            if not signed:
                continue
            if signed == signature(scene.label, step, sources):
                result[step.key] = prior["items"][step.key]
                continue
            keys = set(step.evidence_keys)
            if not keys or not keys <= previous.keys() or not keys <= sources.keys():
                continue
            originals = {}
            for key in keys:
                current = sources[key]
                did, sid = previous[key]
                originals[key] = current.model_copy(update={"document_revision_id": did, "section_revision_id": sid})
            if signed != signature(scene.label, step, originals):
                continue
            if equivalent is None:
                analysis, _ = graphs.reading.baseline(s, actor, pid, analysis_set_id=aid, graph=True)
                choices, _ = graphs.reading.selections(s, analysis, None)
                equivalent = write_equivalence(graphs, s, actor, pid, choices)
            chapters = {}
            for key in keys:
                pair = []
                for ref in (originals[key], sources[key]):
                    chapter = s.get(Revision, str(ref.section_revision_id))
                    if not chapter or chapter.project_id != pid:
                        break
                    pair.append(GraphEvidenceInput(
                        key=key, claim=ref.claim, document_revision_id=ref.document_revision_id,
                        section_revision_id=ref.section_revision_id, content_sha256=chapter.content_sha256,
                    ))
                if len(pair) != 2 or not equivalent(*pair):
                    break
                chapters[key] = chapter.content
            facts = prior["items"][step.key]
            if keys == chapters.keys() and facts and all(
                f.get("key") in chapters and f.get("quote") and chapters[f["key"]].count(f["quote"]) == 1
                for f in facts
            ):
                result[step.key] = facts
    return result


def stage(path, scene, items, previous):
    basis = signatures(scene)
    if basis.keys() != items.keys():
        raise DomainError("VKS_VERSION_CONFLICT", "场景步骤已变化", 409)
    for step in scene.steps:
        display(step, items[step.key])
    edition = {"basis": basis, "items": items, "sources": {
        e.key: [str(e.document_revision_id), str(e.section_revision_id)] for e in scene.evidence
    }}
    edition["version"] = digest(edition)
    edition["base"] = previous.get("version")
    save(path / "preview.json", edition)
    return edition


def activate(path, scene, version, *, rollback=False):
    with _lock:
        current = read(path / "active.json")
        target = read(path / ("previous.json" if rollback else "preview.json"))
        if version and not rollback and current.get("version") == version:
            return current
        if not version or (current if rollback else target).get("version") != version:
            raise DomainError("VKS_VERSION_CONFLICT", "请重新读取整理版本", 409)
        if (not rollback and target["base"] != current.get("version")) or (
                target and target["basis"] != signatures(scene)):
            raise DomainError("VKS_VERSION_CONFLICT", "场景、人工文字或依据已变化，请重新整理", 409)
        save(path / "previous.json", current)
        save(path / "active.json", target)
        return target


_generating = set()


def run(graphs, actor, pid, form):
    if form.action != "preview":
        return _execute(graphs, actor, pid, form)
    key = (pid, form.graph_key, form.scene_key)
    with _lock:
        if key in _generating:
            raise DomainError("VKS_STATE_CONFLICT", "该场景正在整理，请稍后读取预览", 409)
        _generating.add(key)
    try:
        return _execute(graphs, actor, pid, form)
    finally:
        with _lock:
            _generating.discard(key)


def _execute(graphs, actor, pid, form):
    service = graphs.links.service
    with service.db() as db:
        service.require(db, actor, pid, "knowledge:edit")
    scene = graphs.scenario(actor, pid, None, form.graph_key, form.scene_key, aid=str(form.analysis_set_id))
    path = folder(service, pid, form.graph_key, form.scene_key)
    if form.action != "preview":
        applied = activate(path, scene, form.version, rollback=form.action == "rollback")
        return {"version": applied.get("version")}
    prior = read(path / "active.json")
    basis = signatures(scene)
    preview = read(path / "preview.json")
    if preview.get("basis") != basis or preview.get("base") != prior.get("version"):
        config = gap_model_config(service, actor, pid)
        with service.db() as db:
            material = materials(db, pid, scene, config)
        items = _reusable(graphs, actor, pid, str(form.analysis_set_id), scene, prior)
        steps = [step for step in scene.steps if step.key not in items]
        if steps:
            from .graph_edition_usage import edition_scope

            token = edition_scope.set((str(form.analysis_set_id), form.graph_key, form.scene_key))
            try:
                items.update(compose(service, actor, pid, scene, steps, config, material))
            finally:
                edition_scope.reset(token)
            current = graphs.scenario(actor, pid, None, form.graph_key, form.scene_key, aid=str(form.analysis_set_id))
            if signatures(current) != basis or config != gap_model_config(service, actor, pid):
                raise DomainError("VKS_VERSION_CONFLICT", "整理期间场景、依据或模型设置已变化", 409)
        preview = stage(path, scene, items, prior)
    return {"version": preview["version"], "active": prior.get("version"),
            "changes": [{"label": step.label, "before": step.action, "facts": preview["items"][step.key]}
                        for step in scene.steps]}


def refresh(graphs, actor, pid, aid, graph_key, *, allow_generation=True):
    """Only maintain previously adopted editions. Never change proof or graph content."""
    service = graphs.links.service
    pending = False
    for scene in graphs.summary(actor, pid, None, graph_key, aid=aid).scenarios:
        path = folder(service, pid, graph_key, scene.key)
        active = read(path / "active.json")
        if not active:
            continue
        current = graphs.scenario(actor, pid, None, graph_key, scene.key, aid=aid)
        basis = signatures(current)
        if active["basis"] == basis:
            continue
        if not allow_generation:
            items = _reusable(graphs, actor, pid, aid, current, active)
            if items.keys() != basis.keys():
                pending = True
                continue
            with _lock:
                if read(path / "active.json") != active or read(path / "preview.json") not in ({}, active):
                    pending = True
                    continue
                updated = stage(path, current, items, active)
                save(path / "previous.json", active)
                save(path / "active.json", updated)
            continue
        form = EditionRequest(analysis_set_id=aid, graph_key=graph_key, scene_key=scene.key, action="preview")
        preview = run(graphs, actor, pid, form)
        if preview["active"] != active["version"]:
            continue
        if any(not change["facts"] and active["basis"].get(step.key) != basis[step.key]
               for step, change in zip(current.steps, preview["changes"], strict=True)):
            raise DomainError("VKS_INVALID_EVIDENCE", "新依据不足以整理全部变更步骤", 422)
        run(graphs, actor, pid, form.model_copy(update={"action": "apply", "version": preview["version"]}))
    return pending
