"""技术资料上传与分页定位。评分和章节检索只读取解析结果。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from uuid import uuid4

from api.services.tenders import technical_sources
from api.services.tenders.evidence import evidence_chunks
from common.errors import AppError, ErrorCode

_MAX_SOURCE_BYTES = 20 * 1024 * 1024


def _docx_source_rows(path: Path, text: str, *, has_ocr: bool) -> list[dict]:
    from docx import Document
    from docx.oxml.ns import qn

    body = Document(path).element.body
    rendered = qn("w:lastRenderedPageBreak")
    explicit = qn("w:br")
    text_tag = qn("w:t")
    page_type = qn("w:type")
    use_rendered = next(body.iter(rendered), None) is not None
    has_break = use_rendered or any(node.get(page_type) == "page" for node in body.iter(explicit))
    page = 1
    blocks = []
    for paragraph in body.iter(qn("w:p")):
        parts = []
        for node in paragraph.iter():
            if node.tag == text_tag:
                parts.append(node.text or "")
            elif node.tag == rendered or (
                not use_rendered and node.tag == explicit and node.get(page_type) == "page"
            ):
                blocks.append((page, "".join(parts)))
                parts.clear()
                page += 1
        blocks.append((page, "".join(parts)))
    if has_break:
        pages: dict[int, list[str]] = {}
        for number, block in blocks:
            if block.strip():
                pages.setdefault(number, []).append(block)
        rows = [{"page": number, "text": "\n".join(parts)} for number, parts in pages.items()]
    else:
        rows = []
    # OCR 段落没有图片到页码的映射，单独保留块位置。
    ocr_blocks = re.split(r"(?m)^\[图\]\s*\n", text)[1:] if has_ocr else []
    unpaged = ([] if has_break else [block for _, block in blocks]) + ocr_blocks
    if not rows and not any(block.strip() for block in unpaged):
        unpaged = list(evidence_chunks(text))
    unpaged = [block for block in unpaged if block.strip()]
    rows.extend(
        {"page": None, "text": block, "blockIndex": i, "blockTotal": len(unpaged)}
        for i, block in enumerate(unpaged, 1)
    )
    return rows


async def save_tech_source(data: bytes, filename: str) -> dict[str, str]:
    """解析本次上传的技术资料，保存原文件、定位索引和展示文件名。"""
    ext = Path(filename or "").suffix.lower().lstrip(".")
    if ext not in {"docx", "pdf"} or not data or len(data) > _MAX_SOURCE_BYTES:
        raise AppError(
            ErrorCode.VALIDATION, "技术资料须为非空且不超过 20 MB 的 docx/pdf", status_code=422
        )
    source_id = uuid4().hex[:16]
    root = technical_sources.source_dir()
    path = root / f"{source_id}.{ext}"
    index_path = root / f"{source_id}.jsonl"
    metadata_path = root / f"{source_id}.meta.json"
    path.write_bytes(data)
    try:
        from api.services.knowledge.parsers import extract_text_from_file

        extracted = await extract_text_from_file(path, ext=ext)
        text = (extracted.text or "").strip()
        if not text:
            raise AppError(
                ErrorCode.VALIDATION,
                "技术资料未提取到文字，请上传可读取的 docx/pdf",
                status_code=422,
            )
        rows = [{"page": None, "text": text}]
        if ext == "docx":
            rows = _docx_source_rows(path, text, has_ocr=bool(extracted.ocr_pages))
        if ext == "pdf":
            markers = list(re.finditer(r"(?m)^\[第([1-9]\d*)页\][ \t]*$", text))
            numbers = [int(marker[1]) for marker in markers]
            if markers and numbers == sorted(set(numbers)) and numbers[-1] <= extracted.page_count:
                preamble = text[: markers[0].start()].strip()
                rows = [
                    {
                        "page": number,
                        "text": text[
                            marker.end() : next_marker.start() if next_marker else len(text)
                        ].strip(),
                    }
                    for number, marker, next_marker in zip(
                        numbers, markers, [*markers[1:], None], strict=True
                    )
                ]
                if preamble:
                    rows.insert(0, {"page": None, "text": preamble})
            else:
                rows[0]["unreliablePageMarkers"] = True
        index_path.write_text(
            "".join(
                json.dumps({"fileId": source_id, **row}, ensure_ascii=False) + "\n"
                for row in rows
                if row["text"]
            ),
            encoding="utf-8",
        )
        metadata_path.write_text(
            json.dumps({"filename": Path(filename).name}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        for artifact in (path, index_path, metadata_path):
            artifact.unlink(missing_ok=True)
        raise
    return {"sourceId": source_id, "filename": Path(filename).name, "chars": str(len(text))}
