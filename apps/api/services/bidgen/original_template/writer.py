"""Only edit the approved runs, never replace a paragraph or a table."""
import re
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

from api.services.tenders.money import rmb_pair, rmb_uppercase
from .fields import lookup
from .tables import tables, text


def _put(p, value):
    runs = p.findall(qn("w:r"))
    run = runs[0] if runs else OxmlElement("w:r")
    if not runs:
        p.append(run)
    node = OxmlElement("w:t")
    node.text = value
    node.set(qn("xml:space"), "preserve")
    run.append(node)


def _replace(p, start, end, value):
    """Offsets measured in direct run text, excluding any nested shape's text."""
    pos = 0
    inserted = False
    for r in p.findall(qn("w:r")):
        for t in list(r):
            if t.tag not in (qn("w:t"), qn("w:tab"), qn("w:br"), qn("w:cr")):
                continue
            old = (t.text or "") if t.tag == qn("w:t") else "\t"
            left = pos
            pos += len(old)
            if left >= end or pos <= start:
                continue
            part = old[:max(0, start-left)] + ("" if inserted else value) + old[max(0, end-left):]
            if t.tag != qn("w:t"):
                new = OxmlElement("w:t")
                r.replace(t, new)
                t = new
            t.text = part
            t.set(qn("xml:space"), "preserve")
            inserted = True
    if not inserted:
        raise ValueError("原文填报位置改变，请重新核对")


def _write_cell(cell, field):
    value, kind = field["value"], field["kind"]
    ps = cell.findall(qn("w:p"))
    if not ps:
        raise ValueError("未找到原表段落")
    if kind == "money":
        if len(ps) == 1:
            line = Paragraph(ps[0], None).text
            match = re.search("小写[:：]", line)
            if not match:
                raise ValueError("金额栏缺少小写标签")
            _replace(ps[0], match.start(), match.end(), rmb_uppercase(value) + "  " + match[0] + value)
            return
        if len(ps) != 2 or [text(p).rstrip("：:") for p in ps] != ["大写", "小写"]:
            raise ValueError("金额栏非独立大小写两行，请核对原表")
        _put(ps[0], rmb_uppercase(value))
        _put(ps[1], value)
    elif kind == "grade":
        _replace(ps[0], 0, 1, value.rstrip("级")+"级")
    elif kind == "school":
        parts = value.split("|")
        if len(parts) != 3 or not all(p.strip() for p in parts):
            raise ValueError("毕业学校请按 年份|学校|专业 填写")
        _replace(ps[0], 0, len(text(ps[0])), f"{parts[0]}年毕业于{parts[1]}学校{parts[2]}专业")
    elif kind in ("append", "inside"):
        empty = next((p for p in ps if not text(p)), None)
        _put(empty if empty is not None else ps[-1], " " + value)
    elif text(cell):
        p = next(p for p in ps if text(p))
        _replace(p, 0, len(Paragraph(p, None).text), value)
    else:
        _put(ps[0], value)


def apply_plans(doc, plans):
    grids = tables(doc.element.body)
    for plan in plans:
        if plan["index"] < 0:
            for f in reversed(plan["fields"]):
                if not f["value"]:
                    continue
                p = doc.element.body[f["row"]-1]
                value = f["value"]
                if f["kind"] == "date":
                    y, m, d = value.split("-")
                    value = f"{y}年{m}月{d}日"
                if f["kind"] == "pair":
                    value = rmb_pair(value)
                if f["kind"] == "tab":
                    value += "\t"
                _replace(p, f["start"], f["end"], value)
            continue
        grid = grids[plan["index"]]
        for f in plan["fields"]:
            if f["value"]:
                for rows in grid.copies:
                    cell = rows[f["row"]-1][f["index"]]
                    if cell.merge == "continue" or f["col"] != cell.col:
                        raise ValueError("原表合并位置变化，请重新核对")
                    _write_cell(cell.node, f)


_LABELS = re.compile(r"(投标人或联合体牵头人|投标人名称|投标人|招标编号|地\t?址|网\t?址|电\t?话|传\t?真|邮政编码|"
                     r"项目联系人电话（手机号）|邮\t?\s*箱|工期|姓名|性别|年龄|职务|委托期限|身份证号码)[:：] *(\t+)")
_PAIR = re.compile(r"(?<=人民币)（大写）\t+（[¥￥]元）")
_DATE = re.compile(r"\t+年\t+月\t+日")


def inline_plan(form, doc, profile, labels):
    fields = []
    role = ""
    for row, node in enumerate(doc.element.body, 1):
        if node.tag != qn("w:p") or row in form.inactive:
            continue
        line = Paragraph(node, doc).text
        if "委托代理人：" in line and line.strip().startswith("委托代理人"):
            role = "委托代理人"
        elif "法定代表人" in line:
            role = "法定代表人"
        def add(label, match, kind, ref="", group=0):
            origin, default = lookup(profile, label, role)
            start, end = match.span(group)
            fields.append(dict(key=f"{form.prefix}.p{row}.{start}", label=label, display=label,
                               row=row, col=start+1, start=start, end=end, ref=ref,
                               origin=origin, default=default, kind=kind, required=True))
        if _DATE.fullmatch(line.rstrip()):
            add("签署日期", _DATE.search(line), "date", "bidDate")
        if pair := _PAIR.search(line):
            add("投标总报价", pair, "pair", "price")
        for match in _LABELS.finditer(line):
            label = re.sub(r"\s", "", match[1])
            ref = "bidderName" if label.startswith("投标人") else labels.get(label, "")
            add(label, match, "tab", ref, 2)
        for match in re.finditer("（项目经理姓名）|（姓名）", line):
            label = "项目经理姓名" if "项目经理" in match[0] else "代理人姓名" if "为我方代理人" in line else "法定代表人姓名"
            add(label, match, "name", labels.get(label, ""))
    if fields:
        form.fields.update(f["ref"] for f in fields if f["ref"])
        form.plans.append(dict(index=-1, key=form.prefix+".p", source=form.source, title="正文填报栏",
                               block=fields[0]["row"], fields=fields, options=[], header=0, issues=[]))


def replace_tokens(node, tokens):
    line = Paragraph(node, None).text
    for match in reversed(list(re.finditer("|".join(map(re.escape, tokens)), line))):
        _replace(node, match.start(), match.end(), tokens[match[0]])
