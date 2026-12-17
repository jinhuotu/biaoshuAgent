"""Strict assembly of a confirmed original. Every write has a physical source slot."""
import hashlib
from uuid import uuid4
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
import re

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

from api.services.tenders.form_blanks import _write_blank_span
from api.services.tenders.pdf_format import assemble_from_word_format
from api.services.tenders.schema import BidBrief
from api.services.bidgen.original_template.fields import controls, plan_grid
from api.services.bidgen.original_template.tables import tables
from api.services.bidgen.original_template.writer import apply_plans, inline_plan, replace_tokens
from api.services.bidgen.original_template.attachments import attach, locate


LABELS = {
    "项目名称": "projectName", "招标编号": "tenderNo", "项目编号": "tenderNo",
    "包号": "packageNo", "标包编号": "packageNo", "分标编号": "lotNo",
    "投标人": "bidderName", "投标人名称": "bidderName", "投标单位": "bidderName",
    "签署日期": "bidDate", "投标日期": "bidDate", "日期": "bidDate",
    "投标截止日期": "deadline", "投标截止时间": "deadline",
    "投标总价": "price", "投标报价": "price", "投标总价（元）": "price", "报价（元）": "price",
    "招标人": "tenderer", "法定代表人姓名": "legalPersonName",
}
BLANK = re.compile(r"_{2,}|＿{2,}|　{2,}")
SIGN = re.compile(r"签字|签章|盖章|盖公章|盖单位章|签名")
TOKENS = {"（投标人名称）": "bidderName", "（项目名称）": "projectName", "(项目名称)": "projectName",
          "（采购人名称）": "tenderer", "（招标人名称）": "tenderer"}
ATTACH = re.compile(r"(?:此处|在此)粘[贴帖]|(?:应附|须附|后附|附[：:]).*(?:复印件|扫描件|证明材料)")
FIELDS = "|".join(re.escape(label) for label in sorted(LABELS, key=len, reverse=True))
INLINE = re.compile(rf"(?<![\w])(?P<label>{FIELDS})\s*[：:]\s*?(?P<blank>{BLANK.pattern})")


@dataclass
class OriginalForm:
    source: str
    data: bytes
    fields: set[str] = field(default_factory=set)
    anchors: list[str] = field(default_factory=list)
    positions: dict = field(default_factory=dict)
    instructions: set = field(default_factory=set)
    issues: list[str] = field(default_factory=list)
    titles: set[str] = field(default_factory=set)
    sections: list[dict] = field(default_factory=list)
    responses: dict[str, str] = field(default_factory=dict)

    plans: list[dict] = field(default_factory=list)
    conditions: list[dict] = field(default_factory=list)
    pending: list[tuple[str, str]] = field(default_factory=list)
    preview: bool = False
    inactive: set[int] = field(default_factory=set)
    blind_title: str = ""
    identities: list[str] = field(default_factory=list)
    prefix: str = ""
    layout: dict = field(default_factory=dict)

    def inspect(self, profile=None, enabled=None, span=None):
        doc = Document(BytesIO(self.data))
        self.titles = {p.text.strip() for p in doc.paragraphs if p.text.strip() and len(p.text) <= 100}
        self.titles.add(Path(self.source).stem)
        self.prefix = hashlib.sha256(self.source.encode() + self.data).hexdigest()[:20]
        start = span.end - len(doc.element.body) + 1 if span else 0
        controls(self, doc, start, enabled or {})
        grids = tables(doc.element.body)
        self.layout = dict(chapter=span.title if span else "", firstBlock=start+1,
                           sections=len(doc.sections), tables=len(grids), textboxes=sum(g.boxed for g in grids))
        for i, grid in enumerate(grids):
            if grid.block in self.inactive:
                continue
            plan = plan_grid(grid, f"{self.prefix}.t{i}", profile or {}, LABELS)
            plan.update(index=i, source=self.source)
            self.plans.append(plan)
            self.fields.update(f["ref"] for f in plan["fields"] if f["ref"])
        locate(self, doc)
        inline_plan(self, doc, profile or {}, LABELS)
        self._walk(doc, {}, {})
        if not self.fields and not self.anchors and not any(p["fields"] for p in self.plans) and not any(s.get("targets") for s in self.sections):
            self.issues.append("未识别到可定位的填报栏或附件位置，请提供带字段标签的可编辑原表")

    def render(self, brief: BidBrief, deadline: str, price: str, media: dict, destination: Path):
        values = {**brief.model_dump(), "deadline": deadline, "price": price}
        doc = Document(BytesIO(self.data))
        apply_plans(doc, self.plans)
        self._walk(doc, values, media, brief)
        if self.issues:
            raise ValueError(self.source + "：" + "；".join(dict.fromkeys(self.issues)))
        attach(self, doc, media, preview=self.preview)
        self._insert_responses(doc)
        doc.save(destination)

    def _insert_responses(self, doc):
        for section in self.sections:
            targets = section.get("targets", [])
            if not targets or section["applicability"] == "excluded":
                continue
            if section["mode"] != "draft":
                raise ValueError("该章节未授权自拟")
            paragraphs = doc.paragraphs
            # The same title may occur in the directory. Only use the body occurrence.
            starts = [i for i, p in enumerate(paragraphs) if p.text.strip() == section["bodyTitle"]]
            if not starts:
                raise ValueError("技术章节位置已变化，请重新核对原表")
            start = starts[-1]
            following = {s["bodyTitle"] for s in self.sections if s.get("bodyBlock")
                         and s["bodyBlock"] > section["bodyBlock"]}
            end = next((i for i in range(start+1, len(paragraphs))
                        if paragraphs[i].text.strip() in following), len(paragraphs))
            scope = paragraphs[start:end]
            if not any(section["basis"] == p.text.strip() for p in scope):
                raise ValueError("未找到原件中允许自拟的编制说明")
            # Reverse insertion preserves scoring order when several items share one instruction.
            for target in reversed(targets):
                if self.preview and target["id"] not in self.responses:
                    continue
                anchors = [p for p in scope if p.text.strip() == target["anchor"]]
                if len(anchors) != 1:
                    raise ValueError(f"「{target['factor']}」的原件位置不唯一，请核对")
                anchor = anchors[0]._p
                lines = self.responses[target["id"]].splitlines()
                if target["addTitle"]:
                    lines.insert(0, target["factor"])
                for line in lines:
                    node = OxmlElement("w:p")
                    anchor.addnext(node)
                    Paragraph(node, doc).add_run(line)
                    anchor = node

    def _walk(self, doc, values, media, brief=None):
        body = doc.element.body
        unsupported = {"w:sdt": "内容控件", "w:object": "嵌入对象",
                       "w:ins": "插入修订", "w:del": "删除修订", "w:ffData": "窗体域"}
        found = [f"{name}（{count} 处）" for tag, name in unsupported.items()
                 if (count := sum(1 for _ in body.iter(qn(tag))))]
        if found:
            self.issues.append(f"含{'、'.join(found)}，无法安全定位填报栏，请核实并提供招标方认可的可直接填报原表")
            return
        scoped = {n for i,n in enumerate(body, 1) if i not in self.inactive and i not in self.instructions}
        for node in list(body.iter(qn("w:p"))):
            root = next((n for n in (node, *node.iterancestors()) if n.getparent() is body), None)
            if root not in scoped:
                continue
            if next(node.iterancestors(qn("w:tc")), None) is not None:
                cell_text = Paragraph(node, doc).text
                if "※" in cell_text or "保证值" in cell_text or ATTACH.search(cell_text):
                    self.issues.append(f"表内「{cell_text[:60]}」需独立核认证据或附件位置，请核对原件")
                continue
            if next(node.iterancestors(qn("w:txbxContent")), None) is not None:
                if BLANK.search(Paragraph(node, doc).text):
                    self.issues.append("文本框存在未定位的非表格填空，请核对原件")
                continue
            text = Paragraph(node, doc).text
            if "※" in text or "保证值" in text:
                self.issues.append(f"关键参数「{text[:80]}」尚未绑定 L0/L1 证据，请先核实并提供已确认的参数表")
            if not ATTACH.search(text) and re.search(r"扫描件|复印件|证明材料|(?:须|应|需)提供.{0,16}(?:执照|证书|报告)", text):
                self.issues.append(f"「{text[:80]}」缺少可定位的附件插入点，请核对招标原表指定位置")
            if ATTACH.search(text):
                self.issues.append(f"「{text[:70]}」附件位置不明确，请核对原表")
                continue
            allowed = any(s.get("targets") and s.get("basis") == text.strip() for s in self.sections)
            if (not allowed and re.search("格式自拟|自行编制|自拟格式", text)
                    or re.search(r"待填|待补|待确认|\{\{|\[填写|万元|大写金额", text)):
                self.issues.append(f"「{text[:80]}」含未绑定字段或特殊金额格式，请提供可核验的填报原表")
            tokens = [token for token in TOKENS if token in text]
            for token in tokens:
                self.fields.add(TOKENS[token])
            if not values and "\t" not in text and not INLINE.search(text) and not tokens and re.match(rf"^\s*(?:{FIELDS})\s*[：:]", text):
                self.issues.append(f"「{text[:80]}」没有可确认的空栏，请核对原件")
            residual = INLINE.sub("", text)
            if BLANK.search(residual) and not SIGN.search(residual):
                self.issues.append(f"未识别填报位置「{text[:80]}」，请核对字段标签")
            for match in reversed(list(INLINE.finditer(text))):
                key = LABELS[match["label"]]
                self.fields.add(key)
                if values and (not self.preview or values.get(key)):
                    _write_blank_span(node, *match.span("blank"), str(values[key]))
                    if str(values[key]) not in Paragraph(node, doc).text:
                        self.issues.append(f"未能写入「{match['label']}」，请核对原件中的填报位置")
            if self.preview and values:
                tokens = [token for token in tokens if values.get(TOKENS[token])]
            if tokens and brief is not None:
                replace_tokens(node, {token: values[TOKENS[token]] for token in tokens})
                if any(token in Paragraph(node, doc).text for token in tokens):
                    self.issues.append(f"「{text[:80]}」占位符跨多个文本段，当前无法安全写入")


def _text(element):
    return "".join(node.text or "" for node in element.iter(qn("w:t"))).strip()


@dataclass
class ConfirmedBatch:
    stage: Path
    owner: str
    deadline: str
    price: str
    forms: list[OriginalForm] = field(default_factory=list)
    evidence: dict[str, dict[str, list[tuple[Path, str]]]] = field(default_factory=dict)

    def assemble(self, brief, owner):
        if self.owner != str(owner) or not brief.formatConfirmed:
            raise ValueError("任务或模板确认信息不匹配，请重新核对")
        files = []
        version = uuid4().hex[:12]
        for i, form in enumerate(self.forms, 1):
            media = {}
            for anchor, proofs in self.evidence.get(form.source, {}).items():
                media[anchor] = []
                for path, checksum in proofs:
                    try:
                        data = path.read_bytes()
                    except OSError as exc:
                        raise ValueError(f"{form.source}：{anchor} 的证明文件无法读取，请重新绑定") from exc
                    if hashlib.sha256(data).hexdigest() != checksum:
                        raise ValueError(f"{form.source}：{anchor} 的证明文件已变化，请重新确认")
                    bound = self.stage / (checksum + path.suffix)
                    bound.write_bytes(data)
                    media[anchor].append(bound)
            name = f"投标文件-{i}-{version}.docx"
            dest = self.stage / name
            try:
                assemble_from_word_format(brief, dest, confirmed_form=form, catalog_media=media,
                                          confirmed_deadline=self.deadline, confirmed_price=self.price)
            except Exception as exc:
                raise ValueError(f"{form.source}：原表装配失败，请核对原件和绑定资料。{exc}") from exc
            from api.services.bidgen.original_template.validation import blind_parts, validate
            validate(form, dest)
            if form.blind_title:
                business, blind = blind_parts(form, dest)
                technical = self.stage / f"技术暗标-{i}-{version}.docx"
                technical.write_bytes(blind)
                files.append(dict(key="technical", label="技术暗标", name=technical.name,
                                  size=len(blind), estimatedPages=None))
                if business is None:
                    continue
                dest.write_bytes(business)
            files.append(dict(key=f"form{i}", label=("商务及其他文件 · " if form.blind_title else "") + form.source, name=name,
                              size=dest.stat().st_size, estimatedPages=None))
        files.sort(key=lambda item: item["key"] == "technical")
        if files:
            files[0]["key"] = "full"
        return {"files": files}, {}
