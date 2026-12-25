"""按已确认的章节归属放置附件，核对实际输出。各入口传入同一个块写入器。"""

from __future__ import annotations

import hashlib
import logging
from time import perf_counter

from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from api.services.tenders.directory_guard import directory_blocks
from api.services.tenders.material_ownership import material_files, material_name, plan_materials
from api.services.tenders.section_index import (
    _body_block,
    _heading_text,
    material_output_coverage,
    sections,
)

logger = logging.getLogger("api.services.tenders.section_materials")


def resolve_material_anchor(doc, plan):
    """Refresh only physical boundaries; ownership decisions never change here."""
    body = doc.element.body

    def live(node):
        block = _body_block(node) if node is not None else None
        return block if block is not None and block.getparent() is body else None

    original = live(plan.get("anchor"))
    anchor = original
    if anchor is None:
        anchor = live(plan.get("source"))
    head = live(plan.get("head"))
    if head is None:
        head = next((node for node in body if _heading_text(node) == plan.get("chapter")), None)
    if anchor is None:
        anchor = head
    if anchor is None:
        anchor = next(
            (live(node) for node in reversed(plan.get("blocks", [])) if live(node) is not None),
            None,
        )
    if anchor is None:
        if directory_blocks(doc):
            raise ValueError("指定正文章节已失效，禁止在目录或文末建立替代插入点")
        anchor = doc.add_paragraph()._p
    if live(anchor) is None:
        raise ValueError("Unable to relocate material boundary")
    # Synthetic sections have no source attachment blocks. Give every material
    # its own disposable boundary, so replacing one frame cannot invalidate peers.
    if plan.get("fallback"):
        marker = OxmlElement("w:p")
        anchor.addnext(marker)
        anchor = marker
    logger.info(
        "material anchor key=%s chapter=%s anchor_live=%s relocated=%s",
        plan["slot"].key,
        plan.get("chapter", ""),
        original is not None,
        original is None or plan.get("fallback", False),
    )
    return anchor


def _clean_stale_results(doc):
    """保留原件，只清除失效书签和同一资料的旧空框。"""
    # Historical markers are never completion evidence. Only remove metadata,
    # retaining all source runs, tables and text.
    stale = []
    results = {}
    for mark in doc.element.body.iter(qn("w:bookmarkStart")):
        if mark.get(qn("w:name"), "").startswith(("supplement_", "renderedkey_")):
            stale.append(mark)
        name = mark.get(qn("w:name"), "")
        if name.startswith("result_") and name.endswith(("_img", "_box")):
            if name.endswith("_img") and not list(mark.getparent().iter(qn("w:drawing"))):
                stale.append(mark)
                continue
            results.setdefault(name.rsplit("_", 1)[0], []).append(mark)
    for marks in results.values():
        if len(marks) > 1:
            winner = next(
                (
                    m
                    for m in marks
                    if m.get(qn("w:name")).endswith("_img")
                    and list(m.getparent().iter(qn("w:drawing")))
                ),
                marks[0],
            )
            for mark in marks:
                if mark is winner:
                    continue
                host = mark.getparent()
                if (
                    host is not winner.getparent()
                    and host.tag == qn("w:p")
                    and host.find("w:pPr/w:pBdr", host.nsmap) is not None
                ):
                    host.getparent().remove(host)
                else:
                    stale.append(mark)
    stale_ids = {mark.get(qn("w:id")) for mark in stale}
    for mark in [
        *stale,
        *[m for m in doc.element.body.iter(qn("w:bookmarkEnd")) if m.get(qn("w:id")) in stale_ids],
    ]:
        mark.getparent().remove(mark)


def _write_plans(doc, plans, media, notes, resolve_anchor, insert_material):
    """按原始位置倒序插入，避免靠前的新增节点改变后面的锚点。"""
    handled = set()
    # Every owned key enters pending once, including a title-only section.
    positions = {node: i for i, node in enumerate(doc.element.body)}
    pending = sorted(plans.items(), key=lambda row: positions.get(row[1]["source"], 0))
    existing = {m.get(qn("w:name")) for m in doc.element.body.iter(qn("w:bookmarkStart"))}
    for key, plan in reversed(pending):
        token = "result_" + hashlib.sha256(key.encode()).hexdigest()[:20]
        if token + "_img" in existing:
            handled.add(key)
            continue
        slot = plan["slot"]
        files = material_files(slot, media)
        if token + "_box" in existing:
            if not files:
                # 模板清理可能移除原来的补充章节标题。将原占位移回新建的归属章。
                if plan["fallback"]:
                    mark = next(m for m in doc.element.body.iter(qn("w:bookmarkStart"))
                                if m.get(qn("w:name")) == token + "_box")
                    host = mark.getparent()
                    head = plan["head"]
                    if (host in positions and head in positions
                            and positions[host] < positions[head]
                            and host.find("w:pPr/w:pBdr", host.nsmap) is not None
                            and next(host.iter(qn("w:drawing")), None) is None):
                        head.addnext(host)
                handled.add(key)
                continue
            for mark in list(doc.element.body.iter(qn("w:bookmarkStart"))):
                if mark.get(qn("w:name")) == token + "_box":
                    host = mark.getparent()
                    if host.find("w:pPr/w:pBdr", host.nsmap) is not None:
                        host.getparent().remove(host)
            existing.discard(token + "_box")
        wording = "对应 " + plan["label"] + "；所需材料：" + material_name(slot.title)
        try:
            anchor = resolve_anchor(doc, plan)
            pasted = insert_material(doc, anchor, slot, files, wording=wording)
        except Exception as exc:
            notes.append("警告：" + slot.title + " 渲染异常，尝试文字占位：" + type(exc).__name__)
            logger.warning(
                "material render failed key=%s chapter=%s", key, plan["chapter"], exc_info=True
            )
            try:
                anchor = resolve_anchor(doc, plan)
                pasted = insert_material(doc, anchor, slot, [], wording=wording)
            except Exception as fallback_exc:
                notes.append(
                    "警告：" + slot.title + " 占位渲染失败，已跳过：" + type(fallback_exc).__name__
                )
                logger.warning(
                    "material placeholder skipped key=%s chapter=%s",
                    key,
                    plan["chapter"],
                    exc_info=True,
                )
                continue
        handled.add(key)
        existing.add(token + ("_img" if pasted else "_box"))
        logger.info(
            "material result key=%s kind=%s files=%s chapter=%s",
            key,
            "img" if pasted else "box",
            len(files),
            plan["chapter"],
        )

    return handled


def place_materials(
    doc,
    slots,
    media,
    excluded,
    *,
    insert_material,
    auth_enabled=None,
    outcomes=None,
    read_sections=sections,
    resolve_anchor=resolve_material_anchor,
):
    """重新核对物理结果。历史已处理标记不能替代本卷的图片或占位框。"""
    started = perf_counter()
    notes = []
    _clean_stale_results(doc)
    protected = directory_blocks(doc)
    scopes = read_sections(doc, set(excluded) | protected)
    plans, media, aliases = plan_materials(
        doc, slots, media, scopes, protected, auth_enabled, notes
    )
    planned = perf_counter()
    handled = _write_plans(doc, plans, media, notes, resolve_anchor, insert_material)
    rendered = perf_counter()
    report = material_output_coverage(doc, plans)
    if outcomes is not None:
        for row in report["rows"]:
            if row["count"] == row["occurrences"] == 1:
                outcomes[row["key"]] = "pasted" if row["img"] else "placeholder"
        for old, new in aliases.items():
            if new in outcomes:
                outcomes[old] = outcomes[new]
    for row in report["rows"]:
        if row["count"] != 1 or row["occurrences"] != 1:
            notes.append(
                "警告：资料落位异常 key="
                + row["key"]
                + " count="
                + str(row["count"])
                + " occurrences="
                + str(row["occurrences"])
            )
    fallback_count = sum(p["fallback"] for p in plans.values())
    ratio = fallback_count / len(plans) if plans else 0
    if ratio >= 0.05:
        notes.append(
            f"警告：资料归属兜底 {fallback_count}/{len(plans)}（{ratio:.1%}），请核对章节识别"
        )
    notes.append(
        f"资料落位核对：{report['expected']} 项，输出 {report['outputs']} 项，"
        f"未满足 {report['unmet']}"
    )
    logger.info(
        "material phases demands=%s pending=%s img=%s box=%s fallback=%s "
        "fallback_ratio=%.4f plan_seconds=%.4f render_seconds=%.4f "
        "coverage_seconds=%.4f total_seconds=%.4f",
        len(plans),
        len(plans),
        sum(r["img"] for r in report["rows"]),
        sum(r["box"] for r in report["rows"]),
        fallback_count,
        ratio,
        planned - started,
        rendered - planned,
        perf_counter() - rendered,
        perf_counter() - started,
    )
    handled.update(old for old, new in aliases.items() if new in handled)
    return notes, handled
