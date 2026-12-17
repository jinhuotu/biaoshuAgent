"""上传技术资料的项目匹配、证据索引和按章节检索。评分引用和技术起草共用。"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from api.services.tenders.assets import tender_assets_dir
from api.services.tenders.evidence import (
    Evidence,
    evidence_chunks,
    format_records,
    make_evidence,
    retrieve,
)
from api.services.tenders.material_identity import standard_material_key
from api.services.tenders.schema import BidBrief, PlaceholderItem
from common.config import get_settings

logger = logging.getLogger("api.tenders.gen_tech_plan")
_SOURCE_ID = re.compile(r"^[a-f0-9]{16}$")
_MAX_SOURCE_CHARS = 24_000


def source_dir() -> Path:
    path = tender_assets_dir() / "tech-plan-sources"
    path.mkdir(parents=True, exist_ok=True)
    return path


def source_file_limit(settings, *, strict: bool = False) -> int:
    max_files = getattr(settings, "evidence_max_files", 0)
    if not hasattr(settings, "evidence_max_files"):
        logger.warning("配置 evidence_max_files 缺失，按不限文件数处理，请重启后端")
        if strict:
            raise AttributeError("evidence_max_files")
    return max_files


def _read_source(root: Path, source_id: str) -> tuple[str, list[dict] | None]:
    """优先使用保留页码和块号的索引，旧版纯文本不推测页码。"""
    path = root / f"{source_id}.txt"
    index_path = root / f"{source_id}.jsonl"
    label = source_id
    metadata = root / f"{source_id}.meta.json"
    if metadata.is_file():
        try:
            label = str(json.loads(metadata.read_text(encoding="utf-8")).get("filename") or label)
        except (ValueError, AttributeError):
            pass
    if index_path.is_file():
        rows = [json.loads(line) for line in index_path.read_text(encoding="utf-8").splitlines()]
    elif path.is_file():
        rows = [{"page": None, "text": path.read_text(encoding="utf-8")}]
    else:
        return label, None
    return label, rows


def _matched_sources(ids, *, brief, notes, pending=None):
    """先校验编号和项目归属。只有确认匹配的文件才能进入证据池。"""
    from api.services.tenders.source_match import match_source, require_source_match

    ids = list(dict.fromkeys(str(raw or "").strip().lower() for raw in ids))
    max_files = source_file_limit(get_settings())
    if 0 < max_files < len(ids):
        logger.warning("技术资料文件上限：截断 %d 份，总计 %d 份", len(ids) - max_files, len(ids))
        ids = ids[:max_files]
    root = source_dir()
    for source_id in ids:
        if not _SOURCE_ID.fullmatch(source_id):
            notes.append("技术资料来源：无效资料编号；未匹配，未采用")
            continue
        label, rows = _read_source(root, source_id)
        if rows is None:
            notes.append(f"技术资料来源：{label}；未匹配，文件不存在，未采用")
            continue
        text = "\n\n".join(row["text"] for row in rows)
        title = next((line.strip() for line in text.splitlines() if line.strip()), "")[:120]
        candidate = match_source(
            brief,
            title=title,
            text=text,
            source_name=label,
        )
        result = require_source_match(candidate)
        if candidate.status in {"unknown", "unverified"}:
            if pending is not None:
                pending.append(
                    {
                        "label": label,
                        "状态": "待核验未采用",
                        "原因": result.reason,
                        "首段 40 字": " ".join(text.split())[:40],
                    }
                )
            notes.append(f"技术资料来源：{label}；未匹配到项目依据，待核验未采用（{result.reason}）")
        elif result.status == "matched":
            notes.append(f"技术资料来源：{label}；已匹配（{result.reason}）")
            yield source_id, label, title, rows
        else:
            notes.append(f"技术资料来源：{label}；未匹配，未采用（{result.reason}）")


def pending_sources(ids, *, brief, notes) -> list[dict]:
    pending = []
    for _ in _matched_sources(ids, brief=brief, notes=notes, pending=pending):
        pass
    return pending


def build_source_index(ids, *, brief, notes, pending=None) -> list[Evidence]:
    """分块后保留上传文件名和页码。文件标题与文件名分类冲突时不指定类别。"""
    index = []
    for source_id, label, title, rows in _matched_sources(
        ids, brief=brief, notes=notes, pending=pending
    ):
        if any(row.get("blockIndex") for row in rows):
            if not any(row["page"] for row in rows):
                notes.append(f"该 docx 无分页信息，按块定位：{source_id}")
            else:
                notes.append(f"该 docx 部分内容无分页信息，按块定位：{source_id}")
        elif any(row.get("unreliablePageMarkers") for row in rows):
            notes.append(f"该文件无可靠页标：{source_id}")
        elif any(row["page"] is None for row in rows):
            notes.append(f"证据缺页码：{source_id}")
        kinds = {
            standard_material_key(PlaceholderItem(title=name)) for name in (title, Path(label).stem)
        } - {""}
        kind = next(iter(kinds)) if len(kinds) == 1 else ""
        chunks = ((row, chunk) for row in rows for chunk in evidence_chunks(row["text"]))
        index.extend(
            make_evidence(
                label,
                chunk,
                matched=True,
                kind=kind,
                page=row["page"],
                seq=seq,
                block_index=row.get("blockIndex"),
                block_total=row.get("blockTotal"),
            )
            for seq, (row, chunk) in enumerate(chunks, 1)
        )
    return index


def user_sources_for(index, *, chapter_title, requirements, notes, project_name="") -> str:
    """检索当前章节。仅整卷共用一个技术方案时，允许以项目名补查已匹配的资料。"""
    kinds = {
        standard_material_key(PlaceholderItem(key=req.slotKey, title=req.text))
        for req in requirements
    }
    kind = next(iter(kinds)) if len(kinds) == 1 else ""
    query = "；".join([chapter_title, *(req.text for req in requirements)])
    hits = retrieve(query, index, requirement_kind=kind)
    if not hits and not requirements and chapter_title == "技术方案" and project_name.strip():
        hits = retrieve(project_name, index)
    rendered = format_records(hits, budget=get_settings().evidence_section_budget)
    review_note = "主体未能确认，请人工核对"
    if any(not rec.subject_match for rec in hits) or (
        index and not any(rec.subject_match for rec in index)
    ):
        notes.append(f"技术章节「{chapter_title}」：{review_note}")
        if not any(rec.subject_match for rec in hits):
            return "\n".join(part for part in (f"【待核验】{review_note}", rendered) if part)
    if not rendered:
        if re.search(r"评审(?:标准|规则|办法|程序|细则)?\s*$", chapter_title):
            return "本章为评审规则，材料来自招标文件"
        if not index:
            notes.append(f"技术章节「{chapter_title}」：本卷无可检索的上传资料")
            return "【待补充】本卷无可检索的上传资料"
        notes.append(f"技术章节「{chapter_title}」证据未命中：建议补充与章节要求对应的证明材料")
        return "【待补充】缺少与本章节要求匹配的上传资料"
    return rendered


def user_sources(ids: list[str], *, brief: BidBrief, notes: list[str]) -> str:
    if get_settings().evidence_enabled:
        return user_sources_for(
            build_source_index(ids, brief=brief, notes=notes),
            chapter_title=brief.projectName or brief.bidContent,
            requirements=(),
            notes=notes,
        )
    return "\n\n".join(
        row["text"]
        for _, _, _, rows in _matched_sources(ids, brief=brief, notes=notes)
        for row in rows
    )[:_MAX_SOURCE_CHARS]
