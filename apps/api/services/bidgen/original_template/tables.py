"""Physical grid coordinates, including Word and WPS representations of one shape."""
from dataclasses import dataclass
from docx.oxml.ns import qn

MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"


def text(node):
    return "".join(t.text or "" for t in node.iter(qn("w:t"))).strip()


@dataclass
class Cell:
    node: object
    col: int
    width: int
    merge: str
    value: str


@dataclass
class Grid:
    rows: list
    copies: list
    block: int
    boxed: bool

    def summary(self):
        return dict(block=self.block, boxed=self.boxed, branches=len(self.copies),
                    rows=len(self.rows), columns=max((c.col+c.width-1 for r in self.rows for c in r), default=0),
                    merged=sum(c.width > 1 or bool(c.merge) for r in self.rows for c in r))


def _grid(table):
    rows = []
    for row in table.findall(qn("w:tr")):
        before = row.find("w:trPr/w:gridBefore", row.nsmap)
        col = 1 + (int(before.get(qn("w:val"))) if before is not None else 0)
        cells = []
        for cell in row.findall(qn("w:tc")):
            span = cell.find("w:tcPr/w:gridSpan", cell.nsmap)
            width = int(span.get(qn("w:val"))) if span is not None else 1
            vertical = cell.find("w:tcPr/w:vMerge", cell.nsmap)
            merge = vertical.get(qn("w:val"), "continue") if vertical is not None else ""
            cells.append(Cell(cell, col, width, merge, text(cell)))
            col += width
        rows.append(cells)
    if not rows:
        raise ValueError("表格没有直接可读的行，请核对控件与嵌套结构")
    return rows


def signature(rows, content=False):
    return [[(c.col, c.width, c.merge, c.value if content else "") for c in row] for row in rows]


def tables(body):
    result = []
    for block, node in enumerate(body, 1):
        for table in node.iter(qn("w:tbl")):
            if next(table.iterancestors(qn("w:tbl")), None) is not None:
                raise ValueError(f"第{block}块含表中表，请单独核对嵌套原表")
            alternate = next(table.iterancestors(MC+"AlternateContent"), None)
            boxed = next(table.iterancestors(qn("w:txbxContent")), None) is not None
            rows = _grid(table)
            copies = [rows]
            if alternate is not None:
                branches = [list(n.iter(qn("w:tbl"))) for n in alternate
                            if n.tag in (MC+"Choice", MC+"Fallback")]
                if not branches or any(len(branch) != len(branches[0]) for branch in branches):
                    raise ValueError(f"第{block}块兼容分支的表格数量不一致，请核对原件")
                if table not in branches[0]:
                    continue
                index = branches[0].index(table)
                for branch in branches[1:]:
                    other = _grid(branch[index])
                    if signature(other, True) != signature(rows, True):
                        raise ValueError(f"第{block}块兼容分支的表格文字或合并关系不一致，请核对原件")
                    copies.append(other)
            result.append(Grid(rows, copies, block, boxed))
    return result
