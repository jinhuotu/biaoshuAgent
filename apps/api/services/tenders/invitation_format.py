"""从本次邀请书提取格式章与大纲，并在确定组卷模式后准备预览稿。"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

from api.services.tenders.assets import tender_invitations_dir, tenders_output_dir
from api.services.tenders.schema import BidBrief, OutlineItem


def read_outline(brief: BidBrief, path: Path, invitation: str) -> list[OutlineItem]:
    """格式章取自主文件，授权要求按合并后的全文判断。"""
    from api.services.tenders.outline import (
        choose_layout_mode,
        extract_auth_need,
        extract_outline,
        hydrate_tech_excerpts,
    )

    if path.suffix.lower() == ".docx":
        from api.services.tenders.format_index import word_format_section

        native_chapter, native_section = word_format_section(path, include_table_text=False)
        parsed_chapter, outline_items = extract_outline(native_section)
        chapter = native_chapter or parsed_chapter
    else:
        chapter, outline_items = extract_outline(invitation)
    brief.authNeed = extract_auth_need(invitation, outline_items)

    brief.authEnabled = bool(brief.authEnabled)
    brief.layoutMode = choose_layout_mode(chapter, outline_items)
    brief.requirementsDriven = False
    brief.formatConfirmed = False
    brief.outlineChapter = chapter
    brief.outlineItems = hydrate_tech_excerpts(outline_items)
    return outline_items


async def prepare_format_preview(brief: BidBrief, paths: list[Path]) -> list[str]:
    """多文件时可从附件截取格式章。预览稿只有实际落盘后才提供给前端。"""
    if brief.layoutMode != "outline":
        return []
    if paths[0].suffix.lower() != ".docx":
        return ["格式章只从 Word 原件截取，请将招标文件另存为 .docx 后重新上传"]

    from api.services.tenders.invitation_attachment import format_source
    from api.services.tenders.format_source import prepare_word_format_docx

    invitation_id = brief.invitationId
    fmt_note = await asyncio.to_thread(
        prepare_word_format_docx, format_source(paths), invitation_id
    )
    if not fmt_note:
        return []
    notes = [fmt_note]
    src = tender_invitations_dir() / f"{invitation_id}.format.docx"
    if src.is_file():
        dest = tenders_output_dir() / src.name
        await asyncio.to_thread(shutil.copyfile, src, dest)
        notes.append(f"格式章空白稿已保存，可预览：{dest.name}")
    return notes


def outline_notes(brief: BidBrief, outline_items: list[OutlineItem]) -> list[str]:
    chapter = brief.outlineChapter
    notes: list[str] = []
    if outline_items:
        copied = sum(1 for item in outline_items if (item.body or "").strip())
        if brief.layoutMode == "outline":
            notes.append(
                f"已抽出组卷大纲 {len(outline_items)} 条"
                + (f"（{chapter}）" if chapter else "")
                + f"，将按大纲组卷；已复制空白稿 {copied} 节，承诺函只填单位和日期"
            )
        else:
            notes.append(
                f"已抽出组卷大纲 {len(outline_items)} 条"
                + (f"（{chapter}）" if chapter else "")
                + "，本标仍用公司固定模板；可在组卷大纲中改为按本标招标书组卷"
            )
    else:
        notes.append("未从招标书抽出「投标/响应文件格式」章节，生成仍用公司固定模板")
    return notes
