"""Group split instructions; keep a separate, traceable binding per required proof."""
import re

from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

from api.services.tenders.placeholders import attach_media_at_anchor

_MARK = re.compile(r"(?:此处|在此)粘[贴帖]|(?:应附|须附|后附|在此附|附[：:]).*(?:复印件|扫描件|证明材料|证书|财务会计报表)"
                   r"|应递交.{0,16}(?:网络计划图|施工总平面图)|提供.{0,3}国家企业信用信息公示系统|^说明[：:]已标价工程量清单按")
_RULES = [
    ("国家企业信用信息公示系统", "credit_gsxt"), ("已标价工程量清单", "other"),
    ("营业执照", "business_license"), ("资质证书", "qualification"),
    ("安全生产许可", "safety_license"), ("法定代表人身份证", "legal_id"),
    ("委托代理人身份证", "agent_id"), ("养老保险", "social_insurance"),
    ("财务会计报表", "finance_report"), ("网络计划图", "other"), ("施工总平面图", "other"),
]


def locate(form, doc):
    body = list(doc.element.body)
    i = 0
    while i < len(body):
        node = body[i]
        i += 1
        if i in form.inactive or node.tag != qn("w:p"):
            continue
        line = Paragraph(node, doc).text.strip()
        if not _MARK.search(line):
            continue
        first = i
        while (not line.endswith(("。", "；", "：")) and i < len(body) and i-first < 3
               and body[i].tag == qn("w:p") and i+1 not in form.inactive
               and next(body[i-1].iter(qn("w:sectPr")), None) is None):
            part = Paragraph(body[i], doc).text.strip()
            if not part or len(part) < 8 or _MARK.match(part) or "粘贴" in line or "签章" in part or "（盖章）" in part:
                break
            line += part
            i += 1
        if next(body[i-1].iter(qn("w:sectPr")), None) is not None:
            form.issues.append(f"第{i}块附件位置恰在分节符上，请核对插入位置")
            continue
        form.instructions.update(range(first, i+1))
        requirements = [(label, cat) for label, cat in _RULES if label in line]
        if "项目经理" in line and "证明材料" in line:
            requirements = [("项目经理资格证明", "other"), ("项目经理业绩证明", "performance_proof")]
        if "主要项目管理人员" in line:
            requirements.append(("人员资格与身份证明", "other"))
        if not requirements and ("每张表格只填写一个项目" in line or "合同协议书" in line):
            requirements.append(("项目业绩证明", "performance_proof"))
        for label, category in requirements or [("", "")]:
            key = f"第{i}块 · {label} · {line}" if len(requirements) > 1 or category == "other" else line
            if key in form.anchors:
                key = f"第{i}块 · {key}"
            form.anchors.append(key)
            form.positions[key] = (i, category)


def attach(form, doc, media, *, preview=False):
    blocks = list(doc.element.body)
    for anchor in reversed(form.anchors):
        block, _ = form.positions[anchor]
        if preview and anchor not in media:
            continue
        paths = media[anchor]
        if attach_media_at_anchor(doc, Paragraph(blocks[block-1], doc), paths, key=anchor) != len(paths):
            raise ValueError(f"附件未完整插入「{anchor}」，请检查对应资料")
