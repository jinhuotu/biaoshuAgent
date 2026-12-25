"""Single-package original-form preflight and handoff to classic record assembly."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from api.services.bidgen.original_template.fields import bind
from api.services.bidgen.fusion_checks import Checklist
from api.services.bidgen.original_template.technical import drafts
from api.services.bidgen.original_template.validation import blind_required, identity_hit, consistency
from api.services.bidgen.original_template.manifest import discover
from api.services.bidgen.original_template.sections import slice_original

from docx import Document
from docx.oxml.ns import qn
from pydantic import BaseModel, ConfigDict, Field

from api.services.bidgen.archive import ARCHIVE_SUFFIXES, flatten_entries
from api.services.bidgen.corpus import CorpusIndex, adapt
from api.services.bidgen.fusion_proofs import resolve_proofs
from api.services.tenders.confirmed_form import LABELS, ConfirmedBatch, OriginalForm
from api.services.tenders.schema import BidBrief


class FusionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    lotCodes: list[str] = Field(default_factory=list, max_length=1)
    packageNo: str = Field(default="", max_length=40)
    signDate: str = Field(default="", max_length=10)
    deadline: str = Field(default="", max_length=32)
    price: str = Field(default="", max_length=24)
    projectName: str = Field(default="", max_length=256)
    versions: dict[str, str] = Field(default_factory=dict, max_length=100)
    blindReviewed: bool = False
    additionalProofs: dict[str, list[str]] = Field(default_factory=dict, max_length=200)
    tenderNo: str = Field(default="", max_length=180)
    tenderer: str = Field(default="", max_length=300)
    bindings: dict[str, str] = Field(default_factory=dict, max_length=200)
    formValues: dict[str, str] = Field(default_factory=dict, max_length=5000)
    applicability: dict[str, str] = Field(default_factory=dict, max_length=300)
    responses: dict[str, str] = Field(default_factory=dict, max_length=200)
    confirmation: str = ""


def digest(data: bytes):
    return hashlib.sha256(data).hexdigest()


_FORM = re.compile(r"格式|表单|模板|投标函|报价表|响应表|偏差表|基本情况表|授权委托书|承诺函|明细表")
_PACKAGE = re.compile(r"(?:第\s*(\d+)\s*包|(?:标包|包)\s*[-号]?\s*(\d+))", re.I)
_VERSION = re.compile(r"[(（\s_-]*(?:修订版?|修改版?|最新版?|澄清版?|原版|[vV]\d+(?:\.\d+)*|第\d+版)[)）\s_-]*")
_REF = re.compile(r"[《「“]([^》」”\r\n]+\.(?:docx?|xlsx?|pdf|dotx))[》」”]", re.I)


def _package_ids(text):
    return {str(int(a or b)) for a, b in _PACKAGE.findall(text)}


def _collect(service, state, package, stage, issues, warnings, lots, profile=None, enabled=None):
    tree = [service._entry_from_dict(v) for v in state["tree"]]
    entries = [e for e in flatten_entries(tree) if e.suffix not in ARCHIVE_SUFFIXES and not e.is_word_lock_file]
    roles = {v["logicalPath"]: v["role"] for v in state["tender"]["files"]}
    workspace = (service._folder(state["id"]) / "workspace").resolve()
    docs, references, clarifications = [], set(), set()
    referenced_from = {}
    project_references = {}
    known_lots = [item['lot_code'] for item in state['tender']['lots'] if item['lot_code']]
    names = {e.name for e in entries}
    selected = _package_ids(package) or ({str(int(package))} if package.isdecimal() else set())
    for entry in entries:
        ids = _package_ids(entry.logical_path) or _package_ids(state["archiveName"])
        if ids and selected and ids.isdisjoint(selected):
            continue
        source = entry.logical_path
        if ids and (len(ids) != 1 or not selected):
            issues.append(f"{source}：包号归属不明，请核对包号并仅上传所选包资料")
            continue
        path = (workspace / entry.storage_path).resolve()
        if not path.is_relative_to(workspace) or not path.is_file():
            issues.append(f"{source}：原件丢失，请重新上传")
            continue
        role = roles.get(source, "other")
        detail, chapter = "", ""
        if entry.suffix == ".docx":
            try:
                doc = Document(path)
                detail = "\n".join("".join(n.text or "" for n in p.iter(qn("w:t"))) for p in doc.element.body.iter(qn("w:p")))
                chapter = discover(doc)
            except Exception:
                issues.append(f"{source}：Word 原件无法读取，请提供未加密的可编辑 DOCX")
                continue
            refs = set(_REF.findall(detail))
            for ref in re.findall(r"(?:见|采用|填写|使用|提交)\s*([^\s，。；、：《》「」“”/\\]{1,80}\.(?:docx?|xlsx?|pdf|dotx))", detail, re.I):
                if not any(ref.endswith(existing) for existing in names):
                    refs.add(ref)
            # Include unquoted, exact attachment names cited by the invitation.
            refs.update(n for n in names if n != entry.name and n in detail)
            references.update(refs)
            project_references[source] = refs
            for ref in refs:
                referenced_from.setdefault(ref, set()).add(source)
                if ("澄清" in source or "更正" in source) and re.search(
                    rf"(?:以\s*[《「“]?{re.escape(ref)}[》」”]?\s*为准|(?:改用|统一使用|采用)\s*[《「“]?{re.escape(ref)})", detail
                ):
                    clarifications.add(ref)
            for ref in refs - names:
                issues.append(f"{source}：引用的 {ref} 未上传，请补齐对应原件")
            if "※" in detail:
                issues.append(f"{source}：含※关键参数，本轮无法核验参数的 L0/L1 证据，请先完成人工核证")
        docs.append((entry, path, role, detail, chapter))
    blind = any(blind_required(text) for _, _, _, text, _ in docs)
    applicable_names = {entry.name for entry, *_ in docs}
    for ref in (references & names) - applicable_names:
        issues.append(f"{ref}：仅在其他标包找到引用文件，请补齐本包原件")
    groups = {}
    for entry, path, role, detail, chapter in docs:
        source = entry.logical_path
        named = bool(_FORM.search(path.stem)) or entry.name in references
        if entry.suffix != ".docx":
            if named or role in {"main", "invitation", "tech_spec"} or re.search(r"邀请|招标|澄清|更正|附件|表|规范", entry.name):
                issues.append(f"{source}：无法核验此格式的必用文件，请提供对应可编辑 DOCX 原件")
            elif role == "other" and entry.suffix in {".png", ".jpg", ".jpeg", ".txt"}:
                warnings.append(f"{source}：随包保留，仅作为参考资料，请核对用途")
            elif role == "other":
                issues.append(f"{source}：无法判定是否为必用表单，请核对本包文件范围并提供可识别的原件")
            continue
        if not chapter and not named:
            if role in {"invitation", "main"} and (project_references.get(source) or not re.search(r"(?:投标|响应)文件格式", detail)):
                continue
            if role in {"contract", "scoring"} or (("澄清" in source or "更正" in source) and references):
                continue
            issues.append(f"{source}：未能识别可装配的格式或明确引用，请核对原表、材料范围和标包归属")
            continue
        if re.search(r"检测报告|检验报告|试验报告", entry.name):
            issues.append(f"{source}：报告本体只能作为既有证明材料，请通过证件绑定提交原件扫描件")
            continue
        file_packages = _package_ids(source) or _package_ids(state["archiveName"])
        declared_packages = _package_ids(detail[:300])
        if declared_packages and (len(declared_packages) != 1 or declared_packages != selected):
            issues.append(f"{source}：正文包号与所选包不唯一或不一致，请核对标包原件")
        if len(known_lots) > 1 and not any(code in source or code in detail[:300] for code in lots):
            issues.append(f"{source}：无法确定属于所选分标，请上传带分标编号的本包原件")
        if not chapter and not file_packages and not declared_packages and entry.name not in references:
            issues.append(f"{source}：独立表单缺少包号或招标正文引用，请补充可证明归属的材料")
        if chapter:
            recorded = {item["details"]["sourceHash"] for item in state["tender"]["format_items"]
                        if item.get("details", {}).get("sourcePath") == source}
            if recorded and recorded != {digest(path.read_bytes())}:
                issues.append(f"{source}：原件与解析时版本不一致，请重新上传并核对目录")
                continue
        raw = path.read_bytes()
        for span in chapter or [None]:
            label = span.source(source, len(chapter)) if span else source
            group = span.group if span else _VERSION.sub("", Path(entry.name).stem)
            entries_for_form = [item["details"] for item in state["tender"]["format_items"]
                                if (item.get("details") or {}).get("templateSource") == label]
            try:
                data = slice_original(raw, span) if span else raw
                form = OriginalForm(label, data, sections=entries_for_form)
                form.inspect(profile, enabled, span)
                if blind and span:
                    tech = [s for s in entries_for_form if s.get("targets") and s.get("bodyBlock")]
                    if span.group == "技术标格式":
                        form.blind_title = "*"
                    elif tech:
                        if len(tech) != 1 or any(s.get("bodyBlock", 0) and s["bodyBlock"] > tech[0]["bodyBlock"]
                                                for s in entries_for_form):
                            form.issues.append("暗标后还有其他章节，请提供边界明确的技术标分册")
                        form.blind_title = tech[0]["bodyTitle"]
                form.layout["blindRequired"] = blind
            except Exception as exc:
                # Keep an invalid variant selectable, but only block it when it is the effective one.
                form = OriginalForm(label, b"", issues=[f"格式截取或结构校验失败，请核对原表。{exc}"])
            groups.setdefault(group, []).append((form, entry.name in clarifications,
                                                  sorted(referenced_from.get(entry.name, []))))
    return groups


def corpus_suggestions(service, batch, brief):
    if any(form.blind_title or form.layout.get("blindRequired") for form in batch.forms):
        return {}
    targets = {}
    for form in batch.forms:
        for section in form.sections:
            start = (section.get("bodyBlock") or 0) - form.layout.get("firstBlock", 1) + 1
            if start in form.inactive or section["mode"] != "draft":
                continue
            if section["applicability"] == "excluded":
                continue
            for target in section.get("targets", []):
                key = target["id"]
                # 同一响应在多个位置出现时不能确定原表归属。
                unique = key not in targets and target["anchor"] and key not in form.responses
                targets[key] = target if unique else None
    if not targets:
        return {}
    index = CorpusIndex(service.corpus.load())
    values = dict(project=brief.projectName, owner=brief.tenderer, company=brief.bidderName)
    suggestions = {}
    used = set()
    for key, target in targets.items():
        if not target:
            continue
        match = index.best_for(target["factor"], target["rule"])
        if not match:
            continue
        source = index.sources[match["source"]]
        text = "\n".join(adapt(match, source, values))
        if text and text not in used and len(text) <= 20000:
            suggestions[key] = dict(text=text, source=source["name"], section=match["title"])
            used.add(text)
    return suggestions


def prepare(service, state, body, stage, owner):
    if state.get("mode") != "fusion":
        raise ValueError("请在融合入口上传本包原件")
    issues, warnings, choices, anchors = [], [], [], []
    tender = state["tender"]
    archive = state["archiveName"]
    profile = service.profiles.load()
    company = profile["company"]
    checklist = Checklist(archive)
    missing = checklist.add
    if not body.packageNo:
        missing("包号", "请输入本次出件的单个包号", "项目基本信息", "packageNo", "required")
    elif len(_package_ids(body.packageNo)) > 1 or re.search(r"[,，、;/；~至]", body.packageNo):
        missing("包号", "每次只支持一个标包", target="packageNo")
    lots = {lot["lot_code"]: lot for lot in tender["lots"]}
    if re.search(r"\d\s*[-~至—]\s*(?:包)?\d", body.packageNo):
        missing("包号", "包号为范围，请选择一个包号", target="packageNo")
    if (lots or body.lotCodes) and (len(body.lotCodes) != 1 or body.lotCodes[0] not in lots):
        missing("分标", "请从本项目识别的分标中选择一个", target="lotCodes")
    if not body.projectName:
        missing("项目名称", "请填写项目名称", "项目基本信息", "projectName", "required")
    if not company["name"]:
        missing("投标人", "请保存投标人全称", "企业及人员", "profile", "required")
    dates_valid = False
    try:
        signed = date.fromisoformat(body.signDate)
        deadline = datetime.fromisoformat(body.deadline).date()
        if signed > deadline:
            missing("签署日期", "晚于截止日期，请核对两项日期", "项目基本信息", "signDate", "confirm")
        else:
            dates_valid = True
    except ValueError:
        missing("签署日期 / 截止日期", "请填写并分别确认有效日期", "项目基本信息",
                "signDate" if not body.signDate else "deadline", "required")
    groups = _collect(service, state, body.packageNo, stage, issues, warnings, body.lotCodes, profile, body.applicability)
    for issue in issues:
        missing(archive, issue)
    price_required = any("price" in form.fields for group, candidates in groups.items()
                         for form, clarified, _ in candidates
                         if len(candidates) == 1 or clarified or not body.versions.get(group)
                         or body.versions[group] == form.source)
    try:
        price = Decimal(body.price or "0")
        if (price_required or body.price) and not re.fullmatch(r"\d{1,12}(?:\.\d{1,2})?", body.price):
            raise InvalidOperation
    except InvalidOperation:
        price = Decimal(0)
        missing("报价（元）", "请填写已确认的非负金额，最多两位小数", "报价及商务", "price", "required")
    safe_price = format(price, "f") if re.fullmatch(r"\d{1,12}(?:\.\d{1,2})?", body.price) else ""
    batch = ConfirmedBatch(stage, str(owner), body.deadline if dates_valid else "", safe_price)
    if not groups:
        missing("模板", "未找到可装配原件，请上传带「投标文件格式」章的正文或本包独立表单")
    brief = BidBrief(layoutMode="outline", formatConfirmed=True, generateVolume="full",
                     projectName=body.projectName, packageNo=body.packageNo, tenderNo=body.tenderNo or tender["tender_no"],
                     lotNo="".join(body.lotCodes), lotName=lots.get("".join(body.lotCodes), {}).get("lot_name", ""),
                     bidderName=company["name"], legalPersonName=profile["legalRep"]["name"],
                     tenderer=body.tenderer or "、".join(tender["purchasers"]), bidDate=body.signDate if dates_valid else "", bidPriceYuan=float(price))
    certs = profile["certificates"]
    for group, candidates in groups.items():
        paths = [form.source for form, _, _ in candidates]
        cited = [form.source for form, clarified, _ in candidates if clarified]
        preferred = cited[0] if len(cited) == 1 else paths[0] if len(paths) == 1 else ""
        selected = preferred or body.versions.get(group, "")
        citations = next((refs for f, _, refs in candidates if f.source == selected), [])
        choices.append(dict(group=group, paths=paths, selected=selected, fixed=bool(preferred), citedBy=citations))
        if selected not in paths:
            missing(" / ".join(paths), "存在多个模板版本，请依据有效澄清选择", target="version:" + group)
            continue
        form = next(f for f, _, _ in candidates if f.source == selected)
        batch.forms.append(form)
        fixed = {**brief.model_dump(), "price": safe_price, "deadline": batch.deadline}
        for key, message in form.pending:
            missing(selected, message, "适用条件", "condition:" + key, "confirm")
        for plan in form.plans:
            checklist.grid(selected, plan, bind(plan, body.formValues, fixed))
        for section in form.sections:
            if (section["applicability"] == "excluded" or (section.get("bodyBlock") or 0) -
                    form.layout.get("firstBlock", 1) + 1 in form.inactive):
                continue
            for target in section.get("targets", []):
                value = body.responses.get(target["id"], "").strip()
                jump = "response:" + target["id"]
                if not target["anchor"]:
                    missing(selected, f"「{target['factor']}」未找到唯一编制位置，请核对技术章节", "施工技术标", jump)
                elif not value or value in {"响应", "完全响应", "满足", "满足要求"}:
                    missing(selected, f"请填写并确认「{target['factor']}」的具体技术响应", "施工技术标", jump, "required")
                elif len(value) > 20000:
                    missing(selected, f"「{target['factor']}」超过 20000 字，请精简后核对", "施工技术标", jump, "required")
                else:
                    form.responses[target["id"]] = value
        for issue in form.issues:
            missing(selected, issue)
        for key in sorted(form.fields - {"price", "deadline", "bidDate", "bidderName", "projectName", "packageNo", "lotNo"}):
            if not getattr(brief, key):
                missing(selected, f"缺少「{next(k for k,v in LABELS.items() if v == key)}」，请补齐确认信息",
                        "项目基本信息", key if key in ("tenderNo", "tenderer") else "profile", "required")
        resolve_proofs(service, service._folder(state["id"]), form, certs, body, dates_valid,
                       batch, anchors, missing)
    for error in consistency([p for f in batch.forms for p in f.plans]):
        missing("跨表核对", error, "跨表一致性", "forms", "confirm")
    blind_forms = [form for form in batch.forms if form.blind_title]
    if any(f.layout.get("blindRequired") for f in batch.forms):
        if len(blind_forms) != 1:
            missing("技术暗标", "不能唯一确定技术分册，请核实技术原表及暗标范围")
        if not body.blindReviewed:
            missing("技术暗标", "请人工核对图纸、图片、人员标记和暗标要求后确认", "暗标复核", "blind", "confirm")
        identities = [company.get(k, "") for k in ("name", "creditCode", "contact", "phone", "email")]
        identities.extend(profile.get(k, {}).get("name", "") for k in ("legalRep", "techLead", "agent"))
        identities.extend(f["value"] for form in batch.forms for plan in form.plans for f in plan["fields"]
                          if "姓名" in f["label"] and f["value"])
        for form in blind_forms:
            form.identities = [s for s in identities if s]
            for key, value in form.responses.items():
                if identity_hit(value, form.identities):
                    missing(form.source, f"技术暗标响应 {key} 含可能的身份信息，请移除并复核", "暗标复核", "response:" + key)
    # A filename match alone cannot account for other required items in the invitation.
    headings = [re.sub(r"\s+", "", title) for form in batch.forms for title in form.titles]
    selected_sources = {form.source for form in batch.forms}
    for gap in tender.get("format_gaps", []):
        if any(s == gap["source"] or s.startswith(gap["source"] + " · ") for s in selected_sources) and not any(gap["title"] in title for title in headings):
            missing(gap["source"], f"须知第 {gap['block']} 块要求「{gap['title']}」，请补充对应原表或有效澄清")
    for item in tender.get("format_items", []):
        if not item["required"] or item["not_applicable"]:
            continue
        title = item["title"]
        details = item.get("details")
        if details:
            if details.get("templateSource", details["sourcePath"]) in selected_sources and not details["bodyBlock"]:
                missing(details["sourcePath"], f"必交目录「{title}」未定位到正文，请补齐本包原表")
            continue
        if item.get("submission_mode") == "tool_generated":
            missing(title, "要求平台专用产物，本轮仅支持可编辑 Word 原表，请按端口要求处理")
        elif not any(re.sub(r"\s+", "", title) in heading for heading in headings):
            missing(title, "必交章节或表单未在所选原件中定位，请补充本包对应原表或有效澄清")
    manifest = dict(packageNo=body.packageNo, bidderName=company["name"], choices=choices, anchors=anchors,
                    templates=[dict(source=f.source, sha256=digest(f.data), **f.layout) for f in batch.forms],
                    blind=any(f.layout.get("blindRequired") for f in batch.forms), drafts=drafts(batch.forms), forms=[p for f in batch.forms for p in f.plans],
                    conditions=[c for f in batch.forms for c in f.conditions],
                    evidence=[dict(source=source, anchor=anchor, sha256=checksum) for source, bound in batch.evidence.items()
                              for anchor, proofs in bound.items() for _, checksum in proofs],
                    **checklist.finish(warnings))
    fingerprint = [state["id"], brief.model_dump(), body.model_dump(exclude={"confirmation"}), manifest]
    manifest["token"] = digest(json.dumps(fingerprint, ensure_ascii=False, sort_keys=True).encode())
    return manifest, batch, brief

