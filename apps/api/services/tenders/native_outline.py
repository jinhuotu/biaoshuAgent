"""在正文写入前选定原版格式并恢复大纲。只更新当前 brief，保留人工编辑。"""

from __future__ import annotations

import re

from docx import Document
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

from api.services.tenders import assets, format_index, format_source
from api.services.tenders.classifier import classify_content
from api.services.tenders.format_index import _cover_signoff, _directory_entry, _key, toc_block_ids
from api.services.tenders.outline import classify_kind, extract_outline, is_outline_chapter
from api.services.tenders.schema import BidBrief, OutlineItem
from api.services.tenders.slice_rules import is_format_start


def prefer_native_format(
    brief: BidBrief, *, resolve_format: format_source.FormatPath | None = None
) -> bool:
    """原件正文的格式章优先于旧表单状态。未命中时保持原有选择。"""
    chapter = brief.outlineChapter
    section = ""
    if re.fullmatch(r"[a-f0-9]{10,16}", brief.invitationId or ""):
        heading, section = format_index.word_format_section(
            assets.tender_invitations_dir() / f"{brief.invitationId}.docx", include_table_text=False
        )
        chapter = heading or chapter
    if not is_format_start(chapter):
        return False

    brief.outlineChapter = chapter
    brief.layoutMode = "outline"
    brief.requirementsDriven = False
    _restore_source_order(brief, section)
    # 补章先于样式恢复，避免改变已有的章节 ID、顺序和标题去重结果。
    _supplement_outline(brief)
    _recover_styled_chapters(brief, resolve_format or format_source.word_format_file)
    return True


def _restore_source_order(brief: BidBrief, section: str) -> None:
    """仅重建空大纲或旧需求分组。按标题复用编辑过的章节，未匹配项保留在末尾。"""
    current = brief.outlineItems
    if not section or (current and not any(i.id.startswith("req-group-") for i in current)):
        return
    _, recovered = extract_outline(section)
    if not recovered:
        return

    edits = {_key(i.title): i for i in current if not i.id.startswith("req-group-")}
    restored = [edits.pop(_key(item.title), item) for item in recovered]
    brief.outlineItems = [*restored, *edits.values()]


def _heading_rank(p: Paragraph) -> int | None:
    """段落指定的大纲级别覆盖样式。沿用原版恢复对英文 Heading 的回退规则。"""
    direct = p._p.find("w:pPr/w:outlineLvl", p._p.nsmap)
    if direct is not None:
        return int(direct.get(qn("w:val"), "9")) + 1
    style = p.style
    seen = set()
    while style is not None and style.style_id not in seen:
        seen.add(style.style_id)
        level = style.element.find("w:pPr/w:outlineLvl", style.element.nsmap)
        if level is not None:
            return int(level.get(qn("w:val"), "9")) + 1
        match = re.match(r"Heading\s*(\d+)$", style.name, re.I)
        if match:
            return int(match.group(1))
        style = style.base_style
    return None


def _recover_styled_chapters(brief: BidBrief, resolve_format: format_source.FormatPath) -> None:
    """用 Word 样式恢复丢失编号的章节，跳过目录行、封面和签章位。"""
    src = resolve_format(brief.invitationId)
    if src is None:
        return
    doc = Document(src)
    toc = set(toc_block_ids(doc))
    keys = {_key(i.title) for i in brief.outlineItems}
    ranked = []
    for p in doc.paragraphs:
        text = p.text.strip()
        if (
            p._p in toc
            or _directory_entry(p._p)
            or not text
            or _cover_signoff(text)
            or is_format_start(text)
            or re.sub(r"\s+", "", text)
            in {"目录", "投标文件", "响应文件", "商务标", "技术标", "封面格式"}
        ):
            continue
        rank = _heading_rank(p)
        if rank is None or rank > 9:
            continue
        item = OutlineItem(
            id="native-chapter-" + str(len(brief.outlineItems) + len(ranked)),
            title=text,
            rawTitle=text,
            kind=classify_kind(text),
        )
        if is_outline_chapter(item):
            ranked.append((rank, item))
    # 已有章节也参与层级计算，否则其新发现的子节会被提升为顶层。
    stack: list[int] = []
    for rank, item in ranked:
        while stack and stack[-1] >= rank:
            stack.pop()
        stack.append(rank)
        if _key(item.title) not in keys:
            item.level = min(4, len(stack))
            item.tocEligible = True
            brief.outlineItems.append(item)
            keys.add(_key(item.title))


def _supplement_outline(brief: BidBrief) -> None:
    """仅补具名表单、明确要求的章节和缺失的技术必需章节。"""
    candidates = [
        (r.targetTitle, r.targetKind)
        for r in brief.bidRequirements
        if r.targetTitle and r.targetKind
    ]
    text = format_source.invitation_text(brief)
    forms = re.findall(r"《([^》]{2,40}(?:声明函|承诺函|承诺书)(?:[（(]货物[)）])?)》", text)
    forms.extend(
        line.strip()
        for line in text.splitlines()
        if re.fullmatch(
            r"[^：:。；;\n]{2,35}(?:声明函|承诺函|承诺书)(?:[（(]货物[)）])?", line.strip()
        )
        and not any(w in line for w in ("提供", "提交", "应当", "必须"))
    )
    candidates.extend((title, classify_kind(title)) for title in forms)
    # 原件可能只含商务表单。先保留技术卷所需的章节，正文仍待起草。
    for kind, title in (("tech_plan", "技术方案"), ("tech_dev", "技术偏离表")):
        if not any(i.kind == kind for i in brief.outlineItems):
            candidates.append((title, kind))
    keys = {_key(i.title) for i in brief.outlineItems}
    ids = {i.id for i in brief.outlineItems}
    for title, kind in candidates:
        named_form = bool(
            re.fullmatch(
                r".{2,35}(?:声明函|承诺函|承诺书)(?:[（(]货物[)）])?",
                title,
            )
        )
        if _key(title) in keys or (not named_form and classify_content(title).role != "chapter"):
            continue
        index = len(brief.outlineItems) + 1
        while f"native-extra-{index}" in ids:
            index += 1
        item = OutlineItem(
            id=f"native-extra-{index}",
            title=title,
            rawTitle=title,
            kind=kind or "commitment_copy",
            source="generate",
        )
        brief.outlineItems.append(item)
        ids.add(item.id)
        keys.add(_key(title))
