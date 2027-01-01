"""Refresh model-owned stale bindings and missing bound explanations."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime

from . import knowledge_enrichment
from .association_limits import active_request_slots, host_request_ceiling
from .explanation_batches import assess_explanations, binding_reference, readable_capabilities, saved_explanations
from .interactive_ai import ExplanationInput, InteractiveAssistant, ReassociationInput
from .materials import MaterialService, SaveMaterialVersion
from .models import Analysis, Artifact, KnowledgeOriginEvent, Relation, Revision
from .preview_coordination import draft_stamp, independent_change, prioritized
from .prototype_evidence import available, eligible, investigate, marker, refresh_citations
from .reassociation_batches import pending_migration
from .service import DomainError, canonical, sha


def business_proofs(s, aid, ref):
    """Other inspection notes on a point cannot substitute for independent sources."""
    from sqlalchemy import select

    return frozenset(
        rid for rid, meta, name in s.execute(
            select(Relation.to_revision_id, Relation.metadata_json, Revision.name)
            .join(Revision, Revision.id == Relation.to_revision_id)
            .where(
                Relation.analysis_set_id == aid, Relation.from_revision_id == ref["point_revision_id"],
                Relation.relation_type == "supported_by_section", ~Relation.excluded, Relation.validity_status == "valid",
                Relation.to_revision_id.in_(ref["section_ids"]),
            )
        )
        if meta.get("origin") != "prototype_inspection" and "· 原型核对 " not in name
    )


def _prototype_input(item, extra):
    return sha(canonical([binding_reference(item), item["validity_status"], extra]))


def deferred_explanations(valid, saved, tried):
    """One final pass for unresolved lectures after all independent work has run."""
    return [item for item in valid if item["id"] not in saved and tried.count(item["id"]) == 1]


def retry_with_proof(item, reasons):
    # Reprobe only content failures. A new source/policy version starts a new
    # sweep. Never use the evidence pass to repeat an ambiguous transport call.
    reason = reasons.get(item["id"])
    if item.get("validity_status") == "stale":
        return reason in ("LOW_CONFIDENCE", "NO_DIRECT_ANSWER", "MISSING_EVIDENCE")
    return reason in (None, "LOW_CONFIDENCE", "NO_DIRECT_ANSWER", "VKS_INVALID_EVIDENCE",
                      "BINDING_NOT_CONFIRMED", "EXPLANATION_NOT_SAVED")


def verification_instruction(deferred):
    # Do not reveal the size or shape of a baseline withheld by source policy.
    structure = (
        "长篇说明用 Markdown 二级标题（行首 ## 和空格），"
        "逐节核对功能定位、入口与前提、可见信息、操作条件、异常提示、结果核验和依据限制。"
        "保留有依据的小节、示例和计算表。每节分别给出对应原文引用和可执行的核对方法。"
        "若原稿有跨页面示例，区分参考示例与当前页面实际能力，不把示例当成当前业务结论。"
        "禁止为补全结构虚构行为或重复填充。"
    )
    focus = (
        "重新核对页面本身。若承载的是动态内容，区分容器、可选组件与加载失败的提示。"
        "可以确认容器的界面职责时，明确区分能验证的显示内容与无法判断的业务结果。"
        if deferred else ""
    )
    return (
        "核对原型路径、模板文字和现有章节是否属于同一页面或组件。引用直接支持它的章节，"
        "保留原有且可核实的业务细节。区分上层页面与当前组件。原关联的独立业务参考应逐章保留，不能混为当前页面的规则。"
        "静态文案不能证明实际运行状态。没有直接证据时不要确认。" + structure + focus
    )


def save_prototypes(service, s, actor, run, checkpoint, expected, step):
    """Commit the accumulated prototype edits at the end of the pass."""
    release = MaterialService(service).save_workspace_version(
        actor, run.project_id,
        SaveMaterialVersion.model_construct(
            analysis_set_id=run.analysis_set_id, name="自动维护 · 原型关联与讲解",
            expected_selection_version=expected,
        ), "maintenance." + run.id, session=s,
    )
    checkpoint["release_id"] = release["id"]
    checkpoint["pending_snapshot"] = False
    checkpoint["steps"] = [*checkpoint.get("steps", []), step("save_snapshot")]


def verify_prototypes(service, s, actor, run):
    """Re-read visible active bindings once after the final batch, including previous failures."""
    from sqlalchemy import select

    from .reading import chunks

    pid, aid = run.project_id, run.analysis_set_id
    rows = [b for b in InteractiveAssistant(service).links.bindings(
        actor, pid, aid, session=s, metadata_only=True,
    ) if not b["excluded"]]
    event = s.get(KnowledgeOriginEvent, run.event_id)
    if event and (filters := event.inputs_json.get("enrichment")):
        rows = knowledge_enrichment.select_bindings(rows, filters)
    valid = [b for b in rows if b["validity_status"] == "valid" and b["sections"]]
    lectures = assess_explanations(service, s, pid, [binding_reference(b) for b in valid],
                                   readable_capabilities(service, s, actor, pid))
    failures = {**(event.inputs_json.get("prototype_failures", {}) if event else {}),
                **run.checkpoint_json.get("prototype_failures", {})}
    pending = {k for k, value in lectures.items() if value.status != "reusable"}
    gaps = sum(lectures[k].status == "gap" or failures.get(k) == "VKS_LECTURE_EVIDENCE_GAP" for k in pending)
    missing = len(valid) - len(lectures)
    visible = {(b["point_revision_id"], r["revision_id"]) for b in rows for r in b["sections"]}
    stale = sum(
        (edge.from_revision_id, edge.to_revision_id) in visible and service._visible_relation(s, actor, pid, edge)
        for ids in chunks({point for point, _ in visible})
        for edge in s.scalars(select(Relation).where(
            Relation.project_id == pid, Relation.analysis_set_id == aid, ~Relation.excluded,
            Relation.relation_type == "supported_by_section", Relation.validity_status != "valid",
            Relation.from_revision_id.in_(ids),
        ))
    )
    return {
        "checked_bindings": len(rows), "remaining_bindings": len(rows) - len(valid),
        "remaining_citations": stale, "remaining_lectures": missing + len(pending),
        "missing_lectures": missing, "pending_lectures": len(pending) - gaps, "evidence_gap_lectures": gaps,
    }


def related_sources(service, s, actor, pid, aid, groups, valid, tried):
    """Only extend unlocked model bindings whose original proof is still selected."""
    if not groups:
        return {}
    from sqlalchemy import select

    from .business_graph_supplements import GraphSupplements
    from .models import Selection
    from .reading import revision_policy

    result = {}
    ids = {rid for group in groups for rid in group}
    selected = set(s.scalars(select(Selection.entity_revision_id).where(
        Selection.analysis_set_id == aid, Selection.entity_revision_id.in_(ids)
    )))
    allowed = {
        rid for rid in selected if (row := s.get(Revision, rid)) and row.project_id == pid
        and service._visible_revision(s, actor, pid, row) and not any(revision_policy(s, row).values())
        and GraphSupplements._may_send(s, pid, row, False)
    }
    for binding in valid:
        if binding["origin"] != "model" or binding["id"] in tried:
            continue
        bound = set(binding_reference(binding)["section_ids"])
        extra = {rid for group in groups if bound.intersection(group) and allowed.issuperset(group)
                 for rid in group if rid not in bound}
        if extra and len(extra) <= 12 and len(bound | extra) <= 12:
            edge = s.get(Relation, binding["id"])
            if edge and not edge.manual_lock:
                result[binding["id"]] = sorted(extra)
    return result


def renew_preview(engine, actor, pid, form, validate, executor, key, deferred):
    """One separately budgeted correction for a known omission, never replay a transport failure."""
    def claim_correction(numbers):
        fingerprint = sha(canonical([key, numbers, "supplement"]))
        return not deferred and executor._claim_model("prototype.citations." + key, fingerprint) is True

    form._claim_correction = claim_correction
    # The validator owns the only local correction. A later sweep can
    # expand insufficient evidence but may never replay the same plan.
    return engine.reassociate(actor, pid, form, validate_scope=validate, preview=True)


def wave(items, renewing, width):
    """Admit both ready lectures and renewals, keeping each queue stable."""
    if width == 1:
        return items[:1]
    groups = [[item for item in items if renewing(item) == kind] for kind in (True, False)]
    result = []
    for i in range(width):
        for group in groups:
            if i < len(group):
                result.append(group[i])
                if len(result) == width:
                    return result
    return result


def maintain_prototype(executor, actor, pid, aid, version, step):
    service = executor.service
    engine = InteractiveAssistant(service)

    baseline = None

    def validate(s):
        _, current_run, _, _ = executor._fence(s)
        analysis = s.get(Analysis, aid)
        if analysis.selection_version != version and not independent_change(s, aid, baseline):
            service._version(analysis.selection_version, version)
        if pending_migration(s, pid, aid):
            raise DomainError("VKS_VERSION_CONFLICT", "资料正在迁移", 412)
        return current_run

    with executor.reader.db() as s:
        _, run, _, config = executor._fence(s)
        event = s.get(KnowledgeOriginEvent, run.event_id)
        inputs = event.inputs_json
        scoped = inputs.get("enrichment")
        model_budget = run.checkpoint_json.get("model_calls", 0) < config.limits.max_model_calls
        if pending_migration(s, pid, aid):
            return False
        validate(s)
        # Capture the source fence in the same snapshot as the work list,
        # before a concurrent foreground save can advance the draft.
        baseline = draft_stamp(s, aid)
        rows = [b for b in engine.links.bindings(
            actor, pid, aid, session=s, metadata_only=True,
        ) if not b["excluded"]]
    if scoped:
        rows = knowledge_enrichment.select_bindings(rows, scoped)
    if not scoped and refresh_citations(executor, pid, aid, version, rows, step):
        return True
    valid = [b for b in rows if b["validity_status"] == "valid" and b["sections"]]
    with executor.reader.db() as s:
        validate(s)
        caps = readable_capabilities(service, s, actor, pid)
        reserved = set()
        lectures = assess_explanations(service, s, pid, [binding_reference(b) for b in valid], caps, reserved=reserved)
        # Do not generate, supplement or retry for a hidden or damaged existing lecture.
        valid = [b for b in valid if b["id"] not in reserved or b["id"] in lectures]
    local = [b for b in valid if b["id"] in lectures and lectures[b["id"]].status == "local"]
    if local and not scoped:
        from .explanation_repairs import organize_local

        if organize_local(executor, engine, pid, aid, version, local[:16], lectures, step):
            return True
    if not model_budget:
        return False
    with executor.reader.db() as s:
        validate(s)
        stale = [
            b
            for b in rows
            if b["origin"] == "model"
            and b["validity_status"] == "stale"
            and (edge := s.get(Relation, b["id"]))
            and not edge.manual_lock
        ]
        tried = inputs.get("prototype_tried", inputs.get("prototype_history", []))
        reasons = inputs.get("prototype_failures", {})
        attempts = inputs.get("renewal_attempts", {})
        signatures = inputs.get("prototype_inputs", {})
        additions = related_sources(service, s, actor, pid, aid, run.checkpoint_json.get("related_sections"), valid, ())
        # A changed document can invalidate one target without authorising a
        # second attempt on all the other rejected or uncertain requests.
        if signatures:
            changed = {
                b["id"] for b in [*valid, *stale] if b["id"] in signatures
                and signatures[b["id"]] != _prototype_input(b, additions.get(b["id"], []))
            }
            tried = [key for key in tried if key not in changed]
            attempts = {k: v for k, v in attempts.items() if k not in changed}
            reasons = {k: v for k, v in reasons.items() if k not in changed}
        open_bindings = len(stale)
        blocked = [b for b in stale if tried.count(b["id"]) == 1]
        stale = [b for b in stale if b["id"] not in tried]
        saved = {k for k, value in lectures.items() if value.status == "reusable"}
        held = {k for k, value in lectures.items() if value.status in {"local", "gap"}}
        additions = {key: ids for key, ids in additions.items() if key not in tried}
        resolved_or_blocked = saved | held
        missing = [b for b in valid if b["id"] not in resolved_or_blocked and b["id"] not in tried and b["id"] not in additions]
        missing.sort(key=lambda b: b["id"] in lectures)
        # A restricted reassociation must not starve accessible explanations.
        missing_count = sum(b["id"] not in saved for b in valid)
        candidates = (missing + stale) if len(tried) % 2 else (stale + missing)
        candidates = [b for b in valid if b["id"] in additions] + candidates
        deferred = bool(not candidates and inputs.get("prototype_first") and tried and len(tried) < 512)
        if deferred and not scoped:
            unresolved = [b for b in deferred_explanations(valid, lectures, tried) if eligible(s, b)]
            unresolved.extend(b for b in blocked if eligible(s, b))
            unresolved = [item for item in unresolved if retry_with_proof(item, reasons)
                          and not attempts.get(item["id"], {}).get("corrected")]
            verified = available(service, s, actor, pid, aid, unresolved)
            candidates = [
                b for b in unresolved if marker(b) in verified
                and (b["validity_status"] == "stale" or verified[marker(b)].id in binding_reference(b)["section_ids"])
            ]
        # Existing evidence repair, missing lectures and the finite retry pass
        # retain priority. The targeted command shares this exact final pass.
        checks = {}
        if scoped or not candidates:
            checks = knowledge_enrichment.pending(engine, s, actor, pid, aid, valid, run.parent_run_id or run.id)
            if not checks:
                return False
            candidates = [b for b in valid if b["id"] in checks]
            additions = {}
            deferred = False
        from .bulk_association import target_id

        busy = prioritized(service, pid, aid)
        available_items = [b for b in candidates if target_id(b["package_id"], b["target"]) not in busy]
        pressure = max(len(busy), active_request_slots(s))
        remaining = config.limits.max_model_calls - run.checkpoint_json.get("model_calls", 0)
        # A renewal or a grounded control explanation may require one correction.
        # Don't fan out a transport retry or a recovered reservation.
        capacity = remaining if checks else min(remaining, max(1, 512 - len(tried)))
        width = min(event.inputs_json.get("lanes", 3), host_request_ceiling(), capacity)
        if not deferred and not checks:
            width = min(width, max(1, remaining // 2))
        if pressure:
            width = min(width, max(1, 3 - pressure))
        if event.inputs_json.get("retry_attempt") or run.checkpoint_json.get("evaluation_calls"):
            width = 1
        if available_items:
            def renewing(row):
                return bool(checks or additions.get(row["id"])) or row["validity_status"] == "stale"

            # Keep the first sample small. On an uncontended continuation,
            # replenish freed slots without reloading the whole workspace.
            refill = width > 1 and not pressure and (deferred or "lanes" in event.inputs_json)
            group = wave(available_items, renewing, capacity if refill else width)
            proofs = {} if checks else verified if deferred else available(
                service, s, actor, pid, aid, [b for b in group if eligible(s, b)]
            )
            work = []
            for item in group:
                ref = binding_reference(item)
                direct = proofs.get(marker(item)) if eligible(s, item) else None
                if direct and not renewing(item) and direct.id not in ref["section_ids"]:
                    direct = None
                evidence_id = direct.id if direct else None
                caption = direct.name.split(" · 原型核对")[0] if direct else ""
                independent = business_proofs(s, aid, ref) if direct and not renewing(item) else frozenset()
                work.append((item, ref, additions.get(item["id"], []), evidence_id, caption, independent))
            group = [plan[0] for plan in work]
            width = min(width, len(work))

    def defer():
        # Release the worker rather than waiting inside a DB transaction or
        # consuming a model slot. The next sweep reads the actual binding again.
        executor._change(lambda s, j, r, a, c, state: state.update(
            preview_busy=True, retry_delay=max(10, state.get("retry_delay", 0)),
            prototype_tried=state.get("prototype_tried", list(tried)),
        ))
        return True

    if not available_items:
        return defer()

    def progress(s, job, run, principal, config, state):
        totals = dict(state.get("totals", {}))
        totals["lectures"] = max(totals.get("lectures", 0), totals.get("save_explanation", 0) + missing_count)
        totals.setdefault("sample_from", int(datetime.fromisoformat(run.created_at).timestamp()))
        totals.setdefault("sample_before", totals.get("refresh_binding", 0) + totals.get("save_explanation", 0))
        totals.update(open_bindings=open_bindings, open_lectures=missing_count, lanes=width)
        if pressure:
            state["foreground"] = True
        state["totals"] = totals

    executor._change(progress)
    from .knowledge_autopilot import background_ready

    with executor.reader.db() as s:
        validate(s)
        ready = background_ready(service, s, actor, pid)
    if not ready:
        # Citation repair above is local. Leave the model slot and target unclaimed
        # so a restored project connection can resume this binding.
        if not any(item.get("code") == "VKS_MODEL_NOT_CONFIGURED" for item in run.checkpoint_json.get("steps", [])):
            executor._record_step(step("prototype", "waiting_input", code="VKS_MODEL_NOT_CONFIGURED"))
        return False
    # Inspect every selected target that still needs evidence, even when the
    # first lane already has a verified proof. Keep the normal bulk inspection.
    inspect = [item for item, _, extra, evidence, *_ in work
               if not extra and not evidence and item["id"] not in lectures]
    if not checks and inspect and investigate(executor, actor, pid, aid, version,
                               inspect + [b for b in available_items if b not in group and b["id"] not in lectures], step):
        return True

    def generate(item, ref, extra, evidence_id, caption, independent):
        reassociating = renewing(item)
        key = checks.get(item["id"]) or sha(canonical([ref, extra] if extra else ref))

        def reserve(s, principal):
            return knowledge_enrichment.reserve(service, s, principal, pid, key)

        def validate_binding(s):
            current_run = validate(s)
            if checks:
                knowledge_enrichment.guard(engine, s, actor, pid, aid, item, key)
            return current_run

        if executor._claim_model("prototype." + key, key, reserve=reserve if checks else None) is not True:
            return False

        form = None
        usage = []

        def account(state, *, accepted=False, retry=False):
            if checks and not retry:
                totals = dict(state["totals"])
                totals["enrichment_checked"] = totals.get("enrichment_checked", 0) + 1
                state["totals"] = totals
            if reassociating and form and form._receipts:
                # Store alongside the existing transaction, never expose
                # individual usage IDs through event inputs or projections.
                state["renewal_calls"] = {**state.get("renewal_calls", {}), key: form._receipts}
            # Only provider-reported tokens, including rejected replies. Local
            # checks, cached results and uncertain reservations are not usage.
            if usage:
                totals = dict(state["totals"])
                bucket = "binding_tokens" if reassociating else "lecture_tokens"
                tokens = sum(i + o for i, o in usage)
                totals[bucket] = totals.get(bucket, 0) + tokens
                if not accepted:
                    totals["unsaved_tokens"] = totals.get("unsaved_tokens", 0) + tokens
                state["totals"] = totals

        def mark(s, j, r, a, c, state):
            previous = state.get("prototype_tried", tried)
            if len(previous) < 512:
                state["prototype_tried"] = [*previous, item["id"]]

        if not checks:
            executor._change(mark)

        def unmark(state):
            if checks:
                return
            pending = list(state.get("prototype_tried", tried))
            if pending.count(item["id"]) > tried.count(item["id"]):
                pending.remove(item["id"])
            state["prototype_tried"] = pending

        def reject(code, *, local=False):
            def remember(s, job, run, principal, policy, state):
                account(state)
                unsent = reassociating and local and not (form and form._receipts)
                if not usage and reassociating and form and len(form._receipts) == 1:
                    # Reservation precedes the final target fence. Keep the
                    # receipt, but return the slot only on definitive non-send.
                    unsent = knowledge_enrichment.verified_unsent(s, principal, pid, form)
                if not usage and (unsent or (not reassociating and code == "VKS_LECTURE_EVIDENCE_GAP")):
                    state["model_calls"] -= 1
                    state["evaluation_calls"] = {**state["evaluation_calls"], "prototype." + key: "not_sent"}
                if checks:
                    if unsent and not usage:
                        knowledge_enrichment.release_unsent(s, principal, pid, key, hold_for=run.parent_run_id or run.id)
                    totals = state["totals"]
                    totals["enrichment_rejected"] = totals.get("enrichment_rejected", 0) + 1
                    return
                if reassociating and form and form._evidence:
                    state["renewal_attempts"] = {
                        **state.get("renewal_attempts", attempts),
                        item["id"]: {"binding": key, "sources": list(form._evidence), "corrected": form._corrected},
                    }
                state["prototype_inputs"] = {
                    **state.get("prototype_inputs", signatures), item["id"]: _prototype_input(item, extra),
                }
                state["prototype_failures"] = {
                    **state.get("prototype_failures", reasons), item["id"]: code,
                }

            executor._change(remember)
            executor._record_step(step("prototype", "waiting_input", code=code))
            return bool(checks)

        target = item["target"]
        options = {
            "analysis_set_id": aid,
            "package_id": item["package_id"],
            "target": target,
            "context": {"scope": "module" if target["selector"] == "body" else "control", "page_title": target["label"][:200],
                        "section_title": caption, "nearby_labels": caption.split("、")[:8] if caption else []},
        }
        try:
            if reassociating:
                form = ReassociationInput(
                    **options,
                    mode="documents",
                    additional_section_revision_ids=extra or ([evidence_id] if evidence_id else []),
                    instruction=("逐项保留原关联已核实的业务条件，并引用新增互补依据。范围不明或有冲突时不要更新。"
                                 if extra else verification_instruction(deferred) if evidence_id else ""),
                    binding_id=item["id"],
                    binding_version=item["binding_version"],
                    point_revision_id=item["point_revision_id"],
                )
                form._maintenance = True
                form._enrich = bool(checks)
                prior = attempts.get(item["id"], {})
                if deferred:
                    if prior.get("binding") != key or not prior.get("sources"):
                        return reject("VKS_EVIDENCE_STALE", local=True)
                    form._previous_evidence = tuple(prior["sources"])
                form._verified_entry = evidence_id if not extra else None
                form._maintenance_usage = usage
                # A stale source can only be rebuilt from current, authorized evidence.
                # Use the same revision fences as interactive confirmation, including
                # when there is no separate prototype supplement.
                result = renew_preview(engine, actor, pid, form, validate_binding, executor, key, deferred)
                if checks and result.get("enrichment") == "unchanged":
                    def keep(s, j, r, a, c, state):
                        account(state)
                        if not usage and result.get("cached") and not form._receipts:
                            state["model_calls"] -= 1
                        state["evaluation_calls"] = {**state["evaluation_calls"], "prototype." + key: "completed"}
                        state["steps"] = [*state.get("steps", []), step("enrichment_unchanged")]

                    executor._change(keep)
                    return True
                if checks and result.get("enrichment") != "added":
                    return reject("BINDING_NOT_CONFIRMED", local=bool(result.get("cached")))
                required = set(ref["section_ids"] + extra) if extra else ({evidence_id} if evidence_id else set())
                verified = {section["revision_id"] for section in result["sections"]}
                verified.update(result.get("_verified_supplements", ()))
                done = result["can_confirm"] and required.issubset(verified)
                if checks:
                    done = done and set(ref["section_ids"]).issubset(verified)
                if done:
                    confirmed = engine.confirm_reassociations(
                        actor, pid, [result["preview_id"]], validate_scope=validate_binding,
                    )
                    expected = confirmed["selection_version"]
                    binding_id = confirmed["binding_ids"][0]
            else:
                if evidence_id:
                    options["context"]["section_title"] = "仅讲解当前页面或控件的核对与操作边界。优先引用原型核对章节，区分演示与真实处理。"
                if deferred:
                    options["context"] = {
                        **options["context"], "page_title": caption,
                        "section_title": "当前原型的可见内容核对指南。只说明静态资料可证明的内容与限制，不推断操作结果。",
                    }
                for attempt in range(1 if deferred or item["id"] in lectures else 2):
                    if attempt:
                        retry_key = "prototype.focus." + key
                        if not evidence_id or executor._claim_model(retry_key, key) is not True:
                            break
                        # Narrow the context to the directly observed controls. Never send old model prose.
                        options["context"] = {
                            **options["context"], "page_title": caption,
                            "section_title": "按当前组件可见的界面内容说明核对步骤，区分上层操作和未证实的结果",
                        }
                    if target["selector"] != "body":
                        # A control caption cannot establish a page title, even on retry.
                        options["context"]["page_title"] = ""
                        if evidence_id and independent:
                            options["context"]["section_title"] = (
                                "首段只写控件位置、标识与可见操作 [1]。空一行后根据独立业务章节说明适用条件和核对步骤 [2]。链接声明不证明跳转成功。"
                                if not (attempt or deferred)
                                else "核对引用顺序。首段只引原型记录 [1]，另起一段引用独立业务原文 [2]，说明条件、范围或操作步骤。静态文案不能证明执行结果。"
                            )
                    lecture = ExplanationInput(**options)
                    lecture._maintenance_usage = usage
                    if evidence_id and target["selector"] != "body":
                        lecture._control_proof = evidence_id
                        lecture._business_proofs = independent - {evidence_id}
                    result = engine.run(actor, pid, lecture, validate_scope=validate, persist_bound=True)
                    with executor.reader.db() as s:
                        validate(s)
                        done = bool(saved_explanations(service, s, pid, [ref], readable_capabilities(service, s, actor, pid)))
                    if done:
                        break
                expected = version
        except DomainError as error:
            if error.code == "VKS_VERSION_CONFLICT" and error.details.get("reason_code") == "target_changed":
                # Reject the superseded target only. Never absorb a changed source,
                # cancelled run, policy change or migration.
                with executor.reader.db() as s:
                    validate(s)
                return reject(error.code, local=bool(checks))
            if error.code in {"VKS_CANCELLED", "VKS_VERSION_CONFLICT", "VKS_UNAUTHENTICATED"}:
                raise
            if error.code == "VKS_FORBIDDEN":
                with executor.reader.db() as s:
                    validate(s)
            from .ai_gateway import ModelNotSent

            retry = event.inputs_json.get("retry_attempt", 0)
            safe = isinstance(error, ModelNotSent) and error.retryable
            transient = not checks and error.details.get("upstream_status") in (429, 500, 502, 503, 504)
            if checks and safe:
                with executor.reader.db() as s:
                    safe = not usage and knowledge_enrichment.verified_unsent(s, actor, pid, form)
            if (safe or transient) and retry < (3 if safe else 2):
                delay = max(error.details.get("retry_after", 0), (30, 120, 600)[retry] if safe else 15 * (retry + 1))
                def backoff(s, j, r, a, c, state):
                    if checks:
                        knowledge_enrichment.release_unsent(s, a, pid, key)
                        state["model_calls"] -= 1
                        state["evaluation_calls"] = {**state["evaluation_calls"], "prototype." + key: "not_sent"}
                    account(state, retry=True)
                    unmark(state)
                    state.update(retry_attempt=retry + 1, retry_delay=max(delay, state.get("retry_delay", 0)))

                executor._change(backoff)
                executor._record_step(step("prototype", "skipped", code="MODEL_BACKOFF"))
                return bool(checks)
            reason = error.details.get("reason_code")
            if reassociating and error.code == "VKS_EVIDENCE_STALE":
                from .reassociation_batches import BLOCKED

                if form._refusal or reason in BLOCKED:
                    return reject(form._refusal or reason.upper(), local=True)
            if reason in {"source_conflict", "source_order", "missing_citations"}:
                return reject({"source_conflict": "SOURCE_CONFLICT", "source_order": "SOURCE_ORDER",
                               "missing_citations": "MISSING_CITATIONS"}[reason], local=not usage)
            local = error.details.get("reason") in {"unresolved_baseline", "unchanged_evidence"}
            if checks and error.code in {
                "VKS_FORBIDDEN", "VKS_LIMIT_EXCEEDED", "VKS_MODEL_NOT_CONFIGURED", "VKS_EVIDENCE_STALE",
            }:
                local = True
            return reject(error.code, local=local or bool(checks and safe))
        if not done:
            if reassociating and form._refusal:
                return reject(form._refusal, local=bool(result.get('cached')))
            reason = "NO_DIRECT_ANSWER"
            if result.get("sections"):
                if result["confidence"] < 0.7:
                    reason = "LOW_CONFIDENCE"
                else:
                    reason = "BINDING_NOT_CONFIRMED" if reassociating else "EXPLANATION_NOT_SAVED"
            return reject(reason)

        def save(s, job, run, principal, policy, checkpoint):
            checkpoint["evaluation_calls"] = {**checkpoint["evaluation_calls"], "prototype." + key: "completed"}
            checkpoint.update(pending_snapshot=True, snapshot_version=max(expected, checkpoint.get("snapshot_version", 0)))
            # Successful items leave the missing set naturally. Only blocked items
            # consume the finite skip list. A refreshed link still needs a lecture.
            if not usage and result.get("cached") and (not reassociating or not form._receipts):
                checkpoint["model_calls"] -= 1
            account(checkpoint, accepted=True)
            unmark(checkpoint)
            totals = dict(checkpoint["totals"])
            if reassociating:
                if item["validity_status"] == "stale":
                    totals["open_bindings"] = max(0, totals["open_bindings"] - 1)
                if item["validity_status"] == "stale" or (not checks and item["id"] in saved):
                    totals["open_lectures"] += 1
            else:
                totals["open_lectures"] = max(0, totals["open_lectures"] - 1)
            checkpoint["totals"] = totals
            checkpoint["prototype_point"] = (
                s.get(Relation, binding_id).to_revision_id if reassociating else item["point_revision_id"]
            )
            if extra:
                # An authorized complementary statement has already been
                # compared and written. Do not pay for a second pass on it.
                edge = s.get(Relation, binding_id)
                current = s.get(Revision, edge.to_revision_id)
                artifact = s.get(Artifact, current.artifact_id)
                if artifact.metadata_json.get("interactive_generation", {}).get("preview_id") == result["preview_id"]:
                    knowledge_enrichment.mark_saved(engine, s, principal, pid, aid, binding_id)
            checkpoint["steps"] = [
                *checkpoint.get("steps", []),
                step("refresh_binding" if reassociating else "save_explanation"),
                *([step("enrich_binding")] if checks else []),
            ]
            if len(candidates) == 1 and not tried:
                save_prototypes(service, s, principal, run, checkpoint, expected, step)

        executor._change(save)
        return True

    from .association_decisions import participating
    from .maintenance_targets import control_lock

    def process(plan):
        item, ref, extra, *_ = plan
        lock = control_lock(service, pid, aid, item["package_id"], item["target"])
        # Register before the outer wait. InteractiveAssistant takes this
        # reentrant lock again after revalidating the maintenance target.
        with participating(lock), lock:
            if target_id(item["package_id"], item["target"]) in prioritized(service, pid, aid):
                return defer()
            with executor.reader.db() as s:
                validate(s)
                reused = not checks and not extra and item["validity_status"] == "valid" and saved_explanations(
                    service, s, pid, [ref], readable_capabilities(service, s, actor, pid)
                )
            if reused:
                executor._record_step(step("prototype", "skipped", code="EXPLANATION_REUSED"))
                if len(candidates) > 1:
                    executor._change(lambda s, j, r, a, c, state: state.setdefault("prototype_tried", list(tried)))
                return False
            return generate(*plan)

    def admit(pending, waiting):
        # The persisted claims include calls already started by other lanes.
        # Reserve only their unsent calls; a finished lane needs no correction.
        with executor.reader.db() as s:
            state = validate(s).checkpoint_json
        claimed = state.get("evaluation_calls", {})

        def cost(plan):
            item, ref, extra, direct, *_ = plan
            key = checks.get(item["id"]) or sha(canonical([ref, extra] if extra else ref))
            needed = int("prototype." + key not in claimed)
            if not checks and not deferred and (renewing(item) or direct):
                prefix = "prototype.citations." if renewing(item) else "prototype.focus."
                needed += int(prefix + key not in claimed)
            return needed

        free = config.limits.max_model_calls - state.get("model_calls", 0) - sum(map(cost, pending))
        for index, plan in enumerate(waiting):
            free -= cost(plan)
            if free < 0:
                return index
        return len(waiting)

    def can_refill():
        with executor.reader.db() as s:
            live = validate(s)
            if live.checkpoint_json.get("retry_delay") or active_request_slots(s) >= host_request_ceiling():
                return False
        return not prioritized(service, pid, aid)

    return run_wave(work, width, process, can_refill, admit=admit)


def run_wave(work, width, process, can_refill, *, admit=None):
    """A slow lane must not block the next independent, budgeted target."""
    if len(work) == 1:
        return process(work[0])
    with ThreadPoolExecutor(max_workers=width, thread_name_prefix="vks-maintain") as pool:
        pending = {pool.submit(process, plan): plan for plan in work[:width]}
        offset = width
        results = []
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                del pending[future]
            results.extend(future.result() for future in done)
            if offset < len(work) and can_refill():
                end = min(len(work), offset + width - len(pending))
                if admit:
                    end = offset + admit(pending.values(), work[offset:end])
                pending.update({pool.submit(process, plan): plan for plan in work[offset:end]})
                offset = end
    return any(results)


def carry_explanations(service, s, actor, pid, aid, pairs):
    """Rebind immutable explanations only across identical, visible section revisions."""
    from .document_embeds import may_have_embeds
    from .explanation_batches import store_bound_explanation
    from .interactive import InteractiveKnowledgeService
    from .reading import ReadingService, review_policy_scope, revision_policy

    reader = ReadingService(service)
    previous = {}
    versions = {}
    for before, after in pairs:
        # Change-set projections can outlive the read session used for preparation.
        if before.external_content_hash:
            before = s.get(Revision, before.id)
        if before.entity_id != after.entity_id or may_have_embeds(before) or may_have_embeds(after):
            continue
        old = {r.entity_id: r for r in reader.revision_rows(s, before.metadata_json.get("section_revision_ids", []))}
        for section in reader.revision_rows(s, after.metadata_json.get("section_revision_ids", [])):
            source = old.get(section.entity_id)
            if (
                source and source.id != section.id and source.project_id == section.project_id == pid
                and source.semantic_content_sha256 == section.semantic_content_sha256
                and source.content == section.content
            ):
                previous[section.id] = source.id
                versions[section.id] = source, section
    if not previous:
        return 0
    links = InteractiveKnowledgeService(service)
    # Select points by the moved chapters, then project *all* citations of each
    # point. Missing siblings, exclusions and permissions still decide validity.
    with review_policy_scope(s):
        candidates = links.bindings(actor, pid, aid, session=s, section_ids=previous.keys(), metadata_only=True)
        current = {
            b["id"]: binding_reference(b) for b in candidates
            if not b["excluded"] and b["validity_status"] == "valid"
            and any(section["revision_id"] in previous for section in b["sections"])
        }
    if not current:
        return 0
    caps = readable_capabilities(service, s, actor, pid)
    existing = saved_explanations(service, s, pid, list(current.values()), caps)
    prior = [
        {**ref, "section_ids": [previous.get(key, key) for key in ref["section_ids"]]}
        for key, ref in current.items() if key not in existing
    ]
    remap = {old: new for new, old in previous.items()}
    # Only traverse provenance for sources actually used by reusable explanations.
    # Sections of one revision share a document artifact. No policy result is
    # retained beyond this transaction or shared with another actor.
    policies = {}
    allowed = {}

    def policy(row):
        if row.artifact_id not in policies:
            policies[row.artifact_id] = revision_policy(s, row)
        return policies[row.artifact_id]

    def compatible(rid):
        if rid not in versions:
            return True
        if rid not in allowed:
            source, section = versions[rid]
            allowed[rid] = (
                service._visible_revision(s, actor, pid, source)
                and service._visible_revision(s, actor, pid, section)
                and policy(source) == policy(section)
            )
        return allowed[rid]

    count = 0
    for key, (original_id, data) in saved_explanations(service, s, pid, prior, caps, unordered=True).items():
        if not all(compatible(rid) for rid in current[key]["section_ids"]):
            continue
        updated = {**data, "section_ids": [remap.get(rid, rid) for rid in data["section_ids"]]}
        if set(updated["section_ids"]) <= set(current[key]["section_ids"]):
            checked = {rid: policy(versions[rid][1]) for rid in current[key]["section_ids"] if rid in versions}
            count += store_bound_explanation(service, s, actor, pid, current[key], updated, checked_sections=checked,
                                             original_artifact_id=original_id)
    return count
