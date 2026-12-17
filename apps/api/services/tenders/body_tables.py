"""普通正文和技术要点共用的 Markdown 表格解析及 Word 固定宽度表格写入。"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from itertools import chain

from docx.document import Document
from docx.oxml.ns import qn
from docx.section import Section
from docx.shared import Length


def markdown_blocks(body: str) -> Iterator[str | dict]:
    """连续管道行只有第二行是对齐分隔符时才构成表格。其余行交回原文处理。"""
    lines = iter(str(body).splitlines())
    line = next(lines, None)
    while line is not None:
        if not line.lstrip().startswith("|"):
            yield line
            line = next(lines, None)
            continue
        group = []
        while line is not None and line.lstrip().startswith("|"):
            group.append(line)
            line = next(lines, None)
        rows = [
            [
                cell.strip()
                for cell in re.split(r"(?<!\\)\|", row.strip().removeprefix("|").removesuffix("|"))
            ]
            for row in group
        ]
        if len(rows) >= 2 and all(re.fullmatch(r":?-{2,}:?", cell) for cell in rows[1]):
            yield {"columns": rows[0], "rows": rows[2:]}
        else:
            yield from group


def _section_at(doc: Document, cursor) -> Section:
    """Word 把节属性存放在节尾。插入位置之后的第一个分节符决定可用宽度。"""
    if cursor is not None:
        for node in chain((cursor,), cursor.itersiblings()):
            section = node.find("./" + qn("w:pPr") + "/" + qn("w:sectPr"))
            if section is not None:
                return Section(section, doc.part)
    return doc.sections[-1]


def insert_table(
    doc: Document,
    cursor,
    table_data: dict,
    size: Length,
    *,
    clean: Callable[[str], str] | None = None,
):
    """在锚点后插入表格并返回新锚点。短行补空，单元格清洗由调用方决定。"""
    data = [table_data["columns"], *table_data["rows"]]
    count = max(map(len, data))
    if not count:
        return cursor
    layout = _section_at(doc, cursor)
    width = (layout.page_width - layout.left_margin - layout.right_margin) // count
    table = doc.add_table(rows=len(data), cols=count)
    table.style = "Table Grid"
    table.autofit = False
    for column in table.columns:
        column.width = width
    for index, (row, values) in enumerate(zip(table.rows, data, strict=True)):
        for column, cell in enumerate(row.cells):
            cell.width = width
            # 保持旧版管道转义的显示方式。转义竖线不拆列，也不写入最终文本。
            value = (
                str(values[column]).replace(r"\|", "").replace("|", "")
                if column < len(values)
                else ""
            )
            run = cell.paragraphs[0].add_run(clean(value) if clean else value)
            run.font.size = size
            run.bold = index == 0
    if cursor is not None:
        cursor.addnext(table._tbl)
    return table._tbl
