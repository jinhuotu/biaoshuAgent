"""按组卷计划依次写入章节和附件，记录本卷已经使用的资料。"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from docx import Document
from docx.document import Document as WordDocument
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from api.services.tenders.assembly_plan import (
    FORM_LAYOUT_KINDS,
    Action,
    AssemblyInputs,
    Chapter,
    filled_copy_body,
    is_business_response,
    iter_chapters,
    subset_outline,
)
from api.services.tenders.body_render import _write_body
from api.services.tenders.business_draft_policy import business_draft_body
from api.services.tenders.chapter_render import (
    _add_next_section,
    _anchor_section,
    _chapter_break,
    _p_has_drawing,
    _write_cover,
    _write_heading,
    _write_toc,
    fill_toc_pages,
)
from api.services.tenders.copied_forms import _visible_text_len, _write_copied_form
from api.services.tenders.format_rules import (
    apply_footer_page_number,
    format_brief_notes,
    peel_toc_lead,
    section_page_flags,
)
from api.services.tenders.modules import render_module
from api.services.tenders.money import rmb_pair
from api.services.tenders.outline import (
    bid_is_works,
    compact_title,
    looks_like_form_template,
    renumber_outline,
)
from api.services.tenders.placeholders import (
    _insert_slot_media,
    attach_media_at_anchor,
    draw_placeholder_box,
    drop_trailing_orphan_images,
    find_material_anchor,
)
from api.services.tenders.schema import DocumentFormat, OutlineItem, PlaceholderItem
from api.services.tenders.title_cleanup import display_title as _display_title
from api.services.tenders.word_bookmarks import (
    _ensure_header,
    _p_sectpr,
    _paragraph_has_page_break,
    _sect_starts_new_page,
    _set_bookmark_outline,
    _subset_bookmarks,
)
from api.services.tenders.word_cleanup import (
    clean_visible_prompts,
    normalize_signoff_block,
    normalize_table_layout,
)
from api.services.tenders.word_fields import normalize_document_colors

logger = logging.getLogger("api.tenders.assemble")


def _save_outline(doc: WordDocument, dest: Path) -> None:
    from api.services.tenders.section_materials import validate_material_uniqueness

    validate_material_uniqueness(doc)
    clean_visible_prompts(doc)
    normalize_signoff_block(doc.paragraphs)
    normalize_table_layout(doc)
    normalize_document_colors(doc)
    doc.save(str(dest))


@dataclass(slots=True)
class _OutlineWriter:
    """单次组卷的文档与统计。书签和附件使用记录只在本卷内共享。"""

    doc: WordDocument
    fmt: DocumentFormat
    inputs: AssemblyInputs
    warnings: list[str]
    attach_qualification: Callable[..., list[str]]
    inlined: set[str] = field(default_factory=set)
    title_only: list[str] = field(default_factory=list)
    copied: int = 0
    generated: int = 0
    qualification_tried: bool = False

    def write(self, items: list[OutlineItem]) -> None:
        from api.services.tenders.pdf_format import (
            append_elements,
            fill_pasted_format,
            format_layout,
        )

        doc, fmt, inputs = self.doc, self.fmt, self.inputs
        brief, vol = inputs.brief, inputs.volume
        cover, body, pasted_note = [], [], ""
        if inputs.verbatim:
            cover, body, pasted_note = format_layout(brief.invitationId, volume=vol)
            if vol != "technical" and not inputs.native:
                items = renumber_outline(items)
                if body:
                    _renumber_format_elements(doc, body, items)
        if cover:
            append_elements(doc, cover)
        else:
            _write_cover(doc, brief, fmt, volume=vol)
        _add_next_section(doc, fmt)
        if inputs.subset:
            items = subset_outline(items, vol)
        # 目录、正文与最终层级必须共用同一批书签，不能按过滤后的正文重新编号。
        bookmarks = _subset_bookmarks(doc, items)
        _write_toc(doc, items, brief, fmt, bookmarks, subset=inputs.subset)
        body_section = 1
        if fmt.pageNumberStart == "body":
            _add_next_section(doc, fmt)
            body_section = 2

        works = bid_is_works(brief)
        if body:
            append_elements(doc, body)
        if cover or body:
            fill_pasted_format(doc, brief, media=inputs.media)
        if pasted_note:
            # 已粘贴原版正文时，只补附件和页码，不能再写一次大纲。
            self.warnings.append(pasted_note)
        else:
            for chapter in iter_chapters(inputs, items):
                self._write_chapter(chapter, bookmarks[chapter.index], works)

        self._summarize()
        self._append_remaining_materials()
        self._finish_pages(items, bookmarks, body_section)

    def _write_chapter(self, chapter: Chapter, bookmark: str, works: bool) -> None:
        item = chapter.item
        if chapter.action is Action.GROUP:
            if chapter.index:
                _chapter_break(self.doc)
            _write_heading(self.doc, item.title, self.fmt, bookmark)
            return
        if chapter.index or self.fmt.pageNumberStart != "body":
            _chapter_break(self.doc)
        if chapter.action in {Action.DECLARATION, Action.EMPTY_QUOTE}:
            self._write_pending(chapter, bookmark)
            return

        # 在下一节分页前完成当前节的锚点修复，表格开头和最后一节也走同一条路径。
        mark = _body_mark(self.doc) if self.inputs.subset else None
        self._write_content(chapter, bookmark, works)
        if mark is not None:
            _anchor_section(self.doc, mark, _display_title(item), bookmark, self.fmt, subset=True)

    def _write_pending(self, chapter: Chapter, bookmark: str) -> None:
        """需求模式下没有确认的事实或报价行时只提供空表和签字位置。"""
        doc, fmt, brief = self.doc, self.fmt, self.inputs.brief
        item = chapter.item
        _write_heading(doc, _display_title(item), fmt, bookmark)
        if chapter.action is Action.DECLARATION:
            _write_body(
                doc,
                item.draftBody.strip()
                or f"【待补充】请依据本项目招标要求填写并核实「{item.title}」的响应事实。",
                fmt,
            )
            _write_body(doc, "投标人（盖章）：\n法定代表人或委托代理人（签字）：\n日期：", fmt)
            if not item.draftBody.strip():
                self.warnings.append(f"【待补充】{item.title}尚无经确认的声明/响应正文")
            return
        _write_body(
            doc,
            f"投标总价：{rmb_pair(brief.bidPriceYuan) if brief.bidPriceYuan else '【待补充】'}",
            fmt,
        )
        _write_body(doc, "【待补充】分项报价清单，须与投标总价一致。", fmt)
        table = doc.add_table(rows=2, cols=5)
        for cell, title in zip(
            table.rows[0].cells, ("名称", "规格", "数量", "单价", "金额"), strict=True
        ):
            cell.text = title
        for cell in table.rows[1].cells:
            cell.text = "【待补充】"

    def _write_content(self, chapter: Chapter, bookmark: str, works: bool) -> None:
        item, action = chapter.item, chapter.action
        inputs = self.inputs
        brief = inputs.brief
        if action is Action.COPY:
            filled = filled_copy_body(chapter, brief, works=works, verbatim=inputs.verbatim)
            if filled:
                self._write_copy(chapter, bookmark, filled)
                self.copied += 1
                return
            action = Action.TITLE

        _write_heading(self.doc, _display_title(item), self.fmt, bookmark)
        if action is Action.QUALIFICATION:
            self._attach_qualification(item)
        elif action is Action.SCAN:
            self._write_scan(item)
        elif action is Action.BUSINESS_DRAFT:
            _write_body(self.doc, business_draft_body(item), self.fmt)
            self.generated += 1
        elif action is Action.TECHNICAL_DRAFT:
            _write_body(self.doc, item.draftBody, self.fmt)
            self.generated += 1
        elif action is Action.MODULE:
            if inputs.verbatim and chapter.kind in {"performance", "company"}:
                self._write_request(item)
            self._add_notes(
                render_module(
                    self.doc,
                    brief,
                    item,
                    media=inputs.media,
                    inlined=self.inlined,
                )
            )
            self.generated += 1
        else:
            self._write_title_only(chapter)

    def _write_request(self, item: OutlineItem) -> None:
        req = (item.body or "").strip()
        if req and not looks_like_form_template(req) and not _blurb_is_catalog(req):
            _write_body(self.doc, req, self.fmt)

    def _write_scan(self, item: OutlineItem) -> None:
        self._write_request(item)
        if _try_write_scan_media(self.doc, item, self.inputs.media, slots=self.inputs.slots):
            return
        if self.inputs.brief.requirementsDriven:
            self.warnings.append(f"【待补充】{item.title}证明材料未匹配，已保留粘贴位置")
        draw_placeholder_box(
            self.doc,
            PlaceholderItem(
                key=_slot_key_for_item(item) or item.id or "scan",
                title=_display_title(item),
                hint="装订时附原件",
            ),
        )

    def _attach_qualification(self, item: OutlineItem) -> None:
        notes = self.attach_qualification(
            self.doc,
            self.inputs.qualification_pdf,
            title=False,
            leading_break=False,
        )
        self._add_notes(notes)
        if not any("已插入资质文件" in n for n in notes):
            draw_placeholder_box(
                self.doc,
                PlaceholderItem(
                    key=item.id or "scan",
                    title=item.title,
                    hint="装订时附原件",
                ),
            )
        self.qualification_tried = True

    def _write_copy(self, chapter: Chapter, bookmark: str, filled: str) -> None:
        """格式稿写入的可见文本不足 20 字时，保留原有的标题加正文回退路径。"""
        doc, fmt, inputs = self.doc, self.fmt, self.inputs
        brief, item, kind = inputs.brief, chapter.item, chapter.kind
        title = _display_title(item)
        form_start = None
        if inputs.verbatim or kind in FORM_LAYOUT_KINDS or looks_like_form_template(filled):
            before = _visible_text_len(doc)
            mark = _body_mark(doc)
            start = len(doc.paragraphs)
            _write_copied_form(
                doc,
                filled,
                fmt,
                bid_date=brief.bidDate,
                title=item.title,
                brief=brief,
                keep_contact=inputs.verbatim,
            )
            if _visible_text_len(doc) - before >= 20:
                _anchor_section(doc, mark, title, bookmark, fmt, subset=inputs.subset)
                form_start = start

        body_start = None
        if form_start is None:
            body_start = _body_mark(doc)
            _write_heading(doc, title, fmt, bookmark)
            _write_body(doc, filled, fmt)
        if brief.autoDraftBizResp and (item.draftBody or "").strip() and is_business_response(item):
            _write_body(doc, business_draft_body(item), fmt)
        if body_start is not None:
            _anchor_section(doc, body_start, title, bookmark, fmt, subset=inputs.subset)
        elif form_start is not None and kind == "auth":
            self.warnings.extend(
                _inline_copied_id(
                    doc,
                    start=form_start,
                    key="id_agent",
                    media=inputs.media,
                    inlined=self.inlined,
                    has_agent=bool(brief.authEnabled),
                )
            )

    def _write_title_only(self, chapter: Chapter) -> None:
        item = chapter.item
        self.title_only.append(item.title)
        if chapter.kind == "commitment_copy":
            if not _try_write_scan_media(
                self.doc, item, self.inputs.media, slots=self.inputs.slots
            ):
                draw_placeholder_box(
                    self.doc,
                    PlaceholderItem(
                        key=_slot_key_for_item(item) or item.id or "commit",
                        title=item.title,
                        hint="按邀请书本页填写后装订",
                    ),
                )
            self.warnings.append(f"「{item.title}」未抽到招标书原文，已留标题和粘贴框")
        else:
            self.warnings.append(f"「{item.title}」招标书格式章未提供本页空白稿，仅保留标题")

    def _add_notes(self, notes: list[str]) -> None:
        for note in notes:
            if note not in self.warnings:
                self.warnings.append(note)

    def _summarize(self) -> None:
        if self.generated:
            self.warnings.append(f"已按组卷大纲用模块填写 {self.generated} 节")
        if self.copied:
            self.warnings.append(
                f"已按组卷大纲复制 {self.copied} 节招标书原文并保留格式，仅填入单位、项目和日期"
            )
        if self.title_only:
            self.warnings.append("仅保留标题、未复制到正文：" + "、".join(self.title_only[:12]))
        self.warnings.extend(format_brief_notes(self.fmt))
        if self.fmt.coverNeedSeal:
            self.warnings.append("招标书要求封面加盖公章，请在打印后于封面预留处盖章")

    def _append_remaining_materials(self) -> None:
        from api.services.tenders.placeholders import place_unmatched_slots

        inputs = self.inputs
        brief = inputs.brief
        if (
            brief.attachQualifications
            and not self.qualification_tried
            and inputs.volume != "technical"
        ):
            self._add_notes(self.attach_qualification(self.doc, inputs.qualification_pdf))

        self._add_notes(
            place_unmatched_slots(
                self.doc,
                slots=inputs.slots,
                media=inputs.media,
                required_keys=brief.requiredSlotKeys,
                volume=inputs.volume,
                skip_keys=self.inlined,
                requirements=list(brief.bidRequirements or []),
            )
        )

    def _finish_pages(
        self,
        items: list[OutlineItem],
        bookmarks: list[str],
        body_section_index: int,
    ) -> None:
        doc, fmt, inputs = self.doc, self.fmt, self.inputs
        brief = inputs.brief
        for index, section in enumerate(doc.sections):
            numbered, restart = section_page_flags(index, fmt, body_section=body_section_index)
            _ensure_header(section, brief.projectName, cover=index == 0)
            apply_footer_page_number(section, fmt, numbered=numbered, restart=restart)

        if brief.materialDemands:
            from api.services.tenders.material_intents import enforce_material_outcomes

            self.warnings.extend(
                enforce_material_outcomes(
                    doc,
                    brief,
                    media=inputs.media,
                    slots=inputs.slots,
                    volume=inputs.volume or "business",
                )
            )
        _collapse_extra_page_breaks(doc)
        _set_bookmark_outline(
            doc, {bm: item.level for bm, item in zip(bookmarks, items, strict=True)}
        )
        fill_toc_pages(doc, fmt, subset=inputs.subset)


_SCAN_SLOT = (
    ("bond", ("保证金", "保函")),
    ("license", ("营业执照",)),
    ("bank_permit", ("开户许可", "开户许可证", "基本户")),
    ("iso", ("资质证书", "资质证明", "企业资质", "体系认证", "ISO")),
    ("finance", ("财务", "审计", "完税")),
    ("perf", ("业绩", "合同及发票")),
    ("commitment", ("无违法", "无行贿", "承诺函", "承诺书")),
    ("credit", ("信用", "失信")),
    ("product", ("检测报告", "3C", "型式试验")),
)


def _slot_key_for_item(item: OutlineItem) -> str:
    n = compact_title(item.title)
    for key, marks in _SCAN_SLOT:
        if any(m in n for m in marks):
            return key
    return ""


def _alive_scan_files(raw) -> list[Path]:
    out: list[Path] = []
    for p in raw or []:
        path = p if isinstance(p, Path) else Path(str(p))
        try:
            if path.is_file():
                out.append(path)
        except OSError:
            continue
    return out


def _media_keys_for_item(item: OutlineItem, slots: list | None = None) -> list[str]:
    """只认本项槽位 key，禁止用信用中国顶承诺函、用身份证顶审计报告。"""
    from api.services.tenders.match import _kind_hits, scan_slot_key

    keys: list[str] = []
    mapped = scan_slot_key(item.title or "", list(slots or []))
    kind = _slot_key_for_item(item)
    for key in (mapped, kind):
        if key and key not in keys:
            keys.append(key)
    hits = _kind_hits(item.title or "")
    for slot in slots or []:
        key = (getattr(slot, "key", None) or "").strip()
        if not key or key in keys:
            continue
        if kind and key == kind:
            keys.append(key)
            continue
        # 仅当标题命中同一强类型时复用自定义 key（如 m_finance），弱标签相交不算
        title = getattr(slot, "title", None) or ""
        slot_hits = _kind_hits(title)
        if hits and slot_hits and hits == slot_hits:
            keys.append(key)
    return keys


def _blurb_is_catalog(text: str) -> bool:
    """正文里粘进来的下一条目录，不是本节说明。"""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if len(lines) < 2:
        return False
    hit = 0
    for ln in lines:
        if re.match(r"^[A-Ha-h一二三四五六七八九十][.．、]", ln):
            hit += 1
    return hit >= 2


def _try_write_scan_media(
    doc: Document, item: OutlineItem, media: dict | None, slots: list | None = None
) -> bool:
    files: list[Path] = []
    if isinstance(media, dict):
        for key in _media_keys_for_item(item, slots):
            files = _alive_scan_files(media.get(key))
            if files:
                break
        if not files:
            files = _alive_scan_files(media.get(item.id))
    if not files:
        return False
    n = _insert_slot_media(doc, files[:4], max_pages=2)
    return n > 0


def _p_plain(el) -> str:
    return "".join(node.text or "" for node in el.iter(qn("w:t"))).replace("\u200b", "").strip()


def _is_blank_para(el) -> bool:
    return el.tag == qn("w:p") and not _p_plain(el) and not _p_has_drawing(el)


def _is_empty_break_para(el) -> bool:
    return _is_blank_para(el) and _paragraph_has_page_break(el)


def _strip_page_br(el) -> None:
    for run in list(el.iter(qn("w:r"))):
        for br in list(run.findall(qn("w:br"))):
            if br.get(qn("w:type")) == "page":
                run.remove(br)


def _set_el_page_break_before(el, on: bool = True) -> None:
    p_pr = el.find(qn("w:pPr"))
    if p_pr is None:
        p_pr = OxmlElement("w:pPr")
        el.insert(0, p_pr)
    for old in list(p_pr.findall(qn("w:pageBreakBefore"))):
        p_pr.remove(old)
    if on:
        node = OxmlElement("w:pageBreakBefore")
        node.set(qn("w:val"), "true")
        p_pr.append(node)


def _collapse_extra_page_breaks(doc: Document) -> None:
    """空段里的 w:br page 在预览里会单独占一页只剩页眉；改挂到下一节有内容的段落上。"""
    body = doc.element.body
    guard = 0
    while guard < 80:
        guard += 1
        target = None
        for child in list(body):
            if child.tag == qn("w:sectPr"):
                continue
            if _is_empty_break_para(child):
                target = child
                break
        if target is None:
            break
        nxt = target.getnext()
        while nxt is not None and nxt.tag == qn("w:p") and _is_blank_para(nxt):
            dead = nxt
            nxt = nxt.getnext()
            try:
                body.remove(dead)
            except ValueError:
                break
        if nxt is not None and nxt.tag == qn("w:p") and not _is_blank_para(nxt):
            _set_el_page_break_before(nxt, True)
            try:
                body.remove(target)
            except ValueError:
                break
            continue
        if nxt is not None and nxt.tag == qn("w:tbl"):
            _strip_page_br(target)
            _set_el_page_break_before(target, True)
            continue
        try:
            body.remove(target)
        except ValueError:
            break

    prev_new_page = False
    for child in list(body):
        if child.tag == qn("w:sectPr"):
            prev_new_page = False
            continue
        if child.tag == qn("w:tbl"):
            prev_new_page = False
            continue
        if child.tag != qn("w:p"):
            continue
        p_pr = child.find(qn("w:pPr"))
        has_before = p_pr is not None and p_pr.find(qn("w:pageBreakBefore")) is not None
        sect = _p_sectpr(child)
        if has_before and prev_new_page:
            _set_el_page_break_before(child, False)
            has_before = False
        if _p_plain(child) or _p_has_drawing(child):
            prev_new_page = bool(has_before or (sect is not None and _sect_starts_new_page(sect)))
        elif _paragraph_has_page_break(child) or has_before:
            prev_new_page = True


def _body_mark(doc: Document) -> int:
    return sum(1 for c in doc.element.body if c.tag != qn("w:sectPr"))


def _renumber_format_elements(doc: Document, elements: list, items: list[OutlineItem]) -> int:
    """Apply the canonical outline sequence to copied format headings."""
    from docx.text.paragraph import Paragraph

    by_key: dict[str, list[OutlineItem]] = {}
    for item in items:
        key = compact_title(peel_toc_lead(item.title))
        if key:
            by_key.setdefault(key, []).append(item)
        raw_key = compact_title(peel_toc_lead(item.rawTitle))
        if raw_key and raw_key != key:
            by_key.setdefault(raw_key, []).append(item)
    changed = 0
    for element in elements:
        if element.tag != qn("w:p"):
            continue
        para = Paragraph(element, doc)
        text = (para.text or "").strip()
        if not text or "\t" in text or len(text) > 70:
            continue
        key = compact_title(peel_toc_lead(text))
        candidates = by_key.get(key) or []
        if not candidates:
            continue
        item = candidates.pop(0)
        shown = _display_title(item)
        if text != shown:
            runs = para.runs
            if runs:
                runs[0].text = shown
                for run in runs[1:]:
                    run.text = ""
            else:
                para.add_run(shown)
            changed += 1
        level = 2 if int(getattr(item, "level", 1) or 1) > 1 else 1
        try:
            para.style = f"Heading {level}"
        except KeyError:
            pass
    return changed


def _inline_copied_id(
    doc: Document,
    *,
    start: int,
    key: str,
    media: dict | None,
    inlined: set[str],
    has_agent: bool,
) -> list[str]:
    if key == "id_agent" and not has_agent:
        return []
    anchor = find_material_anchor(doc, key)
    if anchor is None:
        return [f"资料「{key}」未找到落位锚点，已保留占位框，请人工粘贴"]
    n = attach_media_at_anchor(doc, anchor[0], list((media or {}).get(key) or []), key=key)
    logger.info("material anchor key=%s rule=%s inserted=%s", key, anchor[1], n)
    if not n:
        return [f"资料「{key}」未能插入，已保留占位框，请人工粘贴"]
    inlined.add(key)
    drop_trailing_orphan_images(doc, {key})
    return []
