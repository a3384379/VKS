"""Find unbound stable controls using the authorized chapter corpus."""

from sqlalchemy import select

from .materials import ROOT, match_target
from .models import Artifact, Entity, Revision, Selection
from .reading import permits_project_model
from .service import canonical, sha


def discover(service, s, actor, pid, aid, config, data, packages):
    from .corpus_cache import corpus_projection, corpus_rows
    from .interactive_ai import InteractiveAssistant, tokens
    from .reading import artifact_policy

    groups = {(v["package"], v["page"]) for v in data.values() if v["old"]}
    wanted = {package for package, _ in groups}
    if not wanted or sum(v["old"] for v in data.values()) > 12:
        return
    choices = dict(
        s.execute(
            select(Selection.entity_id, Selection.entity_revision_id).where(Selection.analysis_set_id == aid)
        ).all()
    )
    occupied = set()
    # Include excluded/manual anchors and controls with a stale binding.
    for row in s.scalars(
        select(Revision)
        .join(Selection, Selection.entity_revision_id == Revision.id)
        .join(Entity, Entity.id == Revision.entity_id)
        .where(Selection.analysis_set_id == aid, Entity.type == "action", Revision.artifact_id.in_(wanted))
    ):
        anchor = row.metadata_json.get("interactive_anchor")
        if anchor:
            target = anchor["target"]
            occupied.add((row.artifact_id, target["route"], tuple(target["frame_path"]), target["label"]))
            occupied.add((row.artifact_id, target["route"], tuple(target["frame_path"]), target["selector"]))

    index = None
    for package in sorted(wanted):
        meta = packages[package].metadata_json[ROOT]
        if meta.get("warnings") or (meta.get("inventory") or {}).get("truncated"):
            continue
        for target in meta.get("targets", []):
            if (package, target["selector"] == "body") not in groups:
                continue
            selector, label = target["selector"], target["label"].strip()
            key = package, target["route"], tuple(target["frame_path"])
            if (
                (
                    selector != "body"
                    and not selector.startswith(("#", "[data-vks-id=", "[data-key=", "[data-testid=", "[id="))
                )
                or target.get("state")
                or target.get("open_steps")
                or (*key, label) in occupied
                or (*key, selector) in occupied
                or not tokens(label)
                or not match_target(target, meta["targets"])
            ):
                continue
            if index is None:
                engine = InteractiveAssistant(service)
                rows = corpus_rows(engine, s, actor, pid, choices, analysis_id=aid)
                # Corpus visibility does not imply permission to send the material.
                permitted = {}
                for _, row in rows:
                    if row.artifact_id and row.artifact_id not in permitted:
                        permitted[row.artifact_id] = permits_project_model(
                            s, pid, s.get(Artifact, row.artifact_id), allow_source=config["allow_source"]
                        )
                rows = [(entity, row) for entity, row in rows if permitted.get(row.artifact_id)]
                chapters, corpus = corpus_projection(
                    engine,
                    s,
                    rows,
                    lambda art: artifact_policy(s, art),
                    for_model=True,
                    allow_source=config["allow_source"],
                )
                index = engine._index(corpus, chapters)
            query = tokens(label)
            hits = []
            for chapter in index.rank(query, label=label):
                text = chapter["content"][:400]
                if "· 原型核对 " in chapter["name"] or len(text.strip()) < 8:
                    continue
                overlap = query.keys() & tokens(chapter["name"] + " " + text).keys()
                if label in chapter["name"] or len(overlap) >= max(2, (len(query) + 1) // 2):
                    hits.append(chapter)
                    if len(hits) > 8:
                        break
            if len(hits) > 8:
                continue
            exact = [c for c in hits if c["name"].strip().casefold() == label.casefold()]
            if len(exact or hits) != 1:
                continue
            chapter = (exact or hits)[0]
            data["candidate." + sha(canonical([package, target]))] = {
                "old": False,
                "package": package,
                "route": target["route"],
                "label": label,
                "page": selector == "body",
                "text": chapter["content"][:400],
                "revision": chapter["revision_id"],
                "target": target,
            }


def create_binding(service, s, actor, analysis, item, model_id, confidence, run_id):
    from .interactive import InteractiveBinding, InteractiveKnowledgeService
    from .models import Relation

    key = "successor." + sha(canonical([run_id, item]))
    form = InteractiveBinding(
        analysis_set_id=analysis.id,
        package_id=item["package"],
        target=item["target"],
        point={"title": item["label"], "summary": item["text"].strip() + " [1]"},
        section_revision_ids=[item["revision"]],
    )
    result = InteractiveKnowledgeService(service).save(
        actor,
        analysis.project_id,
        form,
        str(analysis.selection_version),
        key,
        session=s,
        generation={
            "origin": "model",
            "model_id": model_id,
            "confidence": confidence,
            "input_revision_ids": form.section_revision_ids,
            "request_key": key,
            "unknowns": [],
        },
    )
    return s.get(Relation, result["binding_id"])
