"""知识库入库与检索：切块 → Embedding → Qdrant；检索带关键词重排。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from pathlib import Path
from typing import Any

from fastapi import UploadFile
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.services.knowledge import queue, retrieval
from api.services.knowledge.asr.chunking import TimedChunk
from api.services.knowledge.asr.factory import get_asr_provider
from api.services.knowledge.asr.pipeline import (
    build_timed_chunks,
    transcribe_video_file,
    unlink_asr_cues,
    write_asr_cues,
)
from api.services.knowledge.bases import get_base_by_public_id
from api.services.knowledge.chunking import is_layout_case_card, split_text
from api.services.knowledge.classify import (
    TAG_BID_FOREIGN,
    apply_skip_rag_tag,
    classify_kb_document,
    has_skip_rag_tag,
)
from api.services.knowledge.drawings import is_drawing_ext, preview_jpeg_from_file
from api.services.knowledge.embeddings import get_embedding_client
from api.services.knowledge.expiry import apply_expiry, expiry_fields
from api.services.knowledge.parsers import (
    ExtractResult,
    _read_text_file,
    assert_supported,
    extract_text_from_file,
    sniff_extension,
)
from api.services.knowledge.qdrant_store import get_qdrant_store
from api.services.knowledge.video_contract import (
    ERR_ASR_EMPTY,
    ERR_ASR_FAILED,
    ERR_EMBED_FAILED,
    ERR_NO_FILE,
    KIND_VIDEO,
    SUMMARY_ASR,
    SUMMARY_EMBED,
    is_video_ext,
)
from common.config import get_settings
from common.errors import AppError, ErrorCode
from common.times import to_epoch_ms
from db.models.knowledge import KnowledgeBase, KnowledgeDocument
from db.session import AsyncSessionLocal

logger = logging.getLogger("api.kb.ingest")
# 保留既有审核过滤入口，检索实现集中在 retrieval。
_filter_approved_hits = retrieval.filter_approved_hits


def short_id(n: int = 10) -> str:
    return secrets.token_hex(n)[:n]


def _storage_root() -> Path:
    return Path(get_settings().storage_root).expanduser().resolve()


def resolve_storage_path(key: str) -> Path:
    rel = (key or "").replace("\\", "/").lstrip("/")
    if not rel or ".." in Path(rel).parts:
        raise AppError(ErrorCode.BAD_REQUEST, "invalid storage key", status_code=400)
    root = _storage_root()
    path = (root / rel).resolve()
    if not path.is_relative_to(root):
        raise AppError(ErrorCode.BAD_REQUEST, "invalid storage key", status_code=400)
    return path


def unlink_stored_file(key: str | None) -> None:
    if not key:
        return
    try:
        path = resolve_storage_path(key)
    except AppError:
        return
    if path.is_file():
        path.unlink(missing_ok=True)


def unlink_base_storage(base_public_id: str, docs: list[KnowledgeDocument] | None = None) -> None:
    import shutil

    for doc in docs or []:
        unlink_stored_file(doc.file_key or doc.storage_path)
        unlink_stored_file(_extracted_text_key(base_public_id, doc.public_id))
        unlink_asr_cues(base_public_id, doc.public_id)
    try:
        folder = resolve_storage_path(f"knowledge/{base_public_id}")
    except AppError:
        return
    if folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)


def _extracted_text_key(base_public_id: str, doc_public_id: str) -> str:
    return f"knowledge/{base_public_id}/{doc_public_id}.txt"


def write_extracted_text(base_public_id: str, doc_public_id: str, text: str) -> None:
    """解析正文旁路落盘，预览/重解析不依赖 Qdrant。"""
    path = resolve_storage_path(_extracted_text_key(base_public_id, doc_public_id))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{short_id(12)}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        # 同目录原子替换，写入中断时保留上一份完整正文。
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _keep_summary(summary: str | None) -> bool:
    # 身份证、业绩、字段摘要给标书用，不能被 OCR 正文盖掉
    return (summary or "").startswith(("PERFJSON:", "idcard:", "FACTS:"))


def read_extracted_text(base_public_id: str, doc_public_id: str) -> str | None:
    try:
        path = resolve_storage_path(_extracted_text_key(base_public_id, doc_public_id))
    except AppError:
        return None
    if not path.is_file():
        return None
    # 旧版 TXT 原件与缓存曾共用路径，可能带 BOM 或使用 GBK 编码。
    raw = _read_text_file(path).strip()
    return raw or None


def _safe_upload_name(raw: str | None) -> str:
    name = Path(raw or "upload").name.strip().replace("\x00", "")
    return name or "upload"


async def _write_upload(upload: UploadFile, dest: Path, *, max_bytes: int) -> tuple[int, str]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    digest = hashlib.sha256()
    try:
        with dest.open("xb") as fh:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise AppError(
                        ErrorCode.VALIDATION,
                        f"文件超过大小上限（{max_bytes} 字节）",
                        status_code=422,
                    )
                digest.update(chunk)
                fh.write(chunk)
    except FileExistsError:
        raise
    except (Exception, asyncio.CancelledError):
        dest.unlink(missing_ok=True)
        raise
    if size <= 0:
        dest.unlink(missing_ok=True)
        raise AppError(ErrorCode.VALIDATION, "上传文件为空", status_code=422)
    return size, digest.hexdigest()


def _error_msg(exc: BaseException) -> str:
    if isinstance(exc, AppError):
        return (exc.msg or "").strip() or "入库失败"
    text = str(exc).strip()
    return text or exc.__class__.__name__


def _has_original_file(doc: KnowledgeDocument) -> bool:
    key = doc.file_key or doc.storage_path
    if not key:
        return False
    try:
        path = resolve_storage_path(key)
    except AppError:
        return False
    return path.is_file()


def _apply_extract_stats(doc: KnowledgeDocument, extracted: ExtractResult) -> None:
    doc.page_count = int(extracted.page_count or 0)
    doc.ocr_pages = int(extracted.ocr_pages or 0)
    doc.ocr_capped = bool(extracted.ocr_capped)
    doc.formula_fallback = bool(extracted.formula_fallback)


async def _find_by_content_hash(
    db: AsyncSession, *, base_id: int, digest: str
) -> KnowledgeDocument | None:
    if not digest:
        return None
    result = await db.execute(
        select(KnowledgeDocument)
        .where(
            and_(
                KnowledgeDocument.base_id == base_id,
                KnowledgeDocument.content_hash == digest,
            )
        )
        .order_by(KnowledgeDocument.id.desc())
    )
    return result.scalars().first()


def _as_duplicate(doc: KnowledgeDocument, *, base_public_id: str) -> dict[str, Any]:
    return to_kb_item(doc, base_id=base_public_id, duplicate=True)


def to_kb_item(
    doc: KnowledgeDocument,
    *,
    base_id: str | None = None,
    parent_name: str | None = None,
    task_id: str | None = None,
    duplicate: bool = False,
) -> dict[str, Any]:
    """响应字段单独传入，避免同一会话重复读取文档时串用上一次的任务或重复标记。"""
    created_ms = to_epoch_ms(doc.created_at)
    file_key = doc.file_key or doc.storage_path
    return {
        **expiry_fields(doc),
        "id": doc.public_id,
        "baseId": base_id or getattr(doc, "_base_public_id", None),
        "name": doc.name,
        "source": doc.source,
        "kind": doc.kind,
        "parentId": getattr(doc, "parent_id", None),
        "parentName": parent_name,
        "fileType": doc.file_type,
        "size": doc.size,
        "url": doc.url,
        "fileKey": file_key,
        "previewUrl": doc.preview_url,
        "summary": doc.summary,
        "charCount": doc.char_count,
        "chunks": doc.chunk_count,
        "tags": doc.tags or [],
        "uploader": doc.uploader,
        "status": doc.status,
        "errorMsg": doc.error_msg,
        "pageCount": int(getattr(doc, "page_count", 0) or 0),
        "ocrPages": int(getattr(doc, "ocr_pages", 0) or 0),
        "ocrCapped": bool(getattr(doc, "ocr_capped", False)),
        "formulaFallback": bool(getattr(doc, "formula_fallback", False)),
        "reviewStatus": getattr(doc, "review_status", None) or "approved",
        "reviewComment": getattr(doc, "review_comment", None),
        "taskId": task_id,
        "duplicate": duplicate,
        "createdAt": created_ms,
        "createdAtUtc": True,
    }


async def _enqueue_unindexed_ready(
    db: AsyncSession,
    base: Any,
    docs: list[KnowledgeDocument],
) -> None:
    """已解析但未切块的资料（含历史待审核）补进向量，上传即用。"""
    pending = [
        d
        for d in docs
        if (d.status or "") == "ready"
        and (d.kind or "") != "drawing"
        and (d.review_status or "") != "rejected"
        and int(d.chunk_count or 0) == 0
    ]
    stamped = False
    still: list[KnowledgeDocument] = []
    for doc in pending:
        base_pid = str(getattr(base, "public_id", "") or "")
        sidecar = read_extracted_text(base_pid, doc.public_id) if base_pid else ""
        sidecar = sidecar or ""
        body = sidecar if sidecar and not sidecar.startswith("PERFJSON:") else ""
        verdict = classify_kb_document(name=doc.name or "", text=body)
        if verdict.skip_vectorize:
            if not has_skip_rag_tag(doc.tags):
                doc.tags = apply_skip_rag_tag(doc.tags)
                stamped = True
            continue
        if has_skip_rag_tag(doc.tags):
            doc.tags = [str(t) for t in (doc.tags or []) if str(t).strip() != TAG_BID_FOREIGN]
            stamped = True
        still.append(doc)
    if stamped:
        await db.commit()
    pending = still
    if not pending:
        return
    from db.models.knowledge import KnowledgeIngestTask

    busy_result = await db.execute(
        select(KnowledgeIngestTask.document_id).where(
            KnowledgeIngestTask.document_id.in_([d.id for d in pending]),
            KnowledgeIngestTask.status.in_(("queued", "running")),
        )
    )
    busy = {int(x) for x in busy_result.scalars().all() if x is not None}
    for doc in pending:
        if doc.id in busy:
            continue
        doc.review_status = "approved"
        doc.status = "parsing"
        doc.summary = doc.summary or "正在写入检索…"
        await queue.enqueue_ingest_task(db, base=base, doc=doc, force_reextract=False)


async def list_documents(
    db: AsyncSession,
    *,
    base_public_id: str,
    review_status: str | None = None,
) -> list[dict[str, Any]]:
    base = await get_base_by_public_id(db, base_public_id)
    stmt = select(KnowledgeDocument).where(KnowledgeDocument.base_id == base.id)
    rs = (review_status or "").strip().lower()
    if rs in {"pending", "approved", "rejected"}:
        stmt = stmt.where(KnowledgeDocument.review_status == rs)
    result = await db.execute(stmt.order_by(KnowledgeDocument.created_at.desc()))
    docs = result.scalars().all()
    await _enqueue_unindexed_ready(db, base, list(docs))
    names = {d.public_id: d.name for d in docs}
    return [
        to_kb_item(
            d, base_id=base.public_id, parent_name=names.get(d.parent_id) if d.parent_id else None
        )
        for d in docs
    ]


def _normalize_doc_name(name: str) -> str:
    return Path(name or "").name.strip().lower()


async def find_duplicate_documents(
    db: AsyncSession,
    *,
    base_public_id: str,
    name: str,
    url: str | None = None,
) -> list[dict[str, Any]]:
    """同库内按资料名称（忽略大小写）或 URL 判重。"""
    base = await get_base_by_public_id(db, base_public_id)
    result = await db.execute(select(KnowledgeDocument).where(KnowledgeDocument.base_id == base.id))
    norm_name = _normalize_doc_name(name)
    url_key = (url or "").strip().lower()
    out: list[dict[str, Any]] = []
    for doc in result.scalars().all():
        matched = norm_name and _normalize_doc_name(doc.name) == norm_name
        if not matched and url_key and doc.url:
            matched = doc.url.strip().lower() == url_key
        if matched:
            out.append(to_kb_item(doc, base_id=base.public_id))
    out.sort(key=lambda x: int(x.get("createdAt") or 0), reverse=True)
    return out


async def delete_document_record(
    db: AsyncSession,
    *,
    base_public_id: str,
    doc_public_id: str,
) -> dict[str, Any] | None:
    """删除单条资料：向量、磁盘原文件、数据库记录（不 commit）。"""
    base = await get_base_by_public_id(db, base_public_id)
    result = await db.execute(
        select(KnowledgeDocument).where(
            KnowledgeDocument.public_id == doc_public_id,
            KnowledgeDocument.base_id == base.id,
        )
    )
    doc = result.scalar_one_or_none()
    if doc is None:
        return None
    children_result = await db.execute(
        select(KnowledgeDocument).where(
            KnowledgeDocument.base_id == base.id,
            KnowledgeDocument.parent_id == doc.public_id,
        )
    )
    children = list(children_result.scalars().all())
    try:
        store = get_qdrant_store()
    except Exception as exc:  # noqa: BLE001
        logger.warning("get vector store for deletion failed id=%s: %s", doc.public_id, exc)
        store = None
    deleted = to_kb_item(doc, base_id=base.public_id)
    for item in [*children, doc]:
        if store is not None:
            try:
                store.delete_by_doc_id(item.public_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("delete vectors failed id=%s: %s", item.public_id, exc)
        unlink_stored_file(item.file_key or item.storage_path)
        unlink_stored_file(_extracted_text_key(base.public_id, item.public_id))
        unlink_asr_cues(base.public_id, item.public_id)
        await db.delete(item)
    await db.flush()
    return deleted


async def finalize_replacements(
    db: AsyncSession, *, base_public_id: str, candidates: list[dict[str, Any]], item: dict[str, Any]
) -> list[dict[str, Any]]:
    """新版保存后只清理预检命中的旧记录，不能再按名称查询，否则会删掉新版。"""
    if not candidates or item.get("duplicate"):
        return []
    # 同内容重试可能沿用旧 ID。父文档的删除还会级联删除刚上传的图纸。
    keep = {item["id"], item.get("parentId")}
    deleted: list[dict[str, Any]] = []
    for candidate in candidates:
        if candidate["id"] in keep:
            continue
        row = await delete_document_record(
            db, base_public_id=base_public_id, doc_public_id=candidate["id"]
        )
        if row:
            deleted.append(row)
    if deleted:
        await db.commit()
    return deleted


async def ensure_upload_allowed(
    db: AsyncSession,
    *,
    base_public_id: str,
    name: str,
    url: str | None = None,
    force: bool = False,
) -> list[dict[str, Any]]:
    """同名或同 URL 默认报冲突。强制覆盖只记录候选，未收到有效新内容前保留旧版。"""
    dupes = await find_duplicate_documents(db, base_public_id=base_public_id, name=name, url=url)
    if not dupes:
        return []
    if force:
        return dupes
    first = dupes[0]
    hint = f"（{first.get('uploader') or '未知上传者'}）" if first.get("uploader") else ""
    raise AppError(
        ErrorCode.CONFLICT,
        f"资料「{first.get('name') or name}」已存在于当前知识库{hint}，请勿重复上传。"
        f"若确需覆盖请确认继续上传。",
        status_code=409,
    )


async def require_embedding_ready(db: AsyncSession) -> None:
    await get_embedding_client(db)


def _initial_review_status(*, drawing: bool) -> str:
    del drawing
    return "approved"


def _cache_document_text(base_id: str, doc: KnowledgeDocument, text: str) -> None:
    """保留旧版 TXT 原件的编码和换行，读取时可直接从原件获取正文。"""
    key = doc.file_key or doc.storage_path
    if key and resolve_storage_path(key) == resolve_storage_path(
        _extracted_text_key(base_id, doc.public_id)
    ):
        return
    write_extracted_text(base_id, doc.public_id, text)


async def ingest_upload(
    db: AsyncSession,
    *,
    base_public_id: str,
    upload: UploadFile,
    name: str | None = None,
    tags: list[str] | None = None,
    uploader: str | None = None,
    created_by: int | None = None,
    parent_id: str | None = None,
    as_attachment: bool | None = None,
) -> dict[str, Any]:
    """先验证服务配置与文件类型，再保存原件。图纸直接就绪，其余随任务入库。"""
    settings = get_settings()
    filename = _safe_upload_name(upload.filename)
    ext = assert_supported(sniff_extension(filename, upload.content_type))
    base = await get_base_by_public_id(db, base_public_id)
    parent_pid = (parent_id or "").strip() or None
    tag_list = list(tags) if tags is not None else ["手动上传"]
    video = is_video_ext(ext)
    drawing = (not video) and _want_drawing_attachment(
        ext=ext,
        as_attachment=as_attachment,
        parent_id=parent_pid,
        tags=tag_list,
    )
    if drawing and "图纸附件" not in tag_list:
        tag_list.append("图纸附件")

    # 视频走 ASR 后再向量化；图纸旁路
    if not drawing:
        await require_embedding_ready(db)
    if video:
        get_asr_provider()
    public_id = short_id(12)
    # 解析缓存固定使用 {id}.txt，TXT 原件必须有独立的存储路径。
    suffix = "original.txt" if ext == "txt" else ext
    rel_key = f"knowledge/{base_public_id}/{public_id}.{suffix}"
    dest = resolve_storage_path(rel_key)
    max_bytes = (
        int(settings.kb_video_upload_max_bytes) if video else int(settings.kb_upload_max_bytes)
    )
    size, digest = await _write_upload(upload, dest, max_bytes=max_bytes)

    doc = KnowledgeDocument(
        public_id=public_id,
        base_id=base.id,
        name=(name or "").strip() or Path(filename).stem or filename,
        source="file",
        kind="drawing" if drawing else KIND_VIDEO if video else "doc",
        parent_id=parent_pid,
        file_type=ext,
        size=size,
        storage_path=rel_key,
        file_key=rel_key,
        summary="图纸附件（未向量化）" if drawing else SUMMARY_ASR if video else "正在解析…",
        char_count=0,
        chunk_count=0,
        content_hash=digest,
        tags=tag_list,
        uploader=uploader,
        status="ready" if drawing else "parsing",
        review_status=_initial_review_status(drawing=drawing),
        created_by=created_by,
    )
    return await _register_upload(db, base, doc, dest)


async def _register_upload(
    db: AsyncSession, base: KnowledgeBase, doc: KnowledgeDocument, dest: Path
) -> dict[str, Any]:
    """查重后一次提交文档和任务。只有提交成功后才唤醒后台。"""
    # 只有新文档才接管原件。重复上传、父文档不存在或任务创建失败都要回收本次文件。
    staged = False
    try:
        existing = await _find_by_content_hash(db, base_id=base.id, digest=doc.content_hash or "")
        if existing is not None:
            if existing.status == "failed":
                return await reparse_document(
                    db, base_public_id=base.public_id, doc_public_id=existing.public_id
                )
            return _as_duplicate(existing, base_public_id=base.public_id)

        if doc.parent_id:
            parent = await _get_doc_in_base(db, base_id=base.id, public_id=doc.parent_id)
            if parent is None:
                raise AppError(
                    ErrorCode.VALIDATION, "parentId 对应的案例文档不存在", status_code=422
                )

        db.add(doc)
        await db.flush()
        task = None if doc.kind == "drawing" else queue.stage_ingest_task(db, base=base, doc=doc)
        await db.flush()
        staged = True
    except (Exception, asyncio.CancelledError):
        await db.rollback()
        raise
    finally:
        if not staged:
            dest.unlink(missing_ok=True)

    # 文档和任务在同一事务中可见。提交结果未知时保留原件，避免删掉已提交的文件。
    await db.commit()
    if task is not None:
        queue.notify_ingest_worker()
    await db.refresh(doc)
    return to_kb_item(doc, base_id=base.public_id, task_id=task.public_id if task else None)


def _want_drawing_attachment(
    *,
    ext: str,
    as_attachment: bool | None,
    parent_id: str | None,
    tags: list[str],
) -> bool:
    if as_attachment is True:
        return is_drawing_ext(ext)
    if as_attachment is False:
        return False
    if parent_id:
        return is_drawing_ext(ext)
    lowered = {str(t).strip() for t in tags}
    if lowered & {"图纸附件", "图纸", "布置图", "drawing"}:
        return is_drawing_ext(ext)
    return False


async def _get_doc_in_base(
    db: AsyncSession, *, base_id: int, public_id: str
) -> KnowledgeDocument | None:
    result = await db.execute(
        select(KnowledgeDocument).where(
            KnowledgeDocument.base_id == base_id,
            KnowledgeDocument.public_id == public_id,
        )
    )
    return result.scalar_one_or_none()


async def _base_public_id(db: AsyncSession, base_id: int) -> str:
    # 处理单个文档只需库标识，加载完整库对象会连带查询所有文档、授权和历史任务。
    result = await db.execute(select(KnowledgeBase.public_id).where(KnowledgeBase.id == base_id))
    pid = result.scalar_one_or_none()
    if not pid:
        raise AppError(ErrorCode.NOT_FOUND, "knowledge base not found", status_code=404)
    return str(pid)


async def process_document(
    db: AsyncSession, doc: KnowledgeDocument, *, force_reextract: bool = False
) -> None:
    """处理一次文档。异常交给任务执行方，最终状态与任务一起提交。"""
    base_id = await _base_public_id(db, doc.base_id)
    if doc.kind == "drawing":
        doc.status = "ready"
        doc.review_status = "approved"
        doc.summary = doc.summary or "图纸附件（未向量化）"
        doc.chunk_count = 0
        doc.error_msg = None
        return
    if doc.kind == KIND_VIDEO or is_video_ext(doc.file_type):
        await _process_video_document(db, doc, base_id, force_reextract=force_reextract)
        return

    extracted = await _load_or_extract_text(doc, base_id, prefer_cached=not force_reextract)
    text = extracted.text
    apply_expiry(doc, text)
    if extracted.from_file:
        _apply_extract_stats(doc, extracted)
        _cache_document_text(base_id, doc, text)
    if not _keep_summary(doc.summary):
        doc.summary = text[:200]
    doc.char_count = len(text)
    doc.chunk_count = 0
    doc.status = "ready"
    doc.error_msg = None
    doc.review_status = "approved"
    await _vectorize_document(db, doc, text, base_public_id=base_id)


async def process_uploaded_document(public_id: str, *, force_reextract: bool = False) -> None:
    """兼容调用方直接按文档 ID 处理。队列通过 process_document 统一提交任务结果。"""
    async with AsyncSessionLocal() as db:
        query = select(KnowledgeDocument).where(KnowledgeDocument.public_id == public_id)
        doc = (await db.execute(query)).scalar_one_or_none()
        if doc is None:
            raise AppError(ErrorCode.NOT_FOUND, "document not found", status_code=404)
        try:
            await process_document(db, doc, force_reextract=force_reextract)
            await db.commit()
        except Exception as exc:
            await db.rollback()
            doc = (await db.execute(query.with_for_update())).scalar_one_or_none()
            if doc is not None and doc.status == "parsing":
                doc.status = "failed"
                doc.error_msg = _error_msg(exc)[:500]
                await db.commit()
            raise


async def _process_video_document(
    db: AsyncSession,
    doc: KnowledgeDocument,
    base_pid: str,
    *,
    force_reextract: bool = False,
) -> None:
    import time

    doc.kind = KIND_VIDEO
    doc.summary = SUMMARY_ASR
    doc.error_msg = None
    await db.commit()
    await db.refresh(doc)

    t0 = time.monotonic()
    text = ""
    if base_pid and not force_reextract:
        text = (read_extracted_text(base_pid, doc.public_id) or "").strip()

    if len(text) < 4:
        key = doc.file_key or doc.storage_path
        if not key:
            raise AppError(ErrorCode.VALIDATION, ERR_NO_FILE, status_code=422)
        path = resolve_storage_path(key)
        if not path.is_file():
            raise AppError(ErrorCode.VALIDATION, ERR_NO_FILE, status_code=404)
        try:
            result = await transcribe_video_file(
                path,
                display_name=f"{doc.name or 'video'}.{doc.file_type or 'mp4'}",
            )
        except AppError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise AppError(ErrorCode.INTERNAL, ERR_ASR_FAILED, status_code=500) from exc
        text = (result.text or "").strip()
        if len(text) < 4:
            raise AppError(ErrorCode.VALIDATION, ERR_ASR_EMPTY, status_code=422)
        if base_pid:
            write_extracted_text(base_pid, doc.public_id, text)
            write_asr_cues(base_pid, doc.public_id, result.segments)

    asr_ms = int((time.monotonic() - t0) * 1000)
    logger.info(
        "kb video asr done id=%s ms=%s chars=%s",
        doc.public_id,
        asr_ms,
        len(text),
    )

    doc.summary = SUMMARY_EMBED
    await db.commit()
    await db.refresh(doc)

    t1 = time.monotonic()
    timed = build_timed_chunks(text, base_public_id=base_pid, doc_public_id=doc.public_id)
    doc.char_count = len(text)
    doc.chunk_count = 0
    doc.status = "ready"
    doc.error_msg = None
    doc.review_status = "approved"
    try:
        await _vectorize_document(db, doc, text, timed_chunks=timed, base_public_id=base_pid)
    except AppError as exc:
        if "too short" in (exc.msg or "").lower():
            raise AppError(ErrorCode.VALIDATION, ERR_ASR_EMPTY, status_code=422) from exc
        raise
    except Exception as exc:  # noqa: BLE001
        raise AppError(ErrorCode.INTERNAL, ERR_EMBED_FAILED, status_code=500) from exc
    doc.summary = text[:200]
    logger.info(
        "kb video embed done id=%s ms=%s chunks=%s",
        doc.public_id,
        int((time.monotonic() - t1) * 1000),
        doc.chunk_count,
    )


async def _load_or_extract_text(
    doc: KnowledgeDocument,
    base_public_id: str,
    *,
    prefer_cached: bool = True,
) -> ExtractResult:
    """有旁路正文则复用（避免向量化失败时再花一次 OCR）；否则从原文件解析。"""
    cached = (
        read_extracted_text(base_public_id, doc.public_id)
        if prefer_cached and base_public_id
        else None
    )
    if cached:
        return ExtractResult(text=cached, from_file=False)
    key = doc.file_key or doc.storage_path
    if key:
        try:
            path = resolve_storage_path(key)
        except AppError:
            path = None
        if path is not None and path.is_file():
            return await extract_text_from_file(path, ext=doc.file_type)
    raise AppError(ErrorCode.VALIDATION, "无原文件且无解析正文，无法重解析", status_code=422)


async def fail_stale_parsing_documents() -> int:
    """启动时收回入库队列，并把没有任务的 parsing 文档标失败。"""
    return await queue.reclaim_stale_tasks()


async def reparse_document(
    db: AsyncSession,
    *,
    base_public_id: str,
    doc_public_id: str,
) -> dict[str, Any]:
    """重新解析只重置状态并入队。旧缓存保留到解析成功，旧向量在新向量就绪后替换。"""
    base = await get_base_by_public_id(db, base_public_id)
    result = await db.execute(
        select(KnowledgeDocument)
        .where(
            KnowledgeDocument.public_id == doc_public_id,
            KnowledgeDocument.base_id == base.id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    doc = result.scalar_one_or_none()
    if doc is None:
        raise AppError(ErrorCode.NOT_FOUND, "document not found", status_code=404)
    if doc.status == "parsing":
        raise AppError(ErrorCode.CONFLICT, "文档正在解析，请稍候", status_code=409)

    if (doc.kind or "") == "drawing":
        doc.status = "ready"
        doc.review_status = "approved"
        doc.error_msg = None
        doc.summary = "图纸附件（未向量化）"
        doc.chunk_count = 0
        await db.commit()
        await db.refresh(doc)
        return to_kb_item(doc, base_id=base.public_id)

    video = doc.kind == KIND_VIDEO or is_video_ext(doc.file_type)
    if video:
        await require_embedding_ready(db)
        get_asr_provider()
        doc.kind = KIND_VIDEO
    else:
        doc.page_count = 0
        doc.ocr_pages = 0
        doc.ocr_capped = False
        doc.formula_fallback = False
    doc.status = "parsing"
    doc.review_status = "approved"
    doc.error_msg = None
    if not _keep_summary(doc.summary):
        doc.summary = SUMMARY_ASR if video else "正在重新解析…"
    doc.chunk_count = 0
    doc.char_count = 0
    task = await queue.enqueue_ingest_task(
        db, base=base, doc=doc, force_reextract=video or _has_original_file(doc)
    )
    await db.refresh(doc)
    return to_kb_item(doc, base_id=base.public_id, task_id=task.public_id)


async def attach_document(
    db: AsyncSession,
    *,
    base_public_id: str,
    doc_public_id: str,
    parent_id: str | None,
    as_attachment: bool | None = True,
) -> dict[str, Any]:
    """把 PDF/图片挂到案例卡。默认同时改为图纸附件并删掉已写入的向量。"""
    base = await get_base_by_public_id(db, base_public_id)
    doc = await _get_doc_in_base(db, base_id=base.id, public_id=doc_public_id)
    if doc is None:
        raise AppError(ErrorCode.NOT_FOUND, "document not found", status_code=404)
    if doc.status == "parsing":
        raise AppError(ErrorCode.CONFLICT, "文档正在解析，请稍候", status_code=409)

    parent_pid = (parent_id or "").strip() or None
    parent = None
    if parent_pid:
        if parent_pid == doc.public_id:
            raise AppError(ErrorCode.VALIDATION, "不能挂到自己", status_code=422)
        parent = await _get_doc_in_base(db, base_id=base.id, public_id=parent_pid)
        if parent is None:
            raise AppError(ErrorCode.VALIDATION, "parentId 对应的案例文档不存在", status_code=422)
        if (parent.kind or "") == "drawing":
            raise AppError(ErrorCode.VALIDATION, "不能挂到图纸附件上", status_code=422)

    become_drawing = as_attachment is not False and is_drawing_ext(doc.file_type)
    if as_attachment is True and not is_drawing_ext(doc.file_type):
        raise AppError(ErrorCode.VALIDATION, "只有 PDF/图片才能作为图纸附件", status_code=422)

    if become_drawing:
        try:
            get_qdrant_store().delete_by_doc_id(doc.public_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("attach delete vectors failed id=%s: %s", doc.public_id, exc)
        doc.kind = "drawing"
        doc.review_status = "approved"
        doc.chunk_count = 0
        doc.ocr_pages = 0
        doc.ocr_capped = False
        doc.summary = "图纸附件（未向量化）"
        tags = [str(t) for t in (doc.tags or [])]
        if "图纸附件" not in tags:
            tags.append("图纸附件")
        doc.tags = tags
        doc.status = "ready"
        doc.error_msg = None

    doc.parent_id = parent_pid
    await db.commit()
    await db.refresh(doc)
    return to_kb_item(doc, base_id=base.public_id, parent_name=parent.name if parent else None)


async def ingest_text(
    db: AsyncSession,
    *,
    base_public_id: str,
    name: str,
    content: str,
    source: str = "text",
    file_type: str | None = "txt",
    size: int | None = None,
    url: str | None = None,
    file_key: str | None = None,
    preview_url: str | None = None,
    kind: str = "doc",
    tags: list[str] | None = None,
    uploader: str | None = None,
    created_by: int | None = None,
    public_id: str | None = None,
    parent_id: str | None = None,
    skip_dedup: bool = False,
) -> dict[str, Any]:
    text = content.strip()
    if len(text) < 4:
        raise AppError(ErrorCode.VALIDATION, "content too short", status_code=422)

    if kind != "drawing":
        await require_embedding_ready(db)

    base = await get_base_by_public_id(db, base_public_id)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    existing = None
    if not skip_dedup:
        existing = await _find_by_content_hash(db, base_id=base.id, digest=digest)
    if existing is not None and existing.status != "failed":
        return _as_duplicate(existing, base_public_id=base.public_id)
    if existing is not None and existing.status == "failed":
        _cache_document_text(base.public_id, existing, text)
        return await reparse_document(
            db, base_public_id=base_public_id, doc_public_id=existing.public_id
        )

    public_id = (public_id or "").strip() or short_id(12)
    tag_list = list(tags or [])
    if is_layout_case_card(text) and "布置案例" not in tag_list:
        tag_list.append("布置案例")
    doc = KnowledgeDocument(
        public_id=public_id,
        base_id=base.id,
        name=name.strip() or "untitled",
        source=source,
        kind=kind,
        file_type=file_type,
        size=size if size is not None else len(text.encode("utf-8")),
        url=url,
        storage_path=file_key,
        file_key=file_key,
        preview_url=preview_url,
        summary=text[:200],
        char_count=len(text),
        chunk_count=0,
        content_hash=digest,
        parent_id=(parent_id or "").strip() or None,
        tags=tag_list,
        uploader=uploader,
        status="parsing",
        review_status=_initial_review_status(drawing=(kind == "drawing")),
        created_by=created_by,
    )
    apply_expiry(doc, text)
    db.add(doc)
    await db.flush()

    try:
        _cache_document_text(base.public_id, doc, text)
        doc.status = "ready"
        doc.review_status = "approved"
        doc.error_msg = None
        if kind != "drawing":
            await _vectorize_document(db, doc, text, base_public_id=base.public_id)
    except Exception as exc:  # noqa: BLE001
        doc.status = "failed"
        doc.error_msg = _error_msg(exc)
        await db.commit()
        await db.refresh(doc)
        if isinstance(exc, AppError):
            raise
        raise AppError(ErrorCode.INTERNAL, f"ingest failed: {exc}", status_code=500) from exc

    await db.commit()
    await db.refresh(doc)
    return to_kb_item(doc, base_id=base.public_id)


def _apply_skip_rag(doc: KnowledgeDocument, reason: str) -> None:
    doc.tags = apply_skip_rag_tag(doc.tags)
    doc.chunk_count = 0
    doc.status = "ready"
    doc.error_msg = None
    summary = doc.summary or ""
    if not _keep_summary(summary):
        doc.summary = (reason or "未向量化，检索将跳过")[:200]


def _defer_vectorization(
    doc: KnowledgeDocument, text: str, base_public_id: str, exc: Exception
) -> None:
    """向量库不可用时保留完整正文，允许稍后补索引。"""
    _cache_document_text(base_public_id, doc, text)
    doc.char_count = len(text.strip())
    doc.chunk_count = 0
    doc.status = "ready"
    doc.error_msg = (
        "待向量化：向量库暂不可用，原文件和解析正文已保留，恢复后请重新索引。" + _error_msg(exc)
    )[:500]
    logger.warning("vectorization deferred id=%s: %s", doc.public_id, exc)


def _timed_payload(pieces: list[TimedChunk]) -> tuple[list[str], list[dict[str, int]] | None]:
    """字幕过滤空白时同步过滤时间戳，防止检索定位到错误的视频片段。"""
    chunks: list[str] = []
    metadata: list[dict[str, int]] = []
    for piece in pieces:
        content = (piece.content or "").strip()
        if not content:
            continue
        row: dict[str, int] = {}
        if piece.start_ms is not None:
            row["startMs"] = int(piece.start_ms)
        if piece.end_ms is not None:
            row["endMs"] = int(piece.end_ms)
        chunks.append(content)
        metadata.append(row)
    return chunks, metadata if any(metadata) else None


async def _vectorize_document(
    db: AsyncSession,
    doc: KnowledgeDocument,
    text: str,
    *,
    base_public_id: str | None = None,
    timed_chunks: list[TimedChunk] | None = None,
) -> bool | None:
    """仅向量存储延迟时返回 False，具体事务由调用方提交。"""

    cleaned = text.strip()
    if len(cleaned) < 4:
        raise AppError(ErrorCode.VALIDATION, "content too short", status_code=422)

    verdict = classify_kb_document(name=doc.name or "", text=cleaned, tags=doc.tags)
    if verdict.skip_vectorize:
        try:
            get_qdrant_store().delete_by_doc_id(doc.public_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("skip-rag delete vectors failed id=%s: %s", doc.public_id, exc)
        _apply_skip_rag(doc, verdict.reason)
        return None

    if has_skip_rag_tag(doc.tags):
        doc.tags = [str(t) for t in (doc.tags or []) if str(t).strip() != TAG_BID_FOREIGN]

    base_public_id = base_public_id or await _base_public_id(db, doc.base_id)

    if not timed_chunks and doc.kind == KIND_VIDEO:
        timed_chunks = build_timed_chunks(
            cleaned, base_public_id=base_public_id, doc_public_id=doc.public_id
        )
    if timed_chunks is not None:
        chunks, meta = _timed_payload(timed_chunks)
    else:
        chunks, meta = split_text(cleaned), None

    if not chunks:
        raise AppError(ErrorCode.VALIDATION, "content too short after chunk", status_code=422)

    try:
        store = get_qdrant_store()
    except Exception as exc:  # noqa: BLE001
        _defer_vectorization(doc, text, base_public_id, exc)
        return False
    embedder = await get_embedding_client(db)
    vectors = await embedder.embed_documents(chunks)
    if len(vectors) != len(chunks) or not all(vectors):
        raise AppError(ErrorCode.INTERNAL, "分块与向量数量不一致或存在空向量", status_code=500)
    try:
        store.delete_by_doc_id(doc.public_id)
        store.upsert_chunks(
            public_id=doc.public_id,
            kb_id=base_public_id,
            name=doc.name,
            source=doc.source,
            tags=doc.tags if isinstance(doc.tags, list) else [],
            chunks=chunks,
            vectors=vectors,
            chunk_meta=meta,
        )
    except Exception as exc:  # noqa: BLE001
        _defer_vectorization(doc, text, base_public_id, exc)
        return False
    doc.char_count = len(cleaned)
    doc.chunk_count = len(chunks)
    if not _keep_summary(doc.summary):
        doc.summary = cleaned[:200]
    doc.status = "ready"
    doc.error_msg = None
    return None


async def get_document_preview(
    db: AsyncSession,
    *,
    base_public_id: str,
    doc_public_id: str,
) -> dict[str, Any]:
    """返回文档元数据 + 向量库文本块拼接预览。"""
    base = await get_base_by_public_id(db, base_public_id)
    result = await db.execute(
        select(KnowledgeDocument).where(
            KnowledgeDocument.public_id == doc_public_id,
            KnowledgeDocument.base_id == base.id,
        )
    )
    doc = result.scalar_one_or_none()
    if doc is None:
        raise AppError(ErrorCode.NOT_FOUND, "document not found", status_code=404)

    chunks: list[dict[str, Any]] = []
    try:
        chunks = get_qdrant_store().list_chunks_by_doc_id(doc_public_id)
    except Exception:  # noqa: BLE001
        chunks = []

    sidecar = read_extracted_text(base.public_id, doc_public_id)
    parts = [str(c.get("content") or "") for c in chunks if str(c.get("content") or "").strip()]
    qdrant_text = "\n\n".join(parts).strip()
    truncated = False
    if sidecar:
        content = sidecar
    elif qdrant_text:
        content = qdrant_text
    elif doc.summary:
        content = doc.summary
        truncated = True
    else:
        content = ""

    return {
        "item": to_kb_item(doc, base_id=base.public_id),
        "chunks": chunks,
        "content": content,
        "truncated": truncated,
    }


_FILE_MIME = {
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".json": "application/json",
    ".xml": "application/xml",
    ".yaml": "text/yaml",
    ".yml": "text/yaml",
    ".xls": "application/vnd.ms-excel",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}


def _guess_file_mime(path: Path) -> str:
    return _FILE_MIME.get(path.suffix.lower(), "application/octet-stream")


async def resolve_document_file(
    db: AsyncSession,
    *,
    base_public_id: str,
    doc_public_id: str,
) -> tuple[Path, str, str]:
    """原件落盘路径、下载名、MIME。无原件抛 404（不做 txt 回退）。"""
    base = await get_base_by_public_id(db, base_public_id)
    result = await db.execute(
        select(KnowledgeDocument).where(
            KnowledgeDocument.public_id == doc_public_id,
            KnowledgeDocument.base_id == base.id,
        )
    )
    doc = result.scalar_one_or_none()
    if doc is None:
        raise AppError(ErrorCode.NOT_FOUND, "文档不存在", status_code=404)

    key = doc.file_key or doc.storage_path
    if not key:
        raise AppError(ErrorCode.NOT_FOUND, "文档无原文件", status_code=404)
    try:
        path = resolve_storage_path(key)
    except AppError as exc:
        raise AppError(ErrorCode.NOT_FOUND, "文档无原文件", status_code=404) from exc
    if path is None or not path.is_file():
        raise AppError(ErrorCode.NOT_FOUND, "文档无原文件", status_code=404)

    stem = (doc.name or path.stem or doc.public_id).replace("/", "_").replace("\\", "_")
    suffix = path.suffix or ""
    if suffix and not stem.lower().endswith(suffix.lower()):
        name = f"{stem}{suffix}"
    else:
        name = path.name or f"{stem}.bin"
    return path, name, _guess_file_mime(path)


async def download_document(
    db: AsyncSession,
    *,
    base_public_id: str,
    doc_public_id: str,
) -> tuple[bytes, str, str]:
    """优先磁盘原文件；否则导出预览正文为 txt。"""
    try:
        path, name, media = await resolve_document_file(
            db, base_public_id=base_public_id, doc_public_id=doc_public_id
        )
        return path.read_bytes(), name, media
    except AppError as exc:
        if exc.status_code != 404:
            raise

    preview = await get_document_preview(
        db, base_public_id=base_public_id, doc_public_id=doc_public_id
    )
    # get_document_preview 在文档不存在时已抛 404；这里仅无原件回退
    base = await get_base_by_public_id(db, base_public_id)
    result = await db.execute(
        select(KnowledgeDocument).where(
            KnowledgeDocument.public_id == doc_public_id,
            KnowledgeDocument.base_id == base.id,
        )
    )
    doc = result.scalar_one_or_none()
    if doc is None:
        raise AppError(ErrorCode.NOT_FOUND, "document not found", status_code=404)
    content = str(preview.get("content") or doc.summary or doc.name or "")
    if not content.strip():
        raise AppError(40402, "文档无可导出内容", status_code=404)
    filename = f"{doc.name or doc.public_id}.txt".replace("/", "_").replace("\\", "_")
    return content.encode("utf-8"), filename, "text/plain; charset=utf-8"


async def search_chunks(
    db: AsyncSession,
    *,
    query: str,
    top_k: int = 5,
    min_score: float = 0.0,
    kb_id: str | None = None,
    kb_ids: list[str] | None = None,
    company_scoped: bool = False,
) -> list[dict[str, Any]]:
    from api.services.knowledge.access import is_company_tender_library_id
    from api.services.knowledge.rerank import compact_search_query

    q = compact_search_query(query)
    if not q:
        raise AppError(ErrorCode.VALIDATION, "query is required", status_code=422)

    requested_ids = list(filter(None, kb_ids or [])) or ([kb_id] if kb_id else [])
    company_ids = [pid for pid in requested_ids if is_company_tender_library_id(pid)]
    if company_ids and not company_scoped:
        kb_id = None
        kb_ids = [pid for pid in requested_ids if not is_company_tender_library_id(pid)]
        if not kb_ids:
            return []
        company_ids = []

    embedder = await get_embedding_client(db)
    vector = await embedder.embed_query(q)
    return await retrieval.retrieve_chunks(
        db,
        get_qdrant_store(),
        query=q,
        vector=vector,
        top_k=top_k,
        min_score=min_score,
        kb_id=kb_id,
        kb_ids=kb_ids,
        company_ids=company_ids,
    )


async def search_knowledge_docs(
    db: AsyncSession,
    *,
    query: str,
    top_k: int = 3,
    min_score: float = 0.0,
    kb_id: str | None = None,
    kb_ids: list[str] | None = None,
    max_drawings: int = 2,
) -> list[dict[str, Any]]:
    """召回后按文档折叠成完整案例（最多 top_k 篇），并附带最多 2 张图纸缩略图。"""
    doc_k = max(1, min(int(top_k), 8))
    hits = await search_chunks(
        db,
        query=query,
        top_k=max(8, doc_k * 4),
        min_score=min_score,
        kb_id=kb_id,
        kb_ids=kb_ids,
    )
    return await retrieval.resolve_cases(
        db,
        hits,
        max_docs=doc_k,
        max_images=max(0, min(int(max_drawings), 2)),
        load_text=read_extracted_text,
        preview_drawing=_preview_drawing_bytes,
    )


def _preview_drawing_bytes(doc: KnowledgeDocument) -> bytes | None:
    key = doc.file_key or doc.storage_path
    if not key:
        return None
    try:
        path = resolve_storage_path(key)
    except AppError:
        return None
    if not path.is_file():
        return None
    try:
        return preview_jpeg_from_file(path, ext=doc.file_type)
    except Exception as exc:  # noqa: BLE001
        logger.warning("drawing preview failed id=%s: %s", doc.public_id, exc)
        return None


async def delete_document(
    db: AsyncSession, *, base_public_id: str, doc_public_id: str
) -> dict[str, Any]:
    deleted = await delete_document_record(
        db, base_public_id=base_public_id, doc_public_id=doc_public_id
    )
    if deleted is None:
        raise AppError(ErrorCode.NOT_FOUND, "document not found", status_code=404)
    await db.commit()
    items = await list_documents(db, base_public_id=base_public_id)
    return {"items": items, "deleted": deleted}
