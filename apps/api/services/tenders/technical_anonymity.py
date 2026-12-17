"""技术暗标正文、表格、目录及交付件共用的身份清理规则。"""

import re

from docx.oxml.ns import qn


def anonymous_text(value, brief):
    """先去除较长的身份字段，避免短名称破坏地址、单位全称等匹配。"""
    value = str(value)
    names = [
        str(getattr(brief, n, "") or "").strip()
        for n in [
            "bidderName",
            "bidderCreditCode",
            "bidderAddress",
            "bidderWebsite",
            "bidderPhone",
            "bidderFax",
            "bidderEmail",
            "legalPersonName",
            "legalPersonIdNo",
            "agentName",
            "agentIdNo",
            "pmName",
            "pmCertNo",
            "bankAccount",
        ]
    ]
    for name in sorted(set(names), key=len, reverse=True):
        if len(name) >= 2:
            value = value.replace(name, "")
    value = re.sub(r"((?:统一社会)?信用代码\s*[:：]?\s*)[A-Z0-9]{18}(?![A-Z0-9])", r"\1", value)
    value = re.sub(
        r"[\u4e00-\u9fffA-Za-z0-9（）()·]{2,70}(?:有限责任公司|股份有限公司|有限公司)", "", value
    )
    return value


def prune_unreferenced_images(doc):
    """逐个部件核对关系，清理已移除图片的残留引用，保留仍被引用的图片。"""
    for part in list(doc.part.package.parts):
        element = getattr(part, "_element", None)
        if element is None:
            continue
        used = {
            value
            for node in element.iter()
            for name, value in node.attrib.items()
            if name in {qn("r:embed"), qn("r:link"), qn("r:id")}
        }
        for rel in list(part.rels.values()):
            if rel.reltype.endswith("/image") and rel.rId not in used:
                part.drop_rel(rel.rId)
