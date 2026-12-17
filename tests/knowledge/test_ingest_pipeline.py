"""在临时文件目录和 SQLite 中验证入库、任务恢复及检索边界。"""

from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import UploadFile
from sqlalchemy import Integer, MetaData, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from api.routers import knowledge
from api.services.knowledge import ingest, queue
from api.services.knowledge.asr.chunking import TimedChunk
from api.services.knowledge.video_contract import ERR_ASR_TIMEOUT
from common.config import get_settings
from common.errors import AppError
from db.models.knowledge import (
    KnowledgeBase,
    KnowledgeBaseAcl,
    KnowledgeDocument,
    KnowledgeDocumentReview,
    KnowledgeIngestTask,
)


@pytest.fixture
async def kb(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'kb.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    schema = MetaData()
    for model in (
        KnowledgeBase,
        KnowledgeBaseAcl,
        KnowledgeDocument,
        KnowledgeDocumentReview,
        KnowledgeIngestTask,
    ):
        model.__table__.to_metadata(schema).c.id.type = Integer()
    async with engine.begin() as conn:
        await conn.run_sync(schema.create_all)
    async with sessions() as db:
        db.add_all(
            [
                KnowledgeBase(id=1, public_id="a", name="甲"),
                KnowledgeBase(id=2, public_id="b", name="乙"),
            ]
        )
        await db.commit()

    settings = get_settings()
    monkeypatch.setattr(settings, "storage_root", str(tmp_path / "files"))
    monkeypatch.setattr(settings, "kb_parse_timeout_seconds", 120)
    monkeypatch.setattr(settings, "kb_video_asr_timeout_seconds", 600)
    monkeypatch.setattr(settings, "kb_neighbor_window", 1)
    store = Mock()
    store.search_text_contains.return_value = []
    store.fetch_neighbor_chunks.return_value = []
    embedder = SimpleNamespace(
        embed_documents=AsyncMock(side_effect=lambda chunks: [[1.0] for _ in chunks]),
        embed_query=AsyncMock(return_value=[1.0]),
    )
    monkeypatch.setattr(ingest, "get_embedding_client", AsyncMock(return_value=embedder))
    monkeypatch.setattr(ingest, "get_qdrant_store", lambda: store)
    monkeypatch.setattr(ingest, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(queue, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(queue, "notify_ingest_worker", Mock())
    try:
        yield SimpleNamespace(
            sessions=sessions, store=store, embedder=embedder, root=tmp_path / "files"
        )
    finally:
        await engine.dispose()


async def upload(kb, raw, filename="说明.txt"):
    async with kb.sessions() as db:
        return await ingest.ingest_upload(
            db, base_public_id="a", upload=UploadFile(BytesIO(raw), filename=filename)
        )


async def run_next(kb):
    async with kb.sessions() as db:
        task = await queue._claim_next(db)
        assert task is not None
    await queue._run_claimed(task)
    async with kb.sessions() as db:
        return await db.get(KnowledgeIngestTask, task.id), await db.get(
            KnowledgeDocument, task.document_id
        )


async def test_original_bytes_survive_parse_and_reparse(kb):
    raw = "  设备保养操作说明\r\n每月检查  ".encode("gbk")
    item = await upload(kb, raw)
    original = kb.root / item["fileKey"]
    assert original.read_bytes() == raw
    assert item["taskId"] and item["status"] == "parsing"
    first, doc = await run_next(kb)
    assert first.status == "succeeded" and doc.status == "ready" and doc.chunk_count == 1
    assert doc.page_count == 1 and original.read_bytes() == raw
    assert "每月检查" in ingest.read_extracted_text("a", item["id"])
    duplicate = await upload(kb, raw)
    assert duplicate["id"] == item["id"] and duplicate["duplicate"]
    async with kb.sessions() as db:
        retry = await ingest.reparse_document(db, base_public_id="a", doc_public_id=item["id"])
    assert original.read_bytes() == raw and retry["taskId"] != item["taskId"]
    second, doc = await run_next(kb)
    assert second.force_reextract and second.status == "succeeded" and doc.status == "ready"
    assert original.read_bytes() == raw and kb.store.upsert_chunks.call_count == 2


async def test_legacy_txt_reparse_never_removes_source(kb):
    key = "knowledge/a/old.txt"
    original = kb.root / key
    original.parent.mkdir(parents=True)
    raw = b"  Existing text input\r\n"
    original.write_bytes(raw)
    async with kb.sessions() as db:
        db.add(
            KnowledgeDocument(
                public_id="old",
                base_id=1,
                name="历史原件",
                source="file",
                file_type="txt",
                file_key=key,
                status="ready",
            )
        )
        await db.commit()
        await ingest.reparse_document(db, base_public_id="a", doc_public_id="old")
    assert original.read_bytes() == raw
    task, doc = await run_next(kb)
    assert task.status == "succeeded" and doc.status == "ready"
    assert original.read_bytes() == raw


async def test_failed_embedding_and_retry_have_consistent_states(kb):
    item = await upload(kb, b"Original content for indexing.", "manual.md")
    kb.embedder.embed_documents.side_effect = RuntimeError("模型不可用")
    task, doc = await run_next(kb)
    assert (task.status, task.progress, doc.status) == ("failed", 100, "failed")
    assert task.error_msg == doc.error_msg == "模型不可用" and task.finished_at
    assert (kb.root / item["fileKey"]).is_file()
    kb.embedder.embed_documents.side_effect = lambda chunks: [[1.0] for _ in chunks]
    retry = await upload(kb, b"Original content for indexing.", "manual.md")
    assert retry["id"] == item["id"] and retry["taskId"] != item["taskId"]
    second, doc = await run_next(kb)
    assert second.status == "succeeded" and doc.status == "ready" and doc.error_msg is None


async def test_missing_file_fails_task_and_document(kb):
    item = await upload(kb, b"Input data for testing.", "manual.md")
    (kb.root / item["fileKey"]).unlink()
    task, doc = await run_next(kb)
    assert task.status == doc.status == "failed"
    assert task.error_msg == doc.error_msg and "无原文件" in task.error_msg
    kb.store.upsert_chunks.assert_not_called()


async def test_upload_task_staging_failure_leaves_no_orphan(kb, monkeypatch):
    monkeypatch.setattr(queue, "stage_ingest_task", Mock(side_effect=RuntimeError("创建任务失败")))
    with pytest.raises(RuntimeError, match="创建任务失败"):
        await upload(kb, b"Input text for testing.")
    async with kb.sessions() as db:
        assert await db.scalar(select(KnowledgeDocument.id)) is None
    assert not [p for p in kb.root.rglob("*") if p.is_file()]
    queue.notify_ingest_worker.assert_not_called()


async def test_retry_staging_failure_preserves_cached_text_and_index(kb, monkeypatch):
    item = await upload(kb, b"complete cached content", "sample.md")
    await run_next(kb)
    kb.store.reset_mock()
    monkeypatch.setattr(queue, "stage_ingest_task", Mock(side_effect=RuntimeError("未入队")))
    async with kb.sessions() as db:
        with pytest.raises(RuntimeError, match="未入队"):
            await ingest.reparse_document(db, base_public_id="a", doc_public_id=item["id"])
    async with kb.sessions() as db:
        doc = await db.scalar(select(KnowledgeDocument))
        assert doc.status == "ready" and doc.chunk_count == 1
    assert ingest.read_extracted_text("a", item["id"]) == "complete cached content"
    kb.store.delete_by_doc_id.assert_not_called()


async def seed_running(kb):
    async with kb.sessions() as db:
        for i, (kind, age) in enumerate(
            [("doc", 200), ("video", 200), ("video", 700), ("doc", 10)], 1
        ):
            db.add(
                KnowledgeDocument(
                    id=i, public_id=f"d{i}", base_id=1, name="内容", kind=kind, status="parsing"
                )
            )
            db.add(
                KnowledgeIngestTask(
                    id=i,
                    public_id=f"t{i}",
                    base_id=1,
                    document_id=i,
                    status="running",
                    progress=20,
                    started_at=datetime.now(UTC) - timedelta(seconds=age),
                )
            )
        db.add(
            KnowledgeDocument(id=5, public_id="orphan", base_id=1, name="无任务", status="parsing")
        )
        await db.commit()


@pytest.mark.parametrize("restart", [True, False])
async def test_timeout_and_restart_share_utc_video_deadlines(kb, restart):
    await seed_running(kb)
    n = await (queue.reclaim_stale_tasks() if restart else queue.fail_timed_out_ingest_tasks())
    assert n == (3 if restart else 2)
    async with kb.sessions() as db:
        tasks = (
            await db.scalars(select(KnowledgeIngestTask).order_by(KnowledgeIngestTask.id))
        ).all()
        docs = (await db.scalars(select(KnowledgeDocument).order_by(KnowledgeDocument.id))).all()
        active = "queued" if restart else "running"
        assert [t.status for t in tasks] == ["failed", active, "failed", active]
        assert "120 秒" in tasks[0].error_msg and tasks[2].error_msg == ERR_ASR_TIMEOUT
        assert [d.status for d in docs] == [
            "failed",
            "parsing",
            "failed",
            "parsing",
            "failed" if restart else "parsing",
        ]
        if restart:
            assert tasks[1].started_at is None and tasks[1].progress == 0


async def test_terminal_task_is_not_processed_again(kb):
    await upload(kb, b"Document for retry check", "manual.md")
    task, doc = await run_next(kb)
    assert task.status == "succeeded" and doc.status == "ready"
    await queue._run_claimed(task)
    kb.store.upsert_chunks.assert_called_once()


async def test_timed_chunks_keep_aligned_metadata(kb):
    async with kb.sessions() as db:
        doc = KnowledgeDocument(
            public_id="v", base_id=1, name="操作演示", kind="video", source="file"
        )
        await ingest._vectorize_document(
            db,
            doc,
            "视频操作演示",
            timed_chunks=[
                TimedChunk(" 开始演示 ", 0, 200),
                TimedChunk("   ", 300, 400),
                TimedChunk("停止演示", 500, 800),
            ],
        )
    args = kb.store.upsert_chunks.call_args.kwargs
    assert args["chunks"] == ["开始演示", "停止演示"]
    assert args["chunk_meta"] == [{"startMs": 0, "endMs": 200}, {"startMs": 500, "endMs": 800}]
    assert doc.chunk_count == 2


async def test_scope_applies_to_primary_lexical_and_neighbor_hits(kb, monkeypatch):
    from api.services.knowledge import rerank

    monkeypatch.setattr(rerank, "extract_lookup_needles", lambda q: ["保养"])

    def hit(doc, base, idx):
        return {
            "doc_id": doc,
            "kb_id": base,
            "chunk_index": idx,
            "score": 0.99,
            "content": "设备保养操作说明",
        }

    kb.store.search.return_value = [hit("visible", "a", 0), hit("other", "b", 0)]
    kb.store.search_text_contains.return_value = [hit("other", "a", 1)]
    kb.store.fetch_neighbor_chunks.return_value = [hit("other", "b", 2), hit("visible", "a", 1)]
    async with kb.sessions() as db:
        for pid, base in [("visible", 1), ("other", 2)]:
            db.add(
                KnowledgeDocument(
                    public_id=pid,
                    base_id=base,
                    name="保养指南",
                    status="ready",
                    review_status="approved",
                    chunk_count=3,
                )
            )
        await db.commit()
        hits = await ingest.search_chunks(db, query="设备保养操作说明", kb_ids=["a"])
    assert [(h["doc_id"], h["chunk_index"]) for h in hits] == [("visible", 0), ("visible", 1)]
    assert all(h["name"] == "保养指南" for h in hits)


async def test_empty_document_ids_never_pass_review(kb):
    async with kb.sessions() as db:
        assert await ingest._filter_approved_hits(db, [{"doc_id": "", "content": "无来源"}]) == []


@pytest.mark.parametrize("mode", ["invalid", "duplicate", "replace", "url"])
async def test_force_only_replaces_old_document_after_acceptance(kb, monkeypatch, mode):
    old = await upload(kb, b"previous material", "guide.md")
    await run_next(kb)
    kb.store.reset_mock()
    original = kb.root / old["fileKey"]
    monkeypatch.setattr(knowledge.kb_access, "require_base", AsyncMock())
    user = SimpleNamespace(id=1, display_name="管理员")
    async with kb.sessions() as db:
        if mode == "url":
            client = AsyncMock()
            client.__aenter__.return_value.get.side_effect = RuntimeError("连接中断")
            monkeypatch.setattr(knowledge.httpx, "AsyncClient", Mock(return_value=client))
            body = knowledge.UrlDocumentRequest(
                baseId="a", title="guide", url="https://example.invalid/", force=True
            )
            with pytest.raises(AppError, match="连接中断"):
                await knowledge.documents_from_url(body, db, user)
        else:
            payload = {
                "duplicate": b"previous material",
                "invalid": b"",
                "replace": b"new material",
            }[mode]
            request = knowledge.documents_upload(
                db,
                user,
                UploadFile(BytesIO(payload), filename="guide.md"),
                baseId="a",
                name="guide",
                tags=None,
                parentId=None,
                asAttachment=None,
                force="true",
            )
            if mode == "invalid":
                with pytest.raises(AppError, match="为空"):
                    await request
            else:
                response = await request
                assert response["item"] == response["data"]["item"]
                assert len(response["items"]) == 1
                if mode == "replace":
                    assert [item["id"] for item in response["replaced"]] == [old["id"]]
                    assert response["item"]["taskId"] and response["item"]["id"] != old["id"]
                    assert not original.exists()
                    assert (kb.root / response["item"]["fileKey"]).read_bytes() == b"new material"
                    return
                assert response["item"]["duplicate"] and not response["replaced"]
                assert not response["items"][0]["duplicate"]
    assert original.read_bytes() == b"previous material"
    assert ingest.read_extracted_text("a", old["id"]) == "previous material"
    kb.store.delete_by_doc_id.assert_not_called()


async def test_final_commit_failure_does_not_leave_ready_document(kb, monkeypatch):
    await upload(kb, b"Input for commit failure", "guide.md")
    commit = AsyncSession.commit

    async def fail_on_success(db):
        if any(
            isinstance(row, KnowledgeIngestTask) and row.status == "succeeded" for row in db.dirty
        ):
            await db.flush()
            raise RuntimeError("完成时提交失败")
        await commit(db)

    monkeypatch.setattr(AsyncSession, "commit", fail_on_success)
    task, doc = await run_next(kb)
    assert doc.status == task.status == "failed"
    assert doc.error_msg == task.error_msg == "完成时提交失败"
    assert task.progress == 100 and task.finished_at


async def test_late_completion_cannot_overwrite_timeout(kb, monkeypatch):
    await upload(kb, b"Input processing takes too long", "guide.md")

    async def slow_process(db, doc, **kwargs):
        task_id = await db.scalar(select(KnowledgeIngestTask.id))
        await queue._record_failure(task_id, "已超时")
        doc.status = "ready"
        doc.chunk_count = 10

    monkeypatch.setattr(ingest, "process_document", slow_process)
    task, doc = await run_next(kb)
    assert task.status == doc.status == "failed"
    assert task.error_msg == doc.error_msg == "已超时"
    assert doc.chunk_count == 0


@pytest.mark.parametrize("vectors", [[], [[]], [[1.0], [2.0]]])
async def test_invalid_embedding_batch_does_not_delete_vectors(kb, vectors):
    await upload(kb, b"A single new chunk", "guide.md")
    kb.embedder.embed_documents.side_effect = None
    kb.embedder.embed_documents.return_value = vectors
    task, doc = await run_next(kb)
    assert task.status == doc.status == "failed"
    assert "向量" in task.error_msg
    kb.store.delete_by_doc_id.assert_not_called()
    kb.store.upsert_chunks.assert_not_called()


async def test_deferred_index_does_not_expose_stale_chunks(kb):
    item = await upload(kb, b"Useful document replaced", "guide.md")
    kb.store.delete_by_doc_id.side_effect = ConnectionError("向量服务断开")
    task, doc = await run_next(kb)
    assert task.status == "succeeded" and doc.status == "ready" and doc.chunk_count == 0
    assert doc.error_msg.startswith("待向量化")
    assert ingest.read_extracted_text("a", item["id"]) == "Useful document replaced"
    kb.store.search.return_value = [
        {
            "doc_id": doc.public_id,
            "kb_id": "a",
            "chunk_index": 0,
            "score": 0.99,
            "content": "旧版设备保养说明",
        }
    ]
    async with kb.sessions() as db:
        assert await ingest.search_chunks(db, query="设备保养说明", kb_id="a") == []


async def test_case_uses_saved_text_and_only_same_base_approved_drawings(kb, monkeypatch):
    async with kb.sessions() as db:
        db.add(
            KnowledgeDocument(
                public_id="manual",
                base_id=1,
                name="保养手册",
                status="ready",
                review_status="approved",
                chunk_count=2,
            )
        )
        for pid, base, review in [
            ("foreign", 2, "approved"),
            ("rejected", 1, "rejected"),
            ("front", 1, "approved"),
            ("back", 1, "approved"),
        ]:
            db.add(
                KnowledgeDocument(
                    public_id=pid,
                    base_id=base,
                    name=pid,
                    kind="drawing",
                    parent_id="manual",
                    status="ready",
                    review_status=review,
                )
            )
        await db.commit()
        ingest.write_extracted_text("a", "manual", "设备保养说明，含完整原文。")
        kb.store.search.return_value = [
            {
                "doc_id": "manual",
                "kb_id": "a",
                "chunk_index": idx,
                "score": 0.99,
                "content": "设备保养说明",
            }
            for idx in (0, 1)
        ]
        preview = Mock(return_value=b"jpeg")
        monkeypatch.setattr(ingest, "_preview_drawing_bytes", preview)
        cases = await ingest.search_knowledge_docs(
            db, query="设备保养说明", kb_id="a", max_drawings=1
        )
    assert len(cases) == 1 and cases[0]["content"] == "设备保养说明，含完整原文。"
    assert cases[0]["name"] == "保养手册" and len(cases[0]["images"]) == 1
    assert [call.args[0].public_id for call in preview.call_args_list] == ["front"]
