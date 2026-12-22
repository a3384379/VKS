"""Owner-scoped document and prototype sources. Only explicit file deltas can enter a draft."""

import re
import secrets
from contextlib import ExitStack
from pathlib import PurePosixPath
from typing import Annotated, Literal

from fastapi import Depends, Header, Request
from pydantic import Field
from sqlalchemy import JSON, String, select
from sqlalchemy.orm import Mapped, mapped_column

from packages.analyzers.vks_ingest import MAX_BUNDLE_BYTES, MAX_TRANSPORT_BYTES, BundleError, safe_path

from .graph_material import graph_package_ids
from .handbook_navigation import merge_directory, moved_members
from .material_parser import LIMIT, parse
from .material_workspace import STAGED
from .materials import ROOT, ActivateMaterials, MaterialService, MaterialSource, material_document_path, readable, roots, workspace_context
from .models import Artifact, Base, Entity, Identified, Revision, Selection, Upload, now, uid
from .prototype_contracts import PrototypeEnvelope
from .prototype_edit import Input, Ref
from .prototype_read import missing
from .service import Actor, DomainError, canonical, future, sha


class SyncSource(Identified, Base):
    __tablename__ = "material_sync_source"
    project_id: Mapped[str] = mapped_column(String(36), index=True)
    analysis_id: Mapped[str] = mapped_column(String(36))
    owner_id: Mapped[str] = mapped_column(String(36))
    package_id: Mapped[str] = mapped_column(String(36))
    settings: Mapped[dict] = mapped_column(JSON)
    state: Mapped[dict] = mapped_column(JSON, default=dict)
    baseline: Mapped[dict] = mapped_column(JSON, default=dict)
    history: Mapped[list] = mapped_column(JSON, default=list)
    pairing: Mapped[str] = mapped_column(String(64), default="")
    expires: Mapped[str] = mapped_column(String(40), default="")
    device: Mapped[str] = mapped_column(String(64), default="")


MAX_HTML_MB = LIMIT // (1024 * 1024)


class SyncSettings(Input):
    name: str = Field(min_length=1, max_length=64, pattern=r"\S")
    recursive: bool = True
    text: bool = False
    images: bool = True
    exclude: str = Field(default="归档,草稿", max_length=500)
    file_mb: int = Field(default=8, ge=1, le=32)
    batch_mb: int = Field(default=32, ge=1, le=80)
    html_mb: int = Field(default=MAX_HTML_MB, ge=1, le=MAX_HTML_MB)
    schedule: Literal["manual", "interval", "daily", "weekly", "monthly", "watch"] = "manual"
    minutes: int = Field(default=15, ge=1, le=1440)
    weekday: int = Field(default=1, ge=1, le=7)
    monthday: int = Field(default=1, ge=1, le=31)
    daily: str = Field(default="09:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    automatic: bool = False


class SyncUpdate(Input):
    analysis_set_id: Ref
    package_id: Ref
    source_id: Ref | None = None
    settings: SyncSettings


class SyncTiming(Input):
    schedule: Literal["interval", "daily", "weekly", "monthly", "watch"]
    minutes: int = Field(ge=1, le=1440)
    weekday: int = Field(default=1, ge=1, le=7)
    monthday: int = Field(default=1, ge=1, le=31)
    daily: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class SyncCommand(Input):
    analysis_set_id: Ref
    source_id: Ref
    action: Literal["pair", "connect", "heartbeat", "pause", "resume", "scan", "disconnect", "remove", "schedule", "original"]
    timing: SyncTiming | None = None
    code: str = Field(default="", max_length=64)
    device: str = Field(default="", max_length=128)
    label: str = Field(default="", max_length=64)
    source_wins: bool = False
    handbook: bool = False
    prototype: bool = False
    next_check: str = Field(default="", max_length=40)


class SyncFile(Input):
    path: str = Field(min_length=1, max_length=512)
    target: str = Field(default="", max_length=512)
    size: int = Field(gt=0, le=MAX_TRANSPORT_BYTES)
    digest: str = Field(pattern="^[a-f0-9]{64}$")


class HandbookMember(Input):
    group: int | None = Field(default=None, ge=0, le=5000)
    category: str = Field(default="", max_length=160)
    path: str = Field(min_length=1, max_length=1024)
    size: int = Field(ge=0, le=32 * 1048576)
    digest: str = Field(pattern="^[a-f0-9]{64}$")


class SyncManifest(Input):
    analysis_set_id: Ref
    source_id: Ref
    device: str = Field(default="", max_length=128)
    files: list[SyncFile] = Field(min_length=1, max_length=5000)
    members: list[HandbookMember] | None = Field(default=None, min_length=1, max_length=4999)


class SyncDelta(SyncManifest):
    version: str = Field(pattern="^[a-f0-9]{64}$")
    uploads: dict[str, Ref] = Field(max_length=5000)
    member_upload: Ref | None = None
    conflicts: list[str] = Field(default_factory=list, max_length=5000)
    automatic: bool = False
    keep: list[str] = Field(default_factory=list, max_length=5000)


def require(condition, message):
    if not condition:
        raise DomainError("VKS_STATE_CONFLICT", message, 409)


def check_device(row, device):
    require(device and secrets.compare_digest(row.device, sha(device)), "设备已断开，请重新配对。")


def permitted(path, settings):
    try:
        parts = safe_path(path).split("/")
    except BundleError:
        return False
    allowed = {".md", ".markdown"}
    if settings["images"]:
        allowed.update({".jpg", ".jpeg", ".png", ".webp", ".gif"})
    if settings["text"]:
        allowed.add(".txt")
    excluded = {p.strip().lower() for p in settings["exclude"].split(",") if p.strip()}
    excluded.update({"node_modules", "dist", "build", "__macosx", "credentials", "secrets"})
    return (
        (settings["recursive"] or len(parts) == 1)
        and PurePosixPath(path).suffix.lower() in allowed
        and not any(part.startswith((".", "~")) or part.lower() in excluded for part in parts)
    )


def syncable(meta):
    if meta.get("purpose"):
        return False
    if meta["kind"] == "prototype":
        return meta.get("format") in {"html", "charge-prototype"}
    if meta["kind"] != "documents":
        return False
    if meta.get("format") == "html-document":
        # A single file must not replace a multi-file site or discard its resources.
        return bool(meta.get("single_input_sha256") and meta.get("document_count") == 1
                    and not meta.get("attachment_artifact_ids"))
    return meta.get("format") in {"markdown", "charge-handbook", "standalone-handbook"}


def public_state(state):
    return {k: v for k, v in state.items() if k not in {"_resident", "_handoff"}}


def source_summary(row):
    settings = {"html_mb": MAX_HTML_MB, "weekday": 1, "monthday": 1, **row.settings}
    return dict(id=row.id, package_id=row.package_id, settings=settings, state=public_state(row.state),
                paired=bool(row.device), history=row.history)


def unchanged_portal_routes(before, after):
    """Compare exact embedded pages only when shell, routes and shared resources agree."""
    from packages.analyzers.offline_prototype import PROTOTYPE, _inflate, _scripts
    from packages.analyzers.vks_ingest import _json

    def exported_html(raw):
        # Export tools may append whitespace or an inert comment after the HTML.
        end = raw.rfind(b"</html>")
        if end >= 0 and re.compile(rb"\s*(?:<!--[^<>]*-->\s*)*\Z").match(raw, end + 7):
            return raw[:end + 7]
        return raw

    before, after = exported_html(before), exported_html(after)
    if before == after:
        # None covers the entire portal, including dynamic outer-frame controls.
        return {None}

    def parts(raw):
        payload = _scripts(raw, {PROTOTYPE: "application/octet-stream"}).get(PROTOTYPE)
        if not payload or raw.count(payload.encode()) != 1:
            return None
        prefix, _, suffix = raw.partition(payload.encode())
        bundle = _json(_inflate(payload))
        pages = bundle.pop("pages", None)
        if not isinstance(pages, dict):
            return None
        return (sha(prefix), sha(suffix), sha(canonical(bundle))), pages

    try:
        old, new = parts(before), parts(after)
    except (BundleError, ValueError, RecursionError):
        return set()
    if not old or not new or old[0] != new[0]:
        return set()
    return {"/" + path.lstrip("/") for path, page in old[1].items()
            if isinstance(page, dict) and isinstance(page.get("html"), str)
            and canonical(page) == canonical(new[1].get(path))}


class MaterialSync:
    def __init__(self, service, s, actor, pid, aid, *, heartbeat_source=None):
        self.service, self.s, self.actor, self.pid = service, s, actor, pid
        self.manager = MaterialService(service)
        self.heartbeat_row = None
        if heartbeat_source and s.bind.dialect.name == "sqlite":
            # BEGIN IMMEDIATE protects this short validation phase. Never
            # carry cached authorization into the subsequent state update.
            s.info["vks_checking_heartbeat"] = True
            try:
                self._heartbeat_scope(heartbeat_source, aid)
            finally:
                s.info.pop("vks_checking_heartbeat", None)
                s.info.pop("vks_auth_grants", None)
            return
        self.analysis = self.manager._draft(s, actor, pid, aid)
        service.require(s, actor, pid, "source:import")
        service.require(s, actor, pid, "source:read")
        self.manager._complete_access(s, actor, pid, self.analysis)
        self.context = workspace_context(service, s, self.analysis)
        require(self.context.is_current, "请打开本项目的当前工作草稿。")
        package_id = None
        if heartbeat_source is not None:
            package_id = s.scalar(select(SyncSource.package_id).where(
                SyncSource.id == heartbeat_source, SyncSource.project_id == pid,
                SyncSource.owner_id == actor.id, SyncSource.analysis_id == aid,
            ))
            if not package_id:
                raise missing()
        excluded = graph_package_ids(s, pid)
        self.packages = {
            r.entity_id: r for r in roots(s, pid, aid, package_id=package_id)
            if r.entity_id not in excluded and syncable(r.metadata_json[ROOT])
            and readable(service, s, actor, pid, r)
        }
        self.sources = select(SyncSource).where(
            SyncSource.owner_id == actor.id, SyncSource.project_id == pid, SyncSource.analysis_id == aid,
        )

    def _heartbeat_scope(self, sid, aid):
        from .materials import StudioWorkspace
        from .models import Analysis

        service, s, actor, pid = self.service, self.s, self.actor, self.pid
        for scope in ("knowledge:edit", "source:import", "source:read"):
            service.require(s, actor, pid, scope)
        result = s.execute(
            select(Analysis, StudioWorkspace, SyncSource)
            .outerjoin(StudioWorkspace, StudioWorkspace.project_id == Analysis.project_id)
            .outerjoin(SyncSource, (SyncSource.id == sid) & (SyncSource.project_id == pid)
                       & (SyncSource.analysis_id == Analysis.id) & (SyncSource.owner_id == actor.id))
            .where(Analysis.id == aid, Analysis.project_id == pid)
        ).first()
        if not result:
            raise missing()
        self.analysis, workspace, row = result
        if self.analysis.state == "frozen":
            raise DomainError("VKS_STATE_CONFLICT", "此版本已保存，请从版本记录恢复为可编辑工作区", 409)
        self.manager._complete_access(s, actor, pid, self.analysis)
        require(workspace and workspace.analysis_set_id == aid, "请打开本项目的当前工作草稿。")
        if not row or not row.package_id or row.package_id in graph_package_ids(s, pid):
            raise missing()
        packages = roots(s, pid, aid, package_id=row.package_id)
        if not any(syncable(r.metadata_json[ROOT]) and readable(service, s, actor, pid, r) for r in packages):
            raise missing()
        self.heartbeat_row = row

    def source(self, sid):
        if self.heartbeat_row is not None:
            if self.heartbeat_row.id != sid:
                raise missing()
            return self.heartbeat_row
        row = self.s.scalar(self.sources.where(SyncSource.id == sid).with_for_update())
        if not row or row.package_id not in self.packages:
            raise missing()
        return row

    def listing(self):
        from .resident_sync import installer_available

        return {
            "installer": installer_available(),
            "draft": self.analysis.name,
            "packages": [dict(id=k, name=r.name, revision_id=r.id, kind=r.metadata_json[ROOT]["kind"],
                              format=r.metadata_json[ROOT]["format"], count=r.metadata_json[ROOT].get("document_count", 0))
                         for k, r in self.packages.items()],
            "sources": [source_summary(row) for row in self.s.scalars(self.sources.order_by(SyncSource.created_at))
                        if row.package_id in self.packages],
        }

    def save(self, form):
        if form.package_id not in self.packages:
            raise missing()
        if form.source_id:
            row = self.source(form.source_id)
            require(row.package_id == form.package_id, "更换目标请新建来源。")
            # A size change cannot grant access to another file. Retain only the
            # existing single-handbook grant and its incremental baseline.
            old = SyncSettings.model_validate(row.settings)
            new = form.settings
            scope = {"recursive", "text", "images", "exclude", "file_mb", "batch_mb"}
            same_file = (
                row.device and row.state.get("handbook") and row.state.get("source_wins")
                and self.packages[row.package_id].metadata_json[ROOT]["format"] != "html-document"
                and old.model_dump(include=scope) == new.model_dump(include=scope)
            )
            if not same_file:
                row.device = row.pairing = ""
                row.state = {k: v for k, v in row.state.items() if k in ("applied", "applied_revision", "checked")}
            elif any(getattr(old, key) != getattr(new, key) for key in SyncTiming.model_fields):
                row.state = {**row.state, "next_check": "", "scheduled_at": now()}
        else:
            row = SyncSource(id=uid(), owner_id=self.actor.id, project_id=self.pid,
                             analysis_id=self.analysis.id, package_id=form.package_id)
            self.s.add(row)
        row.settings = form.settings.model_dump()
        self.s.flush()
        return source_summary(row)

    def command(self, form):
        row = self.source(form.source_id)
        state = dict(row.state)
        result = {}
        if form.action == "remove":
            self.s.delete(row)
            return {}
        if form.action == "schedule":
            if form.device:
                check_device(row, form.device)
            require(form.timing is not None, "请设置检查方式。")
            row.settings = {**row.settings, **form.timing.model_dump()}
            state.update(next_check="", scheduled_at=now())
        if form.action == "original":
            # The owner only queues a request. The resident device must still
            # authenticate and hold its lease to transfer the original.
            if form.device or not (self.actor.human and row.device and state.get("resident")):
                check_device(row, form.device)
            require(state.get("handbook") and state.get("source_wins") and not state.get("paused")
                    and self.packages[row.package_id].metadata_json[ROOT]["format"] == "charge-handbook",
                    "请先连接云收费手册并恢复同步。")
            state.update(request_original=True, scan=True)
        if form.action == "pair":
            code = secrets.token_hex(8)
            row.pairing, row.expires = sha(code), future(300)
            result["code"] = code
        if form.action == "connect":
            require(row.expires > now() and secrets.compare_digest(row.pairing, sha(form.code))
                    and len(form.device) >= 32 and form.label.strip(), "配对码无效或已过期，请重新生成。")
            meta = self.packages[row.package_id].metadata_json[ROOT]
            require(form.prototype == (meta["kind"] == "prototype") and not (form.prototype and form.handbook),
                    "原型和文档必须分别连接到对应的资料包。")
            require(meta["format"] != "html-document" or form.handbook, "这个文档包只支持单份 HTML。")
            require(not (form.handbook or form.prototype) or form.source_wins, "HTML 同步需要授权使用来源版本。")
            if form.timing:
                row.settings = {**row.settings, **form.timing.model_dump()}
            row.pairing, row.device = "", sha(form.device)
            # Bind overwrite authority to this directory grant, never a previous pairing.
            state.update(label=form.label, paused=False, seen=now(), confirmed=False, scan=False,
                         source_wins=form.source_wins, handbook=form.handbook, prototype=form.prototype,
                         next_check="", pending=0, conflicts=0, paths=[], request_original=False, original_pending=False)
        if form.action == "heartbeat":
            check_device(row, form.device)
            state.update(seen=now(), next_check=form.next_check)
            result["html_mb"] = row.settings.get("html_mb", MAX_HTML_MB)
            result["timing"] = {key: row.settings.get(key, field.default) for key, field in SyncTiming.model_fields.items()}
        if form.action == "disconnect":
            if form.device:
                check_device(row, form.device)
            row.device = row.pairing = ""
            state.update(seen="", scan=False, paused=False, next_check="", confirmed=False, source_wins=False, handbook=False, prototype=False, request_original=False)
        if form.action in ("pause", "resume"):
            state.update(paused=form.action == "pause", scan=form.action == "resume")
        if form.action == "scan":
            require(row.device and not state.get("paused"), "请先连接并恢复设备。")
            state.update(scan=True)
        if form.action in ("pair", "connect", "disconnect", "pause"):
            state.pop("_handoff", None)
        if form.action in ("connect", "disconnect"):
            state.pop("_resident", None)
            state.pop("resident", None)
        if form.action == "pause" and "_resident" in state:
            state["_resident"] = {"expires": state["_resident"]["expires"]}
        row.state = state
        return {**result, "state": public_state(state)}

    def snapshot(self, package, source_hashes=None):
        s = self.s
        meta = package.metadata_json[ROOT]
        from .reading import chunks

        document_ids = [
            rid for batch in chunks(meta["members"])
            for rid in s.scalars(select(Revision.id).join(Entity, Entity.id == Revision.entity_id).where(
                Revision.id.in_(batch), Entity.type == "document",
            ))
        ]
        require(document_ids, "文档包为空，请在资料管理核对。")
        documents = self.service_rows(document_ids)
        current = dict(s.execute(select(Selection.entity_id, Selection.entity_revision_id)
                                 .where(Selection.analysis_set_id == self.analysis.id)).all())
        files, edited = {}, set()
        revisions = {r.id: r for r in self.service_rows([current.get(d.entity_id) for d in documents])}
        for base in documents:
            doc = revisions.get(current.get(base.entity_id))
            path = material_document_path(s, self.pid, base)
            require(doc and path and path not in files, "资料包路径或文档身份不完整，请到资料管理核对。")
            files[path] = doc.content.encode()
            if source_hashes is not None:
                source_hashes[path] = base.metadata_json.get("source_body_sha256") or sha(base.content)
            if base.id != doc.id or doc.metadata_json.get("source_body_sha256") != sha(files[path]):
                edited.add(path)
        attachments = {}
        for aid in meta.get("attachment_artifact_ids", []):
            art = s.get(Artifact, aid)
            require(art and art.project_id == self.pid and art.relative_path.startswith("documents/"),
                    "无法核对附件来源。")
            path = art.relative_path.removeprefix("documents/")
            require(path not in files and path not in attachments, "附件路径重复。")
            attachments[path] = art
        return files, attachments, edited

    def service_rows(self, ids):
        from .reading import ReadingService

        rows = ReadingService(self.service).revision_rows(self.s, ids)
        require(len(rows) == len(ids) and all(r.project_id == self.pid for r in rows), "无法核对资料包成员。")
        return rows

    def plan(self, row, form):
        if form.device:
            check_device(row, form.device)
            require(not row.state.get("paused"), "采集已暂停。")
        package = self.packages[row.package_id]
        meta = package.metadata_json[ROOT]
        if form.members is not None:
            require(form.device and row.state.get("handbook") and row.state.get("source_wins")
                    and meta["format"] == "charge-handbook" and not row.state.get("request_original"),
                    "只有已配对的云收费手册可以按文档更新。")
            return self.member_plan(row, form, package)
        if meta["kind"] == "prototype":
            require(form.device and row.state.get("prototype"), "请先配对 HTML 原型文件。")
        if form.device and (row.state.get("handbook") or row.state.get("prototype")):
            # The digest and selected revision suffice. Do not read every chapter on each timer tick.
            return self.html_plan(row, form, package)
        require(meta["format"] != "html-document", "此来源只支持单份 HTML。")
        files, attachments, edited = self.snapshot(package)
        hashes = {path: sha(raw) for path, raw in files.items()}
        hashes.update({path: art.sha256 for path, art in attachments.items()})
        settings = row.settings
        require(sum(f.size for f in form.files) <= settings["batch_mb"] * 1048576, "超出单批大小上限。")
        paths = set()
        targets = set()
        existing = {p.casefold(): p for p in hashes}
        known_digests = set(hashes.values())
        require(len(existing) == len(hashes), "目标路径存在大小写冲突，请先核对文档包。")
        changes, matches = [], {}
        for item in form.files:
            path = item.path
            require(permitted(path, settings) and item.size <= settings["file_mb"] * 1048576, "文件超出来源范围。")
            previous = row.baseline.get(path, {})
            default = "handbook/" + path if package.metadata_json[ROOT]["format"] == "charge-handbook" and not path.startswith("handbook/") else path
            target = item.target or previous.get("target", default)
            require(not item.target or (target in hashes and PurePosixPath(path).suffix.lower() == PurePosixPath(target).suffix.lower()),
                    "请选择已有的同格式目标文件。")
            require(path.casefold() not in paths and target.casefold() not in targets
                    and existing.get(target.casefold(), target) == target, "存在重复路径或多个文件指向同一目标。")
            paths.add(path.casefold())
            targets.add(target.casefold())
            before = hashes.get(target)
            matches[path] = {"target": target, "digest": item.digest}
            if item.digest == before:
                continue
            # A draft-only edit must survive future scans. Keep the source digest
            # so a subsequent edit on the source is still detected.
            if (form.device and row.state.get("source_wins") and previous.get("target") == target
                    and previous.get("kept", previous.get("digest")) == item.digest):
                matches[path] = previous
                continue
            if previous.get("kept") == item.digest and previous.get("target") == target and before == previous["digest"]:
                matches[path] = previous
                continue
            conflict = (previous and (before != previous["digest"] or target != previous["target"])) or (
                not previous and target in edited)
            action = "conflict" if conflict else "update" if before else "add"
            changes.append(dict(path=path, target=target, action=action,
                                ambiguous=not before and item.digest in known_digests,
                                excerpt=files.get(target, b"").decode()[:1500] if conflict and not form.device else ""))
        # Changing when to check does not change the file set or its write policy.
        scope = {k: v for k, v in settings.items() if k not in SyncTiming.model_fields}
        version = sha(canonical([package.id, self.analysis.selection_version, self.context.generation,
                                 scope, row.baseline, matches, hashes]))
        missing_paths = [p for p in hashes if p.casefold() not in targets]
        plan = dict(version=version, changes=changes, retained=missing_paths, paths=list(hashes))
        return plan, matches, files, attachments

    def html_limit(self, row, package):
        limit = row.settings.get("html_mb", MAX_HTML_MB)
        # Older paired browsers persist 80 as the default, including across upgrades.
        if (limit == MAX_HTML_MB and row.state.get("handbook")
                and package.metadata_json[ROOT]["format"] != "html-document"):
            limit = MAX_TRANSPORT_BYTES // 1048576
        return limit

    def html_plan(self, row, form, package):
        require(len(form.files) == 1 and row.state.get("source_wins"), "请选择单份 HTML 文件。")
        item = form.files[0]
        limit = self.html_limit(row, package)
        if item.size > limit * 1048576:
            raise DomainError("VKS_ARTIFACT_TOO_LARGE", f"HTML 文件超过此来源的 {limit} MiB 上限。", 413)
        try:
            path = safe_path(item.path)
        except BundleError:
            raise DomainError("VKS_INVALID_INPUT", "HTML 文件名无效。") from None
        require(not item.target and "/" not in path and path == item.path and not path.startswith((".", "~"))
                and PurePosixPath(path).suffix.lower() in {".htm", ".html"}
                and path[:64] == row.state["label"], "请重新选择已授权的 HTML 文件。")
        previous = row.baseline.get(path, {})
        matches = {path: {"target": path, "digest": item.digest}}
        changes = []
        current = package.metadata_json[ROOT].get("single_input_sha256")
        if not current and package.artifact_id:
            current = self.s.get(Artifact, package.artifact_id).sha256
        # A delta retains the previous offline reader, so reverting the file to
        # that reader must still compare its members against the last sync.
        delta = previous.get("delta", False)
        if (row.state.get("request_original") and item.digest != self.s.get(Artifact, package.artifact_id).sha256
                or item.digest != previous.get("digest") and (delta or item.digest != current)):
            changes.append(dict(path=path, target=path, action="update", ambiguous=False, excerpt=""))
        version = sha(canonical(["html", package.id, self.analysis.selection_version, self.context.generation,
                                 row.baseline, matches]))
        mode = package.metadata_json[ROOT]["format"]
        # Existing clients keep using the original HTML upload contract. A new
        # binding establishes one verified original before switching to deltas.
        incremental = bool(mode == "charge-handbook" and row.state.get("handbook")
                           and (row.state.get("confirmed") or previous)
                           and not row.state.get("request_original"))
        return dict(version=version, changes=changes, paths=[], retained=[], format=mode,
                    compare_members=incremental), matches, {}, {}

    def member_plan(self, row, form, package):
        outer, matches, _, _ = self.html_plan(row, form, package)
        require(outer["compare_members"] and outer["changes"], "手册状态已变化，请重新比对。")
        source_hashes = {}
        files, attachments, edited = self.snapshot(package, source_hashes)
        previous = row.baseline.get(form.files[0].path, {}).get("members", source_hashes)
        existing = {path.casefold(): path for path in files}
        submitted, changes = {}, []
        if sum(member.size for member in form.members) > MAX_BUNDLE_BYTES:
            raise DomainError("VKS_LIMIT_EXCEEDED", "手册正文超过 100 MiB", 413)
        groups = {}
        for member in form.members:
            require(bool(member.group) == bool(member.category)
                    and member.category == " ".join(member.category.split())
                    and "\0" not in member.category
                    and groups.setdefault(member.group, member.category) == member.category,
                    "手册目录名称或分组不一致。")
            try:
                path = safe_path(member.path)
            except BundleError:
                raise DomainError("VKS_INVALID_INPUT", "手册文档路径无效。") from None
            key = path.casefold()
            require(path == member.path and path.startswith("handbook/") and key.endswith((".md", ".markdown"))
                    and key not in submitted and existing.get(key, path) == path, "手册文档路径重复或不合法。")
            submitted[key] = member
            if path in files and (previous.get(path) == member.digest or sha(files[path]) == member.digest):
                continue
            changes.append(dict(path=path, action="conflict" if path in edited else "update" if path in files else "add"))
        item = form.files[0]
        matches[item.path].update(members={m.path: m.digest for m in form.members}, delta=True)
        version = sha(canonical(["handbook-members", outer["version"], [m.model_dump() for m in form.members]]))
        moves = moved_members(previous, files, matches[item.path]["members"])
        return dict(version=version, changes=changes, moves=moves), matches, files, attachments

    def reusable_uploads(self, form, changes):
        # Only reuse completed, unexpired uploads by this actor in the same project.
        from .reading import chunks

        changed = {item["path"] for item in changes}
        files = {f.path: f for f in form.files if f.path in changed}
        found = {}
        for batch in chunks({f.digest for f in files.values()}):
            rows = self.s.execute(select(Upload.sha256, Upload.size_bytes, Upload.filename, Upload.artifact_id)
                                  .where(Upload.project_id == self.pid, Upload.created_by == self.actor.id,
                                         Upload.complete.is_(True), Upload.expires_at > now(),
                                         Upload.sha256.in_(batch)).order_by(Upload.created_at))
            for digest, size, name, artifact_id in rows:
                found[digest, size, name] = artifact_id
        return {path: found[key] for path, f in files.items()
                if (key := (f.digest, f.size, PurePosixPath(path).name)) in found}

    def preview(self, row, form):
        plan, *_ = self.plan(row, form)
        plan.pop("moves", None)
        row.state = {**row.state, "checked": now(), "pending": len(plan["changes"]),
                     "conflicts": sum(c["action"] == "conflict" for c in plan["changes"]),
                     "scan": False, "paths": [c["path"] for c in plan["changes"][:50]]}
        if form.device and plan["changes"] and form.members is None:
            plan["uploads"] = self.reusable_uploads(form, plan["changes"])
        return plan

    def apply(self, row, form):
        from .versioning.storage import write_fence

        plan, matches, files, attachments = self.plan(row, form)
        if form.version != plan["version"]:
            code = "VKS_SYNC_REPLAN" if form.device and row.state.get("resident") else "VKS_STATE_CONFLICT"
            raise DomainError(code, "工作草稿或来源已变化，请重新比对。", 409)
        changes = {c["path"]: c for c in plan["changes"]}
        incremental = form.members is not None
        require(incremental or form.member_upload is None, "只有增量更新可提交正文包。")
        if incremental:
            require(form.automatic and not form.uploads and bool(form.member_upload) == bool(changes),
                    "请提交全部有变化的手册文档。")
        chosen = changes if incremental else form.uploads
        require(chosen.keys() <= changes.keys(), "只能上传本批次有变化的文件。")
        require(all(p not in chosen and p in changes and changes[p]["action"] == "conflict" for p in form.keep),
                "请只对未上传的冲突选择保留草稿。")
        source_wins = form.automatic and form.device and row.state.get("source_wins")
        if form.automatic:
            require(form.device and not form.keep and not form.conflicts and not any(item.target for item in form.files),
                    "自动同步仅按已配对目录的路径写入。")
            if source_wins:
                require(chosen.keys() == changes.keys(), "目录内容已变化，请重新检查。")
            else:
                require(row.state.get("confirmed") and row.settings["automatic"]
                        and all(not changes[p]["ambiguous"] for p in chosen), "请手动确认本次变更。")
        html = form.device and (row.state.get("handbook") or row.state.get("prototype"))
        require(not html or source_wins, "单份 HTML 只能按已授权的方式同步。")
        changed = set()
        migration = None
        counts = {"added": 0, "updated": 0}
        navigation, moves = None, {}
        package = self.packages[row.package_id]
        if incremental:
            moves = plan["moves"]
            for old_path in moves.values():
                del files[old_path]
            previous = package.metadata_json[ROOT].get("document_navigation", {})
            paths = list(dict.fromkeys([m.path for m in form.members] + list(files)))
            merged = merge_directory(previous, paths, form.members, moves)
            if merged != previous:
                navigation = merged
        if chosen or navigation is not None:
            write_fence(self.s)
        if incremental and chosen:
            # One ordered batch avoids session creation and PUT per Markdown file.
            # Only server-computed changed paths consume bytes from this batch.
            raw, _ = self.service._upload_data(self.s, self.actor, self.pid, form.member_upload)
            require(raw.startswith(b"VKS1"), "手册正文包格式无效。")
            offset = 4
            for member in form.members:
                if member.path not in chosen:
                    continue
                value = raw[offset:offset + member.size]
                require(len(value) == member.size and sha(value) == member.digest, "文档摘要不符，请重新比对。")
                files[member.path] = value
                changed.add(member.path)
                offset += member.size
            require(offset == len(raw), "手册正文包长度不符。")
        elif chosen:
            sizes = {item.path: item.size for item in form.files}
            for path, upload_id in chosen.items():
                require(source_wins or changes[path]["action"] != "conflict" or path in form.conflicts, "请先确认正文冲突。")
                raw, _ = self.service._upload_data(self.s, self.actor, self.pid, upload_id)
                require(len(raw) == sizes[path] and sha(raw) == matches[path]["digest"], "文件内容已变化，请重新比对。")
                target = matches[path]["target"]
                if html:
                    migration, counts = self.sync_html(self.packages[row.package_id], path, raw, matches[path],
                                               row.baseline.get(path, {}))
                else:
                    files[target] = raw
                    changed.add(target)
        if changed:
            for path, art in attachments.items():
                if path not in changed:
                    files[path] = self.service.read_artifact(art, session=self.s, limit=LIMIT)
            _, counts = self.merge(package, files, changed, navigation=navigation, moves=moves)
        elif navigation is not None:
            self.update_directory(package, navigation)
        accepted = {p: m for p, m in matches.items() if p not in changes or p in chosen}
        if html and not incremental and not chosen:
            for path in accepted:
                if row.baseline.get(path, {}).get("digest") == accepted[path]["digest"]:
                    accepted[path] = row.baseline[path]
        for path in form.keep:
            target = matches[path]["target"]
            before = sha(files[target]) if target in files else attachments[target].sha256 if target in attachments else None
            accepted[path] = dict(target=target, digest=before, kept=matches[path]["digest"])
        row.baseline = {**row.baseline, **accepted}
        receipt = dict(time=now(), count=len(chosen), kept=len(form.keep), paths=list(chosen)[:100],
                       resolved=sum(changes[p]["action"] == "conflict" for p in chosen),
                       bytes=sum(f.size for f in form.files if f.path in chosen), version=self.analysis.selection_version)
        # Report the same active revision that /materials/current returns, including
        # for a first pairing whose contents already match the active package.
        revision_id = self.s.get(Selection, (self.analysis.id, row.package_id)).entity_revision_id
        receipt.update(package_id=row.package_id, revision_id=revision_id)
        if html and row.state.get("handbook"):
            if incremental:
                receipt.update(mode="documents", navigation_updated=navigation is not None,
                               bytes=sum(m.size for m in form.members if m.path in chosen))
            elif chosen:
                receipt["mode"] = "original"
            if incremental or chosen or row.state.get("request_original"):
                active = self.s.get(Revision, revision_id)
                original = self.s.get(Artifact, active.artifact_id)
                row.state = {**row.state, "request_original": False,
                             "original_pending": form.files[0].digest != original.sha256}
        if self.packages[row.package_id].metadata_json[ROOT]["kind"] == "documents":
            receipt.update(added=counts["added"], modified=counts["updated"])
        else:
            receipt.update(added=0, modified=len(chosen))
        if migration and row.state.get("prototype"):
            receipt["migration"] = migration
        row.history = [receipt, *row.history[:19]]
        pending = [c for p, c in changes.items() if p not in chosen and p not in form.keep]
        row.state = {**row.state, "pending": len(pending), "paths": [c["path"] for c in pending[:50]],
                     "conflicts": sum(c["action"] == "conflict" for c in pending),
                     **({"confirmed": True} if form.device else {}),
                     **({"applied": receipt["time"], "applied_revision": revision_id} if chosen or navigation is not None else {})}
        return receipt

    def sync_html(self, package, name, raw, match, previous):
        from packages.analyzers.offline_prototype import HANDBOOK, PROTOTYPE, _scripts

        from .template_ingest import NODE

        meta = package.metadata_json[ROOT]
        prototype = meta["kind"] == "prototype"
        markers = ({HANDBOOK: "application/octet-stream", NODE: "application/json", "fh-pack-meta": "application/json"}
                   if prototype else {PROTOTYPE: "application/octet-stream"})
        try:
            if any(key.encode() in raw for key in markers) and _scripts(raw, markers):
                raise DomainError("VKS_INVALID_ARCHIVE", "文件类型与目标不符，请分别选择原型和文档。", 422)
        except BundleError:
            raise DomainError("VKS_INVALID_ARCHIVE", "HTML 数据格式无效，请重新选择文件。", 422) from None

        if prototype or meta["format"] == "html-document":
            # Use the same versioned input inventory and activation as a normal package update.
            # Keep the native document path stable even if the local file was renamed.
            form = MaterialSource(analysis_set_id=self.analysis.id, kind=meta["kind"], name=package.name,
                                  package_id=package.entity_id)
            self.manager._prepare_access(self.s, self.actor, self.pid, self.analysis, form)
            base = self.manager._inventory_base(self.s, self.pid, self.analysis, form)
            inputs = [(name if prototype else meta["entry"], raw)]
            with ExitStack() as staging:
                parsed, staged = self.manager._stage_inputs(staging, form, inputs, *base)
                if parsed["format"] != meta["format"]:
                    raise DomainError("VKS_INVALID_ARCHIVE", "HTML 格式与目标资料包不一致，请核对所选文件。", 422)
                unchanged = set()
                if meta["format"] == "charge-prototype":
                    previous = self.s.get(Artifact, package.artifact_id)
                    before = self.service.read_artifact(previous, session=self.s, limit=LIMIT)
                    unchanged = unchanged_portal_routes(before, raw)
                return self.activate(package, parsed, inputs, None, unchanged=unchanged, **staged)
            return

        source_hashes = {}
        files, attachments, _ = self.snapshot(package, source_hashes)
        inputs = [(name, raw)]
        parsed = parse("documents", inputs)
        if parsed["format"] not in {"charge-handbook", "standalone-handbook"}:
            raise DomainError("VKS_INVALID_ARCHIVE", "请选择含内嵌文档的云收费手册或 VKS 独立 HTML 手册。")
        included_paths = {path for path, _ in parsed["documents"]}
        changed = included_paths
        if parsed["format"] == "charge-handbook":
            members = {p: sha(body) for p, body in parsed["documents"]}
            match["members"] = members
            moves = moved_members(previous.get("members", source_hashes), files, members)
            parsed["sync_moves"] = moves
            for old_path in moves.values():
                del files[old_path]
            if previous.get("delta"):
                changed = {p for p in changed if p not in files or previous["members"].get(p) != members[p]}
        # Preserve the original reader, and retain draft-only documents and attachments.
        missing = [path for path in files if path not in included_paths]
        parsed["documents"].extend((path, files[path].decode("utf-8")) for path in missing)
        parsed["navigation"]["order"].extend(missing)
        included = {path for path, _ in parsed["files"]}
        retained = [(path, self.service.read_artifact(art, session=self.s, limit=LIMIT))
                    for path, art in attachments.items() if path not in included]
        parsed["files"].extend(retained)
        inputs.extend((path, files[path]) for path in missing)
        inputs.extend(retained)
        require(sum(len(b) for _, b in inputs) <= MAX_TRANSPORT_BYTES, "合并手册和保留资料后超过上传容量限制。")
        return self.activate(package, parsed, inputs, changed)

    def update_directory(self, package, navigation):
        """Activate a new package revision without rewriting any documents or sources."""
        from .versioning.storage import write_fence

        require(self.packages.get(package.entity_id) == package and
                package.metadata_json[ROOT]["format"] == "charge-handbook", "请重新核对手册版本。")
        write_fence(self.s)
        s, manager = self.s, self.manager
        form = MaterialSource(analysis_set_id=self.analysis.id, kind="documents", name=package.name,
                              package_id=package.entity_id)
        manager._prepare_access(s, self.actor, self.pid, self.analysis, form)
        selected = {r.entity_id: r for r in self.service._revisions(s, self.analysis.id)}
        members = manager._members(s, package, selected)
        require(all(selected.get(key) == rev for key, rev in members.items()), "手册成员已变化，请重新核对。")
        meta = {**package.metadata_json[ROOT], "document_navigation": navigation,
                "members": [r.id for r in members.values()], "prepared_for": self.analysis.id,
                "base_revision_id": package.id,
                "changes": dict(added=0, updated=0, removed=0, reused=len(navigation["order"]))}
        meta.pop(STAGED, None)
        rev = manager.docs._revision(s, s.get(Entity, package.entity_id), s.get(Artifact, package.artifact_id),
                                     package.name, "", package.locator, {ROOT: meta})
        self.service.audit(s, self.actor, self.pid, "material.prepare", rev.id)
        manager._activate(s, self.actor, self.pid, self.analysis, ActivateMaterials(
            analysis_set_id=self.analysis.id, revision_ids=[rev.id], prepared=True, auto_migrate=False,
        ), self.analysis.selection_version, None)

    def merge(self, package, files, changed, *, navigation=None, moves=None):
        meta = package.metadata_json[ROOT]
        inputs = sorted(files.items())
        handbook = meta["format"] in {"charge-handbook", "standalone-handbook"}
        parsed = parse("documents", inputs, handbook_merge=handbook)
        if handbook:
            # Preserve the original reader while the new package owns the merged directory.
            original = self.s.get(Artifact, package.artifact_id)
            require(original and original.project_id == self.pid, "无法核对手册原件。")
            parsed.update(format=meta["format"], original=self.service.read_artifact(original, session=self.s, limit=MAX_TRANSPORT_BYTES))
            if meta.get("document_template"):
                parsed["template"] = meta["document_template"]
        if navigation is not None:
            parsed["navigation"] = navigation
        elif meta["format"] == "charge-handbook":
            parsed["navigation"] = merge_directory(meta.get("document_navigation", {}),
                                                   [p for p, _ in parsed["documents"]])
        elif previous := meta.get("document_navigation"):
            order = previous.get("order", [])
            parsed["navigation"] = {**previous, "order": order + [p for p, _ in parsed["documents"] if p not in order]}
        parsed["sync_moves"] = moves or {}
        return self.activate(package, parsed, inputs, changed)

    def activate(self, package, parsed, inputs, changed, *, unchanged=(), **staged):
        form = MaterialSource(analysis_set_id=self.analysis.id, kind=package.metadata_json[ROOT]["kind"], name=package.name,
                              package_id=package.entity_id)
        self.manager._prepare_access(self.s, self.actor, self.pid, self.analysis, form)
        result = self.manager._prepare(self.s, self.actor, self.pid, self.analysis, form, parsed, inputs,
                                       sync_paths=changed, **staged)
        require(not result.get("unchanged") and not result["changes"]["removed"], "无法安全保留原资料，请重新比对。")
        activation = self.manager._activate(self.s, self.actor, self.pid, self.analysis, ActivateMaterials(
            analysis_set_id=self.analysis.id, revision_ids=[result["revision_id"]], prepared=True, auto_migrate=False,
        ), self.analysis.selection_version, None,
            unchanged_pages={(package.entity_id, route) for route in unchanged})
        return activation["migration"], result["changes"]


def install_material_sync(app, service, actor, envelope):
    prefix = "/api/v3/projects/{pid}/materials/sync"
    ActorDep = Annotated[Actor, Depends(actor)]

    @app.get(prefix, response_model=PrototypeEnvelope[dict])
    def list_sync_sources(pid: str, analysis_set_id: str, a: ActorDep, request: Request):
        with service.db() as s:
            return envelope(request, MaterialSync(service, s, a, pid, analysis_set_id).listing())

    @app.post(prefix + "/settings", response_model=PrototypeEnvelope[dict])
    def save_sync_source(pid: str, form: SyncUpdate, a: ActorDep, request: Request):
        with service.db() as s:
            return envelope(request, MaterialSync(service, s, a, pid, form.analysis_set_id).save(form))

    @app.post(prefix + "/command", response_model=PrototypeEnvelope[dict])
    def sync_source_command(pid: str, form: SyncCommand, a: ActorDep, request: Request):
        with service.db() as s:
            source = form.source_id if form.action == "heartbeat" else None
            sync = MaterialSync(service, s, a, pid, form.analysis_set_id, heartbeat_source=source)
            return envelope(request, sync.command(form))

    @app.post(prefix + "/preview", response_model=PrototypeEnvelope[dict])
    def preview_file_sync(pid: str, form: SyncManifest, a: ActorDep, request: Request):
        with service.db() as s:
            sync = MaterialSync(service, s, a, pid, form.analysis_set_id)
            return envelope(request, sync.preview(sync.source(form.source_id), form))

    @app.post(prefix + "/apply", response_model=PrototypeEnvelope[dict])
    def apply_file_sync(pid: str, form: SyncDelta, a: ActorDep, request: Request, idempotency_key: str = Header()):
        with service.db() as s:
            sync = MaterialSync(service, s, a, pid, form.analysis_set_id)
            row = sync.source(form.source_id)
            if form.device:
                check_device(row, form.device)
            return envelope(request, service.idem(s, a, pid, "material.sync." + row.id, idempotency_key,
                                                form.model_dump(exclude_none=True), lambda: sync.apply(row, form)))
