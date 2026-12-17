"""原始 Word 章节目录与只读切片，独立于脱敏检索索引。"""

from io import BytesIO

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from api.services.tenders import record_access
from api.services.tenders.history_source import (
    chapter_ranges,
    source_files,
)
from api.services.tenders.history_source import (
    source_chapters as source_chapters,
)
from api.services.tenders.record_policy import assert_owner_or_admin
from api.services.tenders.volume_rules import slot_volume
from common.errors import AppError, ErrorCode


async def preview_chapter(db, record_id: str, title: str, volume: str, key: str, *, user, admin):
    row = await record_access.get_record_row(db, record_id)
    assert_owner_or_admin(row, user, admin=admin)

    for vol, path in source_files(row):
        doc = Document(str(path))
        for heading, start, end in chapter_ranges(doc):
            if (
                volume
                and (vol or slot_volume("", heading)) != volume
                or key
                and key != str(start)
                or not key
                and heading != title
                and heading[:40] != title
            ):
                continue
            kids = list(doc.element.body)
            # 原包上删减正文，保留样式、编号、图片、关系及所属章节页面设置。
            section = None
            for el in kids[start:]:
                nested = el if el.tag == qn("w:sectPr") else el.find(".//" + qn("w:sectPr"))
                if nested is not None:
                    section = nested
                    break
            if section is not None:
                from copy import deepcopy

                section = deepcopy(section)
            for i, el in enumerate(kids):
                if not start <= i < end or el.tag == qn("w:sectPr"):
                    doc.element.body.remove(el)
            if section is not None:
                doc.element.body.append(section)
            settings = doc.settings.element
            for old in list(settings.findall(qn("w:documentProtection"))):
                settings.remove(old)
            protection = OxmlElement("w:documentProtection")
            protection.set(qn("w:edit"), "readOnly")
            protection.set(qn("w:enforcement"), "1")
            settings.append(protection)
            data = BytesIO()
            doc.save(data)
            return data.getvalue()
    raise AppError(
        ErrorCode.NOT_FOUND,
        "原始 Word 或章节不存在，请重新上传历史标书",
        status_code=404,
    )
