"""组卷收尾依次处理正文、同步目录、检查缺项并回填页码。"""

from api.services.tenders.toc_projection import (
    _instruction as _instruction,
)
from api.services.tenders.toc_projection import (
    _regions as _regions,
)
from api.services.tenders.toc_projection import (
    audit as audit,
)
from api.services.tenders.toc_projection import (
    sync,
)


def finalize(
    doc,
    brief,
    fmt=None,
    *,
    facts=None,
    slots=None,
    media=None,
    layout=True,
    preserve_headings=False,
):
    """One final fill/collect/validate/page path for all generation entry points."""
    from api.services.tenders.chapter_render import fill_toc_pages as _fill_toc_pages
    from api.services.tenders.word_cleanup import finalize_body_layout, postprocess_document

    postprocess_document(
        doc,
        brief,
        facts=facts,
        slots=slots,
        media=media,
        layout=False,
        preserve_headings=preserve_headings,
    )
    sync(doc, brief)
    result = getattr(doc.element, "_toc_audit", {})
    notes = [
        f"TOC_MISSING level={issue['level']} title={issue['title']}"
        for issue in result.get("missing", [])
    ]
    notes.extend(
        f"TOC_NUMBERING_GAP reason={issue['reason']} level={issue['level']} title={issue['title']}"
        for issue in result.get("numbering_gaps", [])
    )
    _fill_toc_pages(doc, fmt or brief.documentFormat, subset=True)
    if layout:
        finalize_body_layout(doc, fmt or brief.documentFormat, preserve_headings=preserve_headings)
        notes.extend(getattr(doc.element, "_layout_notes", []))
    return notes
