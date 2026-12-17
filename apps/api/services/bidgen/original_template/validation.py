"""Check the saved OOXML package before handing files to the immutable record store."""
import re
from decimal import Decimal
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

from docx import Document
from docx.oxml.ns import qn
from lxml import etree

from .tables import tables, signature, text


def _structure(doc):
    def attrs(n):
        return (n.tag, tuple(sorted(n.attrib.items())), tuple(attrs(c) for c in n))
    sections = [attrs(n) for n in doc.element.body.iter(qn("w:sectPr"))]
    grids = tables(doc.element.body)
    return sections, [(g.boxed, len(g.copies), signature(g.rows)) for g in grids]


def validate(form, path):
    original = Document(BytesIO(form.data))
    doc = Document(path)
    if _structure(original) != _structure(doc):
        raise ValueError("出件后分节、页眉页脚引用、表格行列或合并结构变化，请核对原件")
    grids = tables(doc.element.body)
    for plan in form.plans:
        if plan["index"] < 0:
            continue
        for field in plan["fields"]:
            value = field.get("value")
            if not value or field["kind"] == "school":
                continue
            grid = grids[plan["index"]]
            if any(value not in rows[field["row"]-1][field["index"]].value for rows in grid.copies):
                raise ValueError(f"「{plan['title']}」第{field['row']}行「{field['display']}」保存后复核失败")
    for sec in doc.sections:
        for ref in sec._sectPr:
            if ref.tag in (qn("w:footerReference"), qn("w:headerReference")):
                rid = ref.get(qn("r:id"))
                if rid not in doc.part.related_parts or (
                        original.part.related_parts[rid].blob != doc.part.related_parts[rid].blob):
                    raise ValueError("原件页眉或页脚内容变化，请核对")
    saved_text = text(doc.element.body)
    for response in form.responses.values():
        if any(line.strip() not in saved_text for line in response.splitlines() if line.strip()):
            raise ValueError("技术响应保存复核失败，请核对技术章节")


def blind_required(lines):
    for line in lines.splitlines():
        compact = re.sub(r'[\s“”「」"]', "", line)
        if re.search(r"(?:若|如|如果|是否|不)采用|不实行|不使用", compact):
            continue
        if re.search(r"(?:施工组织设计|技术标|技术文件|技术部分)(?:应|须)?(?:采用|实行|使用)(?:技术)?暗标", compact):
            return True
    return False


def identity_hit(value, identities):
    compact = re.sub(r"\s", "", value).casefold()
    return any(re.sub(r"\s", "", name).casefold() in compact for name in identities if len(name.strip()) >= 2) or bool(
        re.search(r"[\w.+-]+@[\w.-]+\.\w+|(?<!\d)1[3-9]\d{9}(?!\d)|[\u4e00-\u9fff]{2,}有限公司", compact))


def _clean_blind(data, identities):
    doc = Document(BytesIO(data))
    # Cropping the body alone keeps relationships to removed company evidence and preview thumbnails.
    used = {v for node in doc.element.iter() for k, v in node.attrib.items()
            if k.startswith("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}")}
    for rid, rel in list(doc.part.rels.items()):
        kind = rel.reltype.rsplit("/", 1)[-1]
        if kind in {"comments", "commentsExtended", "commentsIds", "people", "customXml"}:
            if next(doc.element.iter(qn("w:commentReference")), None) is not None:
                raise ValueError("技术暗标存在批注，请核对原件")
            del doc.part.rels[rid]
        elif kind in {"image", "header", "footer", "hyperlink", "oleObject"} and rid not in used:
            del doc.part.rels[rid]
    for rid, rel in list(doc.part.package.rels.items()):
        if rel.reltype.endswith(("/thumbnail", "/custom-properties")):
            del doc.part.package.rels[rid]
    for attr in ("author", "last_modified_by", "title", "subject", "keywords", "comments", "identifier"):
        setattr(doc.core_properties, attr, "")
    stream = BytesIO()
    doc.save(stream)
    clean = BytesIO()
    with ZipFile(stream) as archive, ZipFile(clean, "w", compression=ZIP_DEFLATED) as output:
        for name in archive.namelist():
            data = archive.read(name)
            if name.endswith((".xml", ".rels")):
                xml = etree.fromstring(data, parser=etree.XMLParser(resolve_entities=False, no_network=True))
                if name == "docProps/app.xml":
                    for node in xml:
                        if etree.QName(node).localname in ("Company", "Manager", "TitlesOfParts"):
                            node.clear()
                    data = etree.tostring(xml, encoding="UTF-8", xml_declaration=True)
                if any(node.tag in {qn("w:ins"), qn("w:del"), qn("w:commentReference")} for node in xml.iter()):
                    raise ValueError("技术暗标含修订或批注，请清理后核对")
                content = "".join(xml.itertext()) + " ".join(
                    v for node in xml.iter() for k, v in node.attrib.items()
                    if k.split("}")[-1] in ("author", "title", "descr", "Target", "name"))
                if identity_hit(content, identities):
                    raise ValueError(f"技术暗标 {name} 检出可能的身份信息，请核对正文、页眉页脚、图片描述及文档属性")
            output.writestr(name, data)
    return clean.getvalue()


def blind_parts(form, path):
    from .manifest import Chapter
    from .sections import slice_original
    raw = path.read_bytes()
    if form.blind_title == "*":
        return None, _clean_blind(raw, form.identities)
    doc = Document(BytesIO(raw))
    nodes = list(doc.element.body)
    starts = [i for i, n in enumerate(nodes) if n.tag == qn("w:p") and text(n) == form.blind_title]
    if not starts:
        raise ValueError("无法定位暗标正文起点，请核对原表")
    start = starts[-1]
    commercial = slice_original(raw, Chapter("", "", 0, start)) if start else None
    technical = slice_original(raw, Chapter("", "", start, len(nodes)-1))
    return commercial, _clean_blind(technical, form.identities)


def consistency(plans):
    """Compare only explicitly equivalent fields. A project's historical data is independent."""
    by_name = {}
    errors = []
    for plan in plans:
        title = plan["title"]
        fees = {}
        rows = {}
        for f in plan["fields"]:
            value, label = f["value"], f["label"]
            if not value:
                continue
            rows.setdefault(f["row"], {})[label] = value
            if (label == "项目经理姓名" or
                    (label == "姓名" and title in ("项目经理简历表", "投标函附录"))):
                by_name.setdefault("项目经理姓名", set()).add(value)
            if label in ("工期", "投标工期") and title in ("正文填报栏", "投标函附录"):
                by_name.setdefault("工期", set()).add(re.sub(r"\s|日历天|天$", "", value))
            if f["kind"] == "money" and re.fullmatch(r"\d{1,12}(?:\.\d{1,2})?", value):
                fees[label] = Decimal(value)
        if title == "项目管理机构组成表":
            for row in rows.values():
                if row.get("职务") == "项目经理" and row.get("姓名"):
                    by_name.setdefault("项目经理姓名", set()).add(row["姓名"])
        total = "投标总报价（元）"
        net = "投标报价（投标总报价扣除安全生产措施费、暂列金额与专业工程暂估价、增值税）（元）"
        costs = ["安全生产措施费（元）", "暂列金额（元）", "专业工程暂估价（元）", "增值税（元）"]
        if all(k in fees for k in [total, net, *costs]) and fees[net] != fees[total]-sum(fees[k] for k in costs):
            errors.append("投标函附录的扣除后报价与总报价减四项费用不一致，请核对各项金额")
    errors.extend(f"「{name}」在不同位置填写不一致，请核对原表" for name, vals in by_name.items() if len(vals) > 1)
    return errors
