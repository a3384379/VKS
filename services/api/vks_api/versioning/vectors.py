"""Build and query shared vectors through a single immutable version scope."""

from sqlalchemy import select

from ..models import Job
from ..service import DomainError, canonical, sha
from ..vector_rag import split


class HistoricalVectors:
    def __init__(self, reader):
        self.reader = reader
        self.service = reader.service

    @property
    def rag(self):
        from ..interactive_ai import InteractiveAssistant

        assistant = getattr(self.service, "_search_assistant", None)
        if assistant is None:
            assistant = InteractiveAssistant(self.service)
        return assistant.rag

    @staticmethod
    def eligible(row, allow_source):
        return row["kind"] == "section" and not row["confidential"] and (allow_source or not row["requires_source"])

    @classmethod
    def chapters(cls, rows, allow_source):
        return [
            {
                "revision_id": rid,
                "name": row["title"],
                "content": row["content"],
                "document_revision_id": row["document_revision_id"],
                "document_name": row["document_name"],
            }
            for rid, row in sorted(rows.items())
            if cls.eligible(row, allow_source)
        ]

    def _configuration(self, actor, pid):
        rag = self.rag
        if not rag.store.settings(pid).enabled:
            return None
        try:
            return rag.config(actor, pid)
        except DomainError as exc:
            if exc.code not in {"VKS_MODEL_NOT_CONFIGURED", "VKS_NOT_FOUND"}:
                raise
            return None

    @staticmethod
    def _fingerprint(scope, chapters, configuration):
        return sha(canonical([scope["scope_fingerprint"], chapters, configuration[0].model_dump(), *configuration[1:]]))

    def _snapshot(self, rag, pid, chapters, configuration):
        settings, _, space = configuration
        chunks = {chunk["id"]: chunk for chunk in split(chapters)}
        snapshot = rag.vector_search.snapshot(
            rag.store,
            pid,
            space,
            {chapter["revision_id"] for chapter in chapters},
            settings.dimensions,
            expected={key: (chunk["revision"], chunk["start"], chunk["content"]) for key, chunk in chunks.items()},
            content_hashes={key: chunk["input_sha256"] for key, chunk in chunks.items()},
        )
        return chunks, snapshot[0]

    def status(self, actor, pid, commit, release):
        scope, rows = self.reader.search_corpus(actor, pid, commit, release)
        with self.reader.versions.reading.db() as s:
            can_build = self.service._can(s, actor, pid, "project:manage")
        configuration = self._configuration(actor, pid)
        if configuration is None:
            return {"scope": scope, "state": "disabled", "indexed_chunks": 0, "total_chunks": 0, "can_build": can_build}
        chapters = self.chapters(rows, configuration[1]["allow_source"])
        chunks, indexed = self._snapshot(self.rag, pid, chapters, configuration)
        state = "empty" if not chunks else "ready" if len(indexed) == len(chunks) else "pending"
        return {
            "scope": scope,
            "state": state,
            "indexed_chunks": len(indexed),
            "total_chunks": len(chunks),
            "can_build": can_build,
        }

    def search(self, actor, pid, commit, release, query, scope, rows, control, *, allow_model_sources):
        configuration = self._configuration(actor, pid)
        if configuration is None:
            return {}, "embedding_disabled", False
        allow_source = configuration[1]["allow_source"] and allow_model_sources is not False
        chapters = self.chapters(rows, allow_source)
        if not chapters:
            return {}, "index_empty", False
        expected = self._fingerprint(scope, chapters, configuration)

        def validate():
            control.check()
            scope_now, rows_now = self.reader.search_corpus(actor, pid, commit, release)
            configuration_now = self._configuration(actor, pid)
            if (
                configuration_now is None
                or rows_now != rows
                or self._fingerprint(scope_now, self.chapters(rows_now, allow_source), configuration_now) != expected
            ):
                raise DomainError("VKS_VERSION_CONFLICT", "检索期间版本权限或向量配置已变化", 412)

        found, reason, embedded = self.rag.search_cached(
            actor, pid, query, chapters, control, validate, shared_content=True
        )
        validate()
        return found, "index_pending" if reason in {"index_unavailable", "index_partial"} else reason, embedded

    def start(self, actor, pid, commit, release, key):
        versions = self.reader.versions
        with versions.reading.db() as s:
            versions._authorize(s, actor, pid, "project:manage")
        scope, rows = self.reader.search_corpus(actor, pid, commit, release)
        configuration = self._configuration(actor, pid)
        if configuration is None:
            raise DomainError("VKS_MODEL_NOT_CONFIGURED", "请先启用项目向量检索并配置嵌入连接", 503)
        chapters = self.chapters(rows, configuration[1]["allow_source"])
        if not chapters:
            raise DomainError("VKS_STATE_CONFLICT", "此版本没有可建立索引的文档章节", 409)
        payload = {
            "commit_id": commit,
            "release_id": release,
            "scope_fingerprint": scope["scope_fingerprint"],
            "input_fingerprint": self._fingerprint(scope, chapters, configuration),
        }
        with self.service.db() as s:
            versions._authorize(s, actor, pid, "project:manage")
            if release:
                versions._named(s, pid, release)
            else:
                versions._commit(s, pid, commit)

            def enqueue():
                active = s.scalars(
                    select(Job).where(
                        Job.project_id == pid,
                        Job.created_by == actor.id,
                        Job.kind == "historical_vector_index",
                        Job.state.in_(("queued", "running", "retry_wait")),
                        Job.cancel_requested.is_(False),
                    )
                )
                for job in active:
                    if job.input_json["input_fingerprint"] == payload["input_fingerprint"]:
                        return self.service.job_dto(job)
                return self.service.job_dto(self.service._new_job(s, actor, pid, "historical_vector_index", payload))

            return self.service.idem(
                s,
                actor,
                pid,
                "version.index",
                key,
                {"commit_id": commit, "release_id": release},
                enqueue,
            )

    def build(self, actor, pid, payload, checkpoint, report):
        rag = self.rag
        commit, release = payload["commit_id"], payload["release_id"]

        def read():
            checkpoint()
            scope, rows = self.reader.search_corpus(actor, pid, commit, release)
            configuration = self._configuration(actor, pid)
            if configuration is None:
                raise DomainError("VKS_MODEL_NOT_CONFIGURED", "版本嵌入配置已失效", 503)
            chapters = self.chapters(rows, configuration[1]["allow_source"])
            if (
                scope["scope_fingerprint"] != payload["scope_fingerprint"]
                or self._fingerprint(scope, chapters, configuration) != payload["input_fingerprint"]
            ):
                raise DomainError("VKS_VERSION_CONFLICT", "版本索引的权限或配置已变化，请重新建立索引", 412)
            return scope, chapters, configuration

        scope, chapters, configuration = read()
        settings, config, space = configuration
        with rag._index_build_lock(pid, space, read) as (held, token):
            chunks, existing = self._snapshot(rag, pid, chapters, configuration)
            known = {chunks[row[0]]["input_sha256"]: row[4] for row in existing}
            pending = {
                chunk["input_sha256"]: chunk["input"] for chunk in chunks.values() if chunk["input_sha256"] not in known
            }

            def save(values):
                read()
                held()
                with rag.store.db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    rag.store.index_owner(db, pid, space, token)
                    rag.store.save_content_vectors(db, pid, space, values)

            if known:
                save(known)
            total = len(pending)
            pending = list(pending.items())
            for start in range(0, total, 32):
                read()
                held()
                batch = pending[start : start + 32]
                embeddings = rag.embed(actor, pid, settings, config, [content for _, content in batch])
                save({row[0]: value for row, value in zip(batch, embeddings, strict=True)})
                report("INDEX_EMBEDDINGS", min(99, max(1, (start + len(batch)) * 100 // total)))
            read()
            _, indexed = self._snapshot(rag, pid, chapters, configuration)
            if len(indexed) != len(chunks):
                raise DomainError("VKS_STATE_CONFLICT", "版本向量索引仍有缺失，请重试", 409)
        return {
            "scope": scope,
            "state": "ready",
            "indexed_chunks": len(indexed),
            "total_chunks": len(chunks),
            "new_embeddings": total,
        }
