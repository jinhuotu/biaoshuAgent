"""从投标邀请书/招标文件抽出项目侧字段，合并进表单。投标人信息不得被模型改写。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from api.services.ai.llm import LLMClient
from api.services.knowledge.classify import should_skip_kb_retrieval
from api.services.knowledge.parsers import assert_supported, extract_text_from_file, sniff_extension
from api.services.layouts.parse import extract_json_object
from api.services.models.runtime import build_llm_client
from api.services.tenders.assets import save_invitation_text, tender_invitations_dir
from api.services.tenders.document_parser import DocumentStructure
from api.services.tenders.history import (
    contains_foreign_bidder,
    latest_agent_profile,
    latest_company_profile,
    playbooks_prompt_block,
)
from api.services.tenders.history import (
    load_history_playbooks as load_history_playbooks,  # 兼容旧调用方，分块抽取不读取历史标书
)
from api.services.tenders.invitation_format import (
    outline_notes,
    prepare_format_preview,
    read_outline,
)
from api.services.tenders.invitation_materials import (
    InvitationMaterials,
    ReviewedMaterials,
    review_materials,
)
from api.services.tenders.knowledge_recall import recall_knowledge as _recall_knowledge
from api.services.tenders.performance_tracker import PerformanceTracker
from api.services.tenders.prompts import get_prompt
from api.services.tenders.quote import (
    QuoteSheet,
    attach_sheet,
    parse_quote_path,
    sheet_from_quote_records,
)
from api.services.tenders.schema import (
    COMPANY_FIELD_KEYS,
    BidBrief,
    DeviationLine,
    OutlineItem,
    PerformanceLine,
    PlaceholderItem,
    default_brief,
)
from api.services.word_convert import convert_doc_to_docx
from common.config import get_settings
from common.errors import AppError, ErrorCode

logger = logging.getLogger("api.tenders.extract")

_INVITE_MAX_CHARS = 18000
_KB_FORMAT_QUERY = "投标文件格式 响应文件格式 响应函格式 报价表 偏离表 目录 装订"

# 允许用邀请书覆盖的字段。投标人/法人/代理人一律不改。
_PATCHABLE = frozenset(
    {
        "projectName",
        "tenderer",
        "tenderNo",
        "lotName",
        "lotNo",
        "packageName",
        "packageNo",
        "bidContent",
        "quality",
        "deliveryDays",
        "warrantyYears",
        "bidValidityDays",
        "bidPriceYuan",
        "prepaidPct",
        "arrivalPct",
        "settlementPct",
        "warrantyPct",
        "extraNote",
        "constructionPlan",
        "layoutPlan",
        "powerPlan",
        "omPlan",
        "schedulePlan",
        "techPlanNote",
        "controlPriceYuan",
        "safetyFeeYuan",
        "provisionalYuan",
        "primeCostYuan",
        "bidBondYuan",
        "pmName",
        "pmCertNo",
        "pmGrade",
        "defectPeriod",
        "perfBond",
    }
)
_INT_FIELDS = frozenset(
    {
        "deliveryDays",
        "warrantyYears",
        "bidValidityDays",
        "prepaidPct",
        "arrivalPct",
        "settlementPct",
        "warrantyPct",
    }
)
_MONEY_FIELDS = frozenset(
    {
        "bidPriceYuan",
        "controlPriceYuan",
        "safetyFeeYuan",
        "provisionalYuan",
        "primeCostYuan",
        "bidBondYuan",
    }
)

_SYSTEM = get_prompt("extract_system")


_TENDER_JSON_KEYS = (
    "projectName",
    "tenderer",
    "requiredMaterials",
    "bidContent",
    "quoteLines",
    "missingMaterials",
    "techPlanNote",
)


def parse_extract_payload(raw: str) -> dict[str, Any]:
    """从模型输出抽出 JSON。供测试与生成共用。"""
    try:
        payload = extract_json_object(raw, prefer_keys=_TENDER_JSON_KEYS)
        for key in (
            "requiredMaterials",
            "missingMaterials",
            "deviationLines",
            "performanceLines",
            "quoteLines",
            "materialIntents",
        ):
            if isinstance(payload.get(key), dict):
                payload[key] = [payload[key]]
        return payload
    except AppError as exc:
        # Enhanced error reporting for debugging
        preview = raw[:500] if len(raw) <= 500 else raw[:250] + "..." + raw[-250:]
        logger.warning(
            "parse_extract_payload failed: %s preview=%s",
            str(exc)[:200],
            preview,
        )
        raise AppError(
            ErrorCode.VALIDATION,
            f"模型未能抽出结构化字段：{exc.msg}",
            status_code=422,
        ) from exc


def apply_extract_patch(base: BidBrief, patch: dict[str, Any]) -> tuple[BidBrief, list[str]]:
    """只合并项目侧字段；投标人/法人等保持 base 原值。"""
    data = base.model_dump()
    applied: list[str] = []
    for key in _PATCHABLE:
        if key not in patch:
            continue
        if key == "tenderNo" and not _missing_project_fact(data.get(key)):
            continue
        value = patch.get(key)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if key in _INT_FIELDS:
            try:
                num = int(float(str(value).replace("%", "").strip()))
            except (TypeError, ValueError):
                continue
            if key in {"deliveryDays", "warrantyYears", "bidValidityDays"} and num < 1:
                continue
            if key.endswith("Pct") and not 0 <= num <= 100:
                continue
            data[key] = num
            applied.append(key)
            continue
        if key in _MONEY_FIELDS:
            try:
                num = float(str(value).replace(",", "").replace("元", "").strip())
            except (TypeError, ValueError):
                continue
            if key == "bidPriceYuan" and num <= 0:
                continue
            if num < 0:
                continue
            data[key] = num
            applied.append(key)
            continue
        text = str(value).strip()
        if key in {"projectName", "tenderer", "tenderNo"} and _missing_project_fact(text):
            continue
        if _looks_like_other_bidder(text, key):
            continue
        data[key] = text
        applied.append(key)
    data["bidderName"] = (base.bidderName or "").strip()
    from api.services.tenders.outline import _clean_pm_name

    data["pmName"] = _clean_pm_name(str(data.get("pmName") or ""))
    deviations = deviation_lines_from_payload(patch)
    if deviations:
        data["deviationLines"] = [item.model_dump() for item in deviations]
        applied.append("deviationLines")
    perfs = performance_lines_from_payload(patch)
    if perfs:
        data["performanceLines"] = [item.model_dump() for item in perfs]
        applied.append("performanceLines")
    role = str(patch.get("factoryRole") or "").strip()
    if role and not _looks_like_other_bidder(role, "factoryRole"):
        data["factoryRole"] = role[:80]
        applied.append("factoryRole")
    if not str(data.get("techPlanNote") or "").strip():
        from api.services.tenders.tech_text import LEGACY_TECH_FIELDS

        joined = "\n\n".join(
            str(data.get(field) or "").strip()
            for field in LEGACY_TECH_FIELDS
            if str(data.get(field) or "").strip()
        )
        if joined:
            data["techPlanNote"] = joined
            applied.append("techPlanNote")
    return BidBrief.model_validate(data), applied


def fill_empty_company_fields(
    brief: BidBrief,
    *profiles: BidBrief | dict | None,
) -> tuple[BidBrief, list[str]]:
    """空的公司/法人字段只从已选同一公司的资料回填，缺失保持为空。"""
    data = brief.model_dump()
    applied: list[str] = []
    sources: list[dict[str, Any]] = []
    for profile in profiles:
        if profile is None:
            continue
        if isinstance(profile, BidBrief):
            sources.append(profile.model_dump())
        elif isinstance(profile, dict):
            sources.append(profile)
    from api.services.tenders.company_identity import same_company

    selected = (brief.bidderName or "").strip()
    if not selected:
        selected = next(
            (str(p.get("bidderName") or "").strip() for p in sources if p.get("bidderName")), ""
        )
    sources = [p for p in sources if same_company(p.get("bidderName"), selected)]
    for key in COMPANY_FIELD_KEYS:
        if str(data.get(key) or "").strip():
            continue
        for src in sources:
            value = src.get(key)
            if value is None:
                continue
            text = str(value).strip()
            if not text or _looks_like_other_bidder(text, key):
                continue
            data[key] = text
            field_source = (src.get("companyFieldSources") or {}).get(key)
            if field_source:
                data["companyFieldSources"][key] = field_source
            applied.append(key)
            break
    data["bidderName"] = selected
    if selected and "bidderName" not in applied and not (brief.bidderName or "").strip():
        applied.append("bidderName")
    return BidBrief.model_validate(data), applied


def deviation_lines_from_payload(patch: dict[str, Any]) -> list[DeviationLine]:
    raw = patch.get("deviationLines")
    if not isinstance(raw, list):
        return []
    out: list[DeviationLine] = []
    for i, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            continue
        requirement = str(item.get("requirement") or item.get("req") or "").strip()
        if not requirement:
            continue
        response = str(item.get("response") or item.get("reply") or "").strip()
        deviation = str(item.get("deviation") or "").strip()
        seq = str(item.get("seq") or i).strip() or str(i)
        out.append(
            DeviationLine(seq=seq, requirement=requirement, response=response, deviation=deviation)
        )
    return out[:20]


def performance_lines_from_payload(patch: dict[str, Any]) -> list[PerformanceLine]:
    from api.services.tenders.performance import performance_from_dict, rank_performance_lines

    raw = patch.get("performanceLines")
    if not isinstance(raw, list):
        return []
    out: list[PerformanceLine] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        line = performance_from_dict(item, allow_client_title=False)
        if line is None:
            continue
        out.append(line)
    return rank_performance_lines(out)[:8]


def merge_performance_lines(
    primary: list[PerformanceLine],
    extra: list[PerformanceLine],
    requirement=None,
    *,
    preserve_flags: bool = False,
) -> list[PerformanceLine]:
    from api.services.tenders.performance import (
        apply_include_in_bid,
        is_weak_title,
        line_name_key,
        rank_performance_lines,
    )

    out: list[PerformanceLine] = []
    seen: set[str] = set()
    preserve: dict[str, bool] = {}
    for item in list(primary or []) + list(extra or []):
        name = (item.projectName or "").strip()
        if not name or is_weak_title(name):
            continue
        key = line_name_key(name)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    if preserve_flags:
        for item in primary or []:
            name = (item.projectName or "").strip()
            if not name or is_weak_title(name):
                continue
            preserve[line_name_key(name)] = bool(getattr(item, "includeInBid", True))
    ranked = rank_performance_lines(out, requirement=requirement)[:8]
    return apply_include_in_bid(ranked, requirement, preserve=preserve if preserve_flags else None)


def _line_field(line: object, key: str) -> str:
    if isinstance(line, dict):
        return str(line.get(key) or "").strip()
    return str(getattr(line, key, None) or "").strip()


def deviation_lines_from_quote(lines: list) -> list[DeviationLine]:
    out: list[DeviationLine] = []
    for i, line in enumerate(lines or [], start=1):
        name = _line_field(line, "name")
        spec = _line_field(line, "spec")
        if not name and not spec:
            continue
        if name and spec:
            requirement = f"{name}\n{spec}"
        else:
            requirement = name or spec
        out.append(
            DeviationLine(
                seq=str(i),
                requirement=requirement,
                response="【待响应】",
                deviation="待确认",
            )
        )
    return out


def slots_from_payload(
    patch: dict[str, Any],
    *,
    catalog: list[PlaceholderItem] | None = None,
) -> list[PlaceholderItem]:
    from api.services.tenders.match import slots_from_materials, split_invitation_materials

    mapped, missing = split_invitation_materials(patch, catalog)
    return slots_from_materials(mapped, missing)


def notes_from_payload(patch: dict[str, Any]) -> list[str]:
    raw = patch.get("notes")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text:
            out.append(text)
    return out


_YUAN_NUM = r"([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{1,2})?|[0-9]+(?:\.[0-9]{1,2})?)"


def apply_invite_letter_fields(
    brief: BidBrief,
    invitation: str,
    *,
    file_name: str = "",
) -> BidBrief:
    """从招标书正文抽工期/有效期/控制价栏目，各标通用，不改投标人。"""
    text = invitation or ""
    data = brief.model_dump()

    def _days(pat: str) -> int | None:
        hit = re.search(pat, text)
        if not hit:
            return None
        n = int(hit.group(1))
        return n if 1 <= n <= 3650 else None

    duration = _days(r"(?:计划工期|施工工期|工期|交货期)[^\d]{0,8}(\d{1,4})\s*(?:日历天|天)")
    if duration:
        data["deliveryDays"] = duration
    valid = _days(r"投标有效期[^\d]{0,8}(\d{1,4})\s*(?:日历天|天)")
    if valid:
        cur = int(data.get("bidValidityDays") or 0)
        data["bidValidityDays"] = max(cur, valid) if cur else valid
    q = re.search(r"质量(?:要求|标准)[：:为是]?\s*([合格优良优质][^\s，。；;]{0,10})", text)
    if q:
        data["quality"] = q.group(1).strip()

    def _yuan(*labels: str) -> float | None:
        for lab in labels:
            m = re.search(
                lab + r"[^\d万¥￥]{0,16}(?:人民币)?[¥￥]?\s*" + _YUAN_NUM + r"\s*元",
                text,
            )
            if m:
                return float(m.group(1).replace(",", ""))
            m2 = re.search(lab + r"[^\d]{0,12}(\d+(?:\.\d+)?)\s*万元", text)
            if m2:
                return float(m2.group(1)) * 10000
        return None

    mapping = (
        ("controlPriceYuan", ("招标控制价", "最高投标限价")),
        ("safetyFeeYuan", ("安全生产措施费", "安全文明施工费")),
        ("provisionalYuan", ("暂列金额",)),
        ("primeCostYuan", ("专业工程暂估价",)),
        ("bidBondYuan", ("投标保证金",)),
    )
    for key, labels in mapping:
        if data.get(key) is not None:
            continue
        val = _yuan(*labels)
        if val is not None and val >= 0:
            data[key] = val
    pm = re.search(r"项目经理[：:]\s*([\u4e00-\u9fff]{2,4})", text)
    if pm and not str(data.get("pmName") or "").strip():
        from api.services.tenders.outline import _clean_pm_name

        name = _clean_pm_name(pm.group(1))
        if name:
            data["pmName"] = name
    cert = re.search(r"(?:注册证号|证书编号)[：:]\s*([A-Za-z0-9\-_]{6,32})", text)
    if cert and not str(data.get("pmCertNo") or "").strip():
        data["pmCertNo"] = cert.group(1)
    _fill_project_facts(data, text, file_name=file_name)
    defect = re.search(r"缺陷责任期[^\d]{0,10}(\d{1,3})\s*(个月|月|年|日历天)", text)
    if defect and not str(data.get("defectPeriod") or "").strip():
        data["defectPeriod"] = defect.group(1) + defect.group(2)
    pct = re.search(r"履约担保(?:金|金额)?[^\d%]{0,16}(\d+(?:\.\d+)?)\s*%", text)
    if pct and not str(data.get("perfBond") or "").strip():
        data["perfBond"] = f"中标合同价的{pct.group(1)}%"
    elif not str(data.get("perfBond") or "").strip():
        bond = _yuan("履约担保金额", "履约保证金")
        if bond is not None and bond >= 0:
            from api.services.tenders.money import rmb_pair

            data["perfBond"] = rmb_pair(bond)
    return BidBrief.model_validate(data)


_PROJECT_NAME = re.compile(r"(?:招标)?项目名称\s*[：:]\s*([^\n；;]{4,80})")
_TENDERER = re.compile(
    r"招标人(?:名称)?\s*[：:为]\s*"
    r"([\u4e00-\u9fffA-Za-z0-9（）()·]{4,40}?(?:公司|局|中心|委员会|集团|大学|医院))"
)
_BID_SCOPE = re.compile(
    r"招标范围\s*[：:]\s*(.+?)(?=\s*2\.\d|\s*1\.\d\.\d|\s*计划工期|\s*合同估算价|\Z)",
    re.S,
)


_FACT_LABELS = frozenset(
    {
        "项目名称",
        "采购项目名称",
        "招标项目名称",
        "工程名称",
        "采购人",
        "采购人名称",
        "招标人",
        "招标人名称",
        "采购单位",
        "采购单位名称",
        "询价人",
        "询价单位",
        "项目单位",
        "招标编号",
        "采购编号",
        "询价编号",
        "项目编号",
        "待填写",
        "待填",
    }
)
_DOCUMENT_TITLE_END = re.compile(
    r"(?:采购询价(?:文件|函)|询价采购文件|采购文件|采购公告|询价文件|询价函|询价公告|"
    r"招标文件|招标公告|竞争性谈判文件|竞争性磋商文件|比选文件)"
    r"(?:[（(](?:发出版|发布版|定稿版|最终版|修订版)[^（）()\n]{0,40}[)）])?\s*$"
)


def _missing_project_fact(value: Any) -> bool:
    raw = re.sub(r"\s+", "", str(value or ""))
    if not raw or raw.strip("（）()【】[]《》<>：:_—-….") in _FACT_LABELS:
        return True
    if re.fullmatch(r"[_—\-….]+|[xX×]{2,}", raw):
        return True
    return bool(
        re.search(
            r"[（(【\[]\s*(?:项目名称|采购项目名称|采购人名称|招标人名称|采购人|招标人|"
            r"招标编号|采购编号|询价编号)\s*[)）】\]]",
            raw,
        )
    )


def _project_name_candidate(value: str) -> str:
    name = re.sub(r"\s+", "", value).strip('，,。；;《》"“”')
    if len(name) < 6 or len(name) > 400 or _missing_project_fact(name):
        return ""
    if any(word in name for word in ("由招标人", "示范文本", "请填写", "以下简称", "详见附件")):
        return ""
    if re.match(r"^(?:采购人|招标人|采购单位|询价单位|项目单位|采购编号|招标编号)[:：|]", name):
        return ""
    if name in {"项目名称", "建设项目", "采购项目", "采购询价文件", "招标文件", "订货技术要求"}:
        return ""
    return name


def _project_from_title(value: str) -> str:
    name = _DOCUMENT_TITLE_END.sub("", value.strip()).strip(" -_—：:")
    name = _project_name_candidate(name)
    return name if re.search(r"项目|工程|采购|系统|设备|建设", name) else ""


def _project_from_cover(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()][:60]
    for index, line in enumerate(lines):
        if re.match(r"^(?:第[一二三四五六七八九十0-9]+[章部分]|总目录|目录$)", line):
            break
        if not _DOCUMENT_TITLE_END.search(line):
            continue
        inline = _project_from_title(line)
        if inline:
            return inline
        # 封面常把项目名、包号和“采购询价函”写成相邻的三个段落。
        for start in range(index - 1, max(-1, index - 6), -1):
            if not re.search(r"项目|工程", lines[start]) or not _project_name_candidate(
                lines[start]
            ):
                continue
            if re.search(r"[：:|。；;]|招标人|采购人|项目单位", lines[start]):
                continue
            pieces = [lines[start]]
            for tail in lines[start + 1 : index]:
                if re.match(r"^(?:包[一二三四五六七八九十百0-9]+|第.+包|标段)", tail):
                    pieces.append(tail)
            candidate = _project_from_title("".join(pieces))
            if candidate:
                return candidate
    return ""


def _project_from_attachment(text: str) -> str:
    candidates = set()
    for match in re.finditer(
        r"《([^》\n]{6,400}?)(?:订货技术要求|采购技术要求|技术规格书)》",
        text,
    ):
        context = text[max(0, match.start() - 50) : match.start()]
        if not re.search(r"附件|详见|祥见|本项目|本次采购", context):
            continue
        if re.search(r"类似业绩|历史项目|往年项目", context):
            continue
        candidate = _project_from_title(match.group(1))
        if candidate:
            candidates.add(candidate)
    return next(iter(candidates)) if len(candidates) == 1 else ""


def _project_from_filename(file_name: str) -> str:
    name = Path(file_name.replace("\\", "/")).name
    if Path(name).suffix.lower() in {".doc", ".docx"}:
        name = name[: -len(Path(name).suffix)]
    # 无项目语义的随机落盘 ID 和通用“询价文件”不能当项目名称。
    if not _DOCUMENT_TITLE_END.search(name):
        return ""
    return _project_from_title(name)


def _fill_project_facts(data: dict, text: str, *, file_name: str = "") -> None:
    """模型没抽出时，从招标公告和投标人须知里补项目名称、招标人、编号、招标范围。"""
    for key in ("projectName", "tenderer", "tenderNo"):
        if _missing_project_fact(data.get(key)):
            data[key] = ""
    if not data.get("projectName"):
        for hit in _PROJECT_NAME.finditer(text or ""):
            if text[max(0, hit.start() - 2) : hit.start()] in {"采购", "询价"}:
                continue
            name = re.sub(r"\s+", "", hit.group(1)).strip("，,。")
            if not _project_name_candidate(name) or "示范" in name or "由招标人" in name:
                continue
            data["projectName"] = name
            break
    if not data.get("projectName"):
        for hit in re.finditer(
            r"(?:采购项目名称|询价项目名称|采购名称|询价名称)\s*[:：|]\s*([^\n；;|]{6,400})",
            text,
        ):
            name = _project_name_candidate(hit.group(1))
            if name:
                data["projectName"] = name
                break
    if not data.get("projectName"):
        data["projectName"] = (
            _project_from_cover(text)
            or _project_from_attachment(text)
            or _project_from_filename(file_name)
        )
    if not str(data.get("tenderer") or "").strip():
        for hit in _TENDERER.finditer(text or ""):
            if not _missing_project_fact(hit.group(1)):
                data["tenderer"] = re.sub(r"\s+", "", hit.group(1))
                break
    if not data.get("tenderer"):
        labels = (
            r"采购人(?:名称)?|采购单位(?:名称)?|询价人(?:名称)?|询价单位(?:名称)?|"
            r"项目单位[（(](?:即)?(?:采购人|询价人)[)）]"
        )
        for hit in re.finditer(rf"(?:{labels})\s*[:：|]\s*([^\n；;|]{{4,160}})", text):
            org = re.split(
                r"\s+(?:地址|联系人|联系电话|采购编号|询价编号)\s*[:：]",
                hit.group(1),
            )[0]
            org = re.sub(r"[（(](?:盖章|盖单位章)[)）].*$", "", org)
            org = re.sub(r"\s+", "", org).strip("，,。")
            if not _missing_project_fact(org):
                data["tenderer"] = org
                break
    if not str(data.get("tenderNo") or "").strip():
        from api.services.tenders.format_rules import extract_tender_no

        no = extract_tender_no(text or "")
        if no and not _missing_project_fact(no):
            data["tenderNo"] = no
        else:
            for hit in re.finditer(
                r"(?:询价(?:文件|项目)?编号|采购项目编号)\s*[:：为|]?\s*"
                r"([A-Za-z0-9][A-Za-z0-9\-_/]{2,63})",
                text,
            ):
                if not _missing_project_fact(hit.group(1)):
                    data["tenderNo"] = hit.group(1)
                    break
    if not str(data.get("bidContent") or "").strip():
        hit = _BID_SCOPE.search(text or "")
        if hit:
            body = re.sub(r"\[第\s*\d+\s*页\]", "", hit.group(1))
            body = re.sub(r"(?m)^-\d{1,4}-$", "", body)
            body = re.sub(r"\s+", "", body).strip("；;，,。")
            if len(body) >= 8:
                data["bidContent"] = body[:400]


@dataclass
class _Invitation:
    """路径与原名按上传顺序对应，首份文件决定邀请书 ID。"""

    names: list[str | None]
    paths: list[Path]
    text: str
    invitation_id: str
    page_count: int
    ocr_pages: int
    ocr_capped: bool
    max_ocr: int

    @property
    def path(self) -> Path:
        return self.paths[0]


@dataclass
class _Quotes:
    names: list[str | None]
    warnings: list[str]
    path: Path | None = None
    merged_sheet: QuoteSheet | None = None
    merged_names: list[str] = field(default_factory=list)

    @property
    def first_name(self) -> str | None:
        return self.names[0] if self.names else None


def _uploads(value: UploadFile | list[UploadFile] | None) -> list[UploadFile]:
    if isinstance(value, list | tuple):
        return list(value)
    return [value] if value is not None else []


def _validate_uploads(
    uploads: list[UploadFile], quotes: list[UploadFile], quote_record_ids: list[str] | None
) -> None:
    if not uploads or len(uploads) > 5 or len(quotes) > 5:
        raise AppError(
            ErrorCode.VALIDATION, "请上传 1–5 份邀请书，报价清单最多 5 份", status_code=422
        )
    if quotes and quote_record_ids:
        raise AppError(ErrorCode.VALIDATION, "报价清单与报价记录不能同时选择", status_code=422)


async def _read_invitation(uploads: list[UploadFile]) -> _Invitation:
    """逐份校验正文，任何一份失败都阻断解析。全部通过后才发布合并正文和来源清单。"""
    from api.services.tenders.invitation_attachment import save_sources

    max_ocr = max(0, int(get_settings().ocr_max_pages))
    texts: list[str] = []
    paths: list[Path] = []
    used = page_count = 0
    capped = False
    for item in uploads:
        try:
            saved = await _save_invitation(item)
            # 单文件沿用解析器默认设置，多文件共享本次请求的 OCR 额度。
            kwargs = {"ocr_budget": max(0, max_ocr - used)} if len(uploads) > 1 else {}
            part = await extract_text_from_file(
                saved, ext=saved.suffix.lower().lstrip("."), **kwargs
            )
            text = (part.text or "").strip()
            if len(text) < 20:
                raise ValueError("邀请书解析正文过短，请换可检索的 Word（.doc / .docx）")
        except Exception as exc:
            raise AppError(
                ErrorCode.VALIDATION, f"邀请书《{item.filename}》解析失败：{exc}", status_code=422
            ) from exc
        paths.append(saved)
        texts.append(text)
        page_count += int(getattr(part, "page_count", 0) or 0)
        used += int(getattr(part, "ocr_pages", 0) or 0)
        capped = capped or bool(getattr(part, "ocr_capped", False))

    names = [item.filename for item in uploads]
    text = "\n\n".join(texts)
    invitation_id = save_invitation_text(text, stem=paths[0].stem)
    save_sources(invitation_id, paths, [name or "" for name in names], texts)
    return _Invitation(
        names=names,
        paths=paths,
        text=text,
        invitation_id=invitation_id,
        page_count=page_count,
        ocr_pages=used,
        ocr_capped=capped or (len(uploads) > 1 and used >= max_ocr),
        max_ocr=max_ocr,
    )


async def _prepare_quotes(uploads: list[UploadFile]) -> _Quotes:
    """报价允许单份失败。单文件留到表单就绪后解析，多文件先按表头合并。"""
    from api.services.tenders.quote import merge_quote_files

    quotes = _Quotes(names=[item.filename for item in uploads], warnings=[])
    saved = []
    for item in uploads:
        try:
            saved.append((await _save_upload(item), item.filename or ""))
        except Exception as exc:
            quotes.warnings.append(f"报价清单《{item.filename}》已跳过：{exc}")
    if len(uploads) > 1:
        quotes.merged_sheet, warnings, quotes.merged_names = merge_quote_files(saved)
        quotes.warnings.extend(warnings)
    elif saved:
        quotes.path = saved[0][0]
    return quotes


async def _extract_fields(
    invitation: str, bidder_name: str, client: LLMClient, tracker: PerformanceTracker
) -> dict[str, Any]:
    """只发送本次邀请书原文和选定的投标人。资料名称在本地映射。"""
    from api.services.tenders.extract_chunks_optimized import extract_chunks, split_invitation

    system_prompt = (
        get_prompt("extract_system_optimized")
        + "\nReturn exact source material titles; catalog key mapping is performed locally "
        "against the complete catalog. Never omit unknown materials."
        "\nAlso return materialReviewComplete (boolean) and materialIntents (array). "
        "Review ALL text for mandatory, conditional or implied submission requirements. "
        "Each materialIntents item must have title, evidence (exact verbatim source clause), "
        "section (source parent heading), optional key, condition and mode "
        "(attachment/form/statement). Include unfamiliar materials. "
        "Set materialReviewComplete=true only after reviewing this entire block. "
        "These fields are required even when materialIntents is empty."
        "\nBidder: " + bidder_name
    )
    with tracker.track("llm_extract"):
        patch = await extract_chunks(
            invitation,
            client,
            system_prompt,
            lambda text: text,
            parse_extract_payload,
            enable_json_mode=True,
        )
        tracker.metrics.llm_chunk_count = len(split_invitation(invitation))
    return patch


async def _prepare_brief(
    db: AsyncSession,
    source: _Invitation,
    current: BidBrief | None,
    patch: dict[str, Any],
    tracker: PerformanceTracker,
    *,
    persist_library: bool,
    created_by: int | None,
) -> tuple[BidBrief, list[str], InvitationMaterials]:
    """项目事实按模型与原文规则合并，投标人资料只补同一公司尚未填写的字段。"""
    from api.services.tenders.library_kb import (
        catalog_placeholders,
        list_library_items,
        persist_parsed_materials,
    )

    brief, filled = apply_extract_patch(current or default_brief(), patch)
    brief = apply_invite_letter_fields(brief, source.text, file_name=source.names[0] or "")
    brief.invitationId = source.invitation_id
    brief.bidTableImportId = ""

    # 同一 AsyncSession 上的查询必须串行执行。模型返回后重新获取当前资料库。
    with tracker.track("db_query"):
        company_profile = await latest_company_profile(db, bidder_name=brief.bidderName)
        catalog = await catalog_placeholders(db)
        catalog_rows = await list_library_items(db)

    brief, company_filled = fill_empty_company_fields(brief, current, company_profile)
    for key in company_filled:
        if key not in filled:
            filled.append(key)
    extras = slots_from_payload(patch, catalog=catalog)
    before_keys = {item.key for item in catalog if item.key}

    if persist_library:
        with tracker.track("db_query"):
            extras = await persist_parsed_materials(db, extras, created_by=created_by)
            # 兼容资料规范化后的 key，同时保留处理前的真实文件数量。
            catalog = await catalog_placeholders(db)

    created_keys = [item.key for item in extras if item.key and item.key not in before_keys]
    materials = InvitationMaterials(
        catalog, catalog_rows, extras, created_keys, bool(brief.authEnabled)
    )
    return brief, filled, materials


def _apply_local_rules(
    brief: BidBrief,
    source: _Invitation,
    patch: dict[str, Any],
    structure: DocumentStructure,
    filled: list[str],
    tracker: PerformanceTracker,
) -> tuple[list[OutlineItem], list[str]]:
    """同一份文档结构用于编号和条款。原文中的否决项单独提取，避免去粘连时丢失。"""
    from api.services.tenders.classifier import (
        apply_bid_requirements,
        extract_requirements,
        extract_veto_requirements,
        merge_veto_requirements,
    )
    from api.services.tenders.document_parser import (
        extract_tender_no_from_structure,
        unmash_text_from_structure,
    )
    from api.services.tenders.format_rules import extract_document_format, extract_tender_no
    from api.services.tenders.performance import (
        extract_performance_requirement,
        merge_performance_requirement,
        requirement_from_payload,
    )

    invitation = source.text
    with tracker.track("outline_extract"):
        outline_items = read_outline(brief, source.path, invitation)
    with tracker.track("format_extract"):
        brief.documentFormat = extract_document_format(invitation)
        tender_no = extract_tender_no_from_structure(structure) or extract_tender_no(invitation)
    if tender_no and not _missing_project_fact(tender_no) and _missing_project_fact(brief.tenderNo):
        brief.tenderNo = tender_no
    for key in ("projectName", "tenderer", "tenderNo", "bidContent"):
        if str(getattr(brief, key, "") or "").strip() and key not in filled:
            filled.append(key)

    with tracker.track("performance_extract"):
        brief.performanceRequirement = merge_performance_requirement(
            extract_performance_requirement(invitation),
            requirement_from_payload(patch),
            invitation=invitation,
        )

    with tracker.track("requirements_extract"):
        unmashed_text = unmash_text_from_structure(structure)
        req_notes = apply_bid_requirements(
            brief,
            merge_veto_requirements(
                extract_requirements(unmashed_text),
                extract_veto_requirements(invitation),
            ),
        )
    return outline_items, req_notes


async def _apply_quotes(
    db: AsyncSession,
    brief: BidBrief,
    source: _Invitation,
    quotes: _Quotes,
    patch: dict[str, Any],
    filled: list[str],
    tracker: PerformanceTracker,
    *,
    created_by: int | None,
    quote_record_ids: list[str] | None,
) -> tuple[BidBrief, list[str]]:
    """报价仅取本次文件或当前用户选择的记录，缺失时由 _merge_quote 清除旧清单。"""
    with tracker.track("db_query"):
        quote_record_sheet = await _quote_record_sheet(db, created_by, quote_record_ids)

    quote_note, brief, quote_filled = _merge_quote(
        brief,
        patch,
        source.text,
        source.path,
        quotes.path,
        record_sheet=quote_record_sheet,
        file_sheet=quotes.merged_sheet,
        source_name=quotes.first_name if quotes.names else "",
    )
    if quote_filled:
        filled.append("quoteLines")
        if "bidPriceYuan" not in filled and brief.bidPriceYuan > 0:
            filled.append("bidPriceYuan")
    return brief, quote_note


async def _supplement_format(
    db: AsyncSession,
    brief: BidBrief,
    invitation: str,
    outline_items: list[OutlineItem],
    kb_ids: list[str],
    kb_hits: list[dict[str, Any]],
    tracker: PerformanceTracker,
) -> tuple[list[OutlineItem], list[str]]:
    """先采用本标表头，缺少格式章时才检索知识库的格式建议。"""
    from api.services.tenders.outline import has_invite_format_chapter
    from api.services.tenders.tables import apply_format_table_headers

    chapter = brief.outlineChapter
    notes = apply_format_table_headers(brief)
    if kb_ids and not has_invite_format_chapter(chapter):
        with tracker.track("kb_recall"):
            fmt_hits, fmt_err = await _recall_knowledge(
                db,
                invitation,
                kb_ids or [],
                query=_KB_FORMAT_QUERY,
                quiet=True,
                bidder_name=brief.bidderName,
            )
        notes.extend(fmt_err)
        notes.extend(apply_kb_format_suggestions(brief, chapter, fmt_hits or kb_hits))
        outline_items = list(brief.outlineItems or [])
    return outline_items, notes


async def _supplement_performance(
    db: AsyncSession, brief: BidBrief, filled: list[str], tracker: PerformanceTracker
) -> list[str]:
    """先按本标门槛筛选公司业绩，再补齐待填行并说明未满足的条件。"""
    from api.services.tenders.library_kb import performance_from_library
    from api.services.tenders.performance import (
        format_requirement,
        pad_performance_placeholders,
        performance_match_issues,
    )

    with tracker.track("db_query"):
        lib_perf = (
            await performance_from_library(db, extract_missing=False, bidder_name=brief.bidderName)
            if brief.bidderName
            else []
        )
    if lib_perf or brief.performanceLines:
        brief.performanceLines = merge_performance_lines(
            brief.performanceLines,
            lib_perf,
            requirement=brief.performanceRequirement,
        )
    brief.performanceLines = pad_performance_placeholders(
        brief.performanceLines,
        brief.performanceRequirement,
    )
    if brief.performanceLines and "performanceLines" not in filled:
        filled.append("performanceLines")

    notes: list[str] = []
    req_label = format_requirement(brief.performanceRequirement)
    if lib_perf:
        selected = sum(1 for row in brief.performanceLines if getattr(row, "includeInBid", True))
        if req_label:
            notes.append(
                f"类似业绩已从资料库合同/发票识别，已按招标门槛预选 {selected} 条写入本标；"
                "不符项仍在表中可勾选。资料库原件未改。"
            )
        else:
            notes.append(
                "类似业绩已从资料库合同/发票识别；未抽出本标门槛，表中业绩均列入本标，可自行勾选。"
            )
    if req_label:
        notes.append(f"招标业绩要求：{req_label}")
        notes.extend(performance_match_issues(brief.performanceLines, brief.performanceRequirement))
    else:
        notes.append("未从招标书抽出类似业绩门槛（同类/金额/数量），表中业绩仅供核对，未按本标筛选")
    return notes


def _field_notes(source: _Invitation, filled: list[str], notes: list[str]) -> list[str]:
    """前端按顺序展示提示，回填摘要和 OCR 限额优先。"""
    max_ocr = source.max_ocr
    if source.ocr_capped:
        notes.insert(
            0,
            f"上传文件合计 {source.page_count or '?'} 页，OCR 已达上限 {max_ocr} 页"
            f"（实际识别 {source.ocr_pages} 页）。未识别页未进入抽取，"
            "可提高 OCR_MAX_PAGES 后重试。",
        )
    elif source.ocr_pages:
        notes.insert(
            0,
            f"邀请书已 OCR {source.ocr_pages} 页（共 {source.page_count or source.ocr_pages} 页）",
        )
    if not filled:
        notes.append("模型未抽出可写入表单的字段，请核对邀请书是否为可选中的文字稿，并手工填写")
    else:
        notes.insert(0, "已根据邀请书回填：" + "、".join(_label(k) for k in filled))
    return notes


async def _finish_brief(
    db: AsyncSession,
    brief: BidBrief,
    source: _Invitation,
    quotes: _Quotes,
    notes: list[str],
    tracker: PerformanceTracker,
    *,
    volume_locked: bool,
) -> tuple[BidBrief, dict[str, str]]:
    """分册建议不得覆盖用户锁定的卷别，代理人仅作为下一步选择提示。"""
    from api.services.tenders.classifier import apply_volume_binding
    from api.services.tenders.format_rules import format_brief_notes
    from api.services.tenders.library_kb import legal_persons_from_library

    if brief.authNeed == "required":
        notes.append("招标书写了须授权委托；默认法人自签，要用委托人请打开「启用授权委托」")
    elif brief.authNeed == "optional":
        notes.append("招标书有授权委托书格式；未打开「启用授权委托」则跳过该页")

    with tracker.track("db_query"):
        persons = await legal_persons_from_library(db, extract_missing=True)
    if len(persons) > 1:
        names = "、".join((item.get("name") or item.get("idNo") or "") for item in persons[:6])
        notes.append(
            f"资料库有 {len(persons)} 位法定代表人（{names}），"
            "请在下一步下拉选择本标使用的人和身份证"
        )
    elif len(persons) == 1:
        who = persons[0].get("name") or persons[0].get("idNo") or ""
        notes.append(f"资料库已识别法定代表人 {who}，下一步可核对；生成时只贴这一人的身份证正反面")
    notes.extend(format_brief_notes(brief.documentFormat))

    brief = apply_volume_binding(brief, source.text, keep_volume=volume_locked)
    if (brief.volumeNote or "").strip():
        notes.append(brief.volumeNote)

    notes.extend(quotes.warnings)
    if quotes.merged_sheet is not None:
        notes.append(
            f"已合并 {len(quotes.merged_names)} 份报价清单（主文件：{quotes.merged_names[0]}）"
        )
    if len(source.names) > 1:
        notes.append(f"已合并 {len(source.names)} 份文件（主文件：{source.names[0]}）")

    with tracker.track("db_query"):
        agent_hint = await latest_agent_profile(db, bidder_name=brief.bidderName)
    return brief, agent_hint


def _parse_result(
    brief: BidBrief,
    source: _Invitation,
    quotes: _Quotes,
    filled: list[str],
    reviewed: ReviewedMaterials,
    kb_hits: list[dict[str, Any]],
    agent_hint: dict[str, str],
) -> dict[str, Any]:
    """保持通用版和工作台共用的返回字段，以及预览长度和文件名回退规则。"""
    invitation = source.text
    preview = invitation[:1200] + ("…" if len(invitation) > 1200 else "")
    return {
        "brief": brief.model_dump(),
        "filledKeys": filled,
        "notes": reviewed.notes,
        "placeholders": [item.model_dump() for item in reviewed.slots],
        "requiredSlotKeys": brief.requiredSlotKeys,
        "includeSlotKeys": brief.includeSlotKeys,
        "attachmentMatch": reviewed.attachment_match,
        "fileNames": source.names,
        "quoteFileNames": quotes.names,
        "fileName": source.names[0] or source.path.name,
        "quoteFileName": quotes.first_name,
        "charCount": len(invitation),
        "pageCount": source.page_count,
        "ocrPages": source.ocr_pages,
        "ocrCapped": source.ocr_capped,
        "ocrMaxPages": source.max_ocr,
        "preview": preview,
        "knowledgeHits": kb_hits,
        "agentHint": agent_hint,
    }


async def parse_invitation(
    db: AsyncSession,
    upload: UploadFile | list[UploadFile],
    *,
    kb_ids: list[str] | None = None,
    current: BidBrief | None = None,
    quote_upload: UploadFile | list[UploadFile] | None = None,
    quote_record_ids: list[str] | None = None,
    created_by: int | None = None,
    persist_library: bool = True,
    volume_locked: bool = False,
) -> dict[str, Any]:
    """解析一次上传。文件、项目字段、格式和资料按依赖顺序处理，最后统一返回。"""
    from api.services.tenders.document_parser import parse_document_structure
    from api.services.tenders.library_kb import catalog_placeholders

    tracker = PerformanceTracker()
    tracker.start_total()
    uploads, quote_uploads = _uploads(upload), _uploads(quote_upload)
    _validate_uploads(uploads, quote_uploads, quote_record_ids)
    source = await _read_invitation(uploads)
    quotes = await _prepare_quotes(quote_uploads)

    bidder_name = current.bidderName if current else ""
    kb_hits, kb_notes = await _recall_knowledge(
        db, source.text, kb_ids or [], bidder_name=bidder_name
    )
    if contains_foreign_bidder(source.text, bidder_name):
        kb_notes = [
            "正文出现其他公司名称，请确认上传的是甲方邀请书/招标文件，而不是他人已填的投标书",
            *kb_notes,
        ]

    # 首次访问目录可能初始化资料库。保留在调用模型之前，避免失败后才发现资料不可用。
    await catalog_placeholders(db)
    tracker.set_context(len(source.text), source.names[0] or "")
    client = await build_llm_client(db, "fast")
    patch = await _extract_fields(source.text, bidder_name, client, tracker)
    with tracker.track("document_parse"):
        structure = parse_document_structure(source.text)

    brief, filled, materials = await _prepare_brief(
        db,
        source,
        current,
        patch,
        tracker,
        persist_library=persist_library,
        created_by=created_by,
    )
    outline, req_notes = _apply_local_rules(brief, source, patch, structure, filled, tracker)
    materials.apply_candidates(brief)

    brief, quote_notes = await _apply_quotes(
        db,
        brief,
        source,
        quotes,
        patch,
        filled,
        tracker,
        created_by=created_by,
        quote_record_ids=quote_record_ids,
    )
    outline, format_notes = await _supplement_format(
        db, brief, source.text, outline, kb_ids or [], kb_hits, tracker
    )
    performance_notes = await _supplement_performance(db, brief, filled, tracker)
    with tracker.track("materials_match"):
        previous_notes = materials.bind_candidates(brief, source.text)

    notes = _field_notes(
        source,
        filled,
        [
            *kb_notes,
            *notes_from_payload(patch),
            *quote_notes,
            *format_notes,
            *req_notes,
            *performance_notes,
        ],
    )
    notes.extend(await prepare_format_preview(brief, source.paths))
    notes.extend(outline_notes(brief, outline))

    reviewed = await review_materials(
        db,
        brief,
        materials,
        text=source.text,
        path=source.path,
        client=client,
        patch=patch,
        previous_notes=previous_notes,
        notes=notes,
        tracker=tracker,
    )
    brief, agent_hint = await _finish_brief(
        db, brief, source, quotes, reviewed.notes, tracker, volume_locked=volume_locked
    )
    tracker.finish_total()
    tracker.log_summary()
    return _parse_result(brief, source, quotes, filled, reviewed, kb_hits, agent_hint)


def _label(key: str) -> str:
    return {
        "projectName": "项目名称",
        "tenderer": "招标人",
        "bidContent": "投标内容",
        "quality": "质量",
        "deliveryDays": "供货期",
        "warrantyYears": "质保期",
        "bidValidityDays": "投标有效期",
        "bidPriceYuan": "投标总价",
        "prepaidPct": "预付款",
        "arrivalPct": "到货款",
        "settlementPct": "结算款",
        "warrantyPct": "质保金",
        "extraNote": "需要说明的问题",
        "controlPriceYuan": "招标控制价",
        "safetyFeeYuan": "安全生产措施费",
        "provisionalYuan": "暂列金额",
        "primeCostYuan": "专业工程暂估价",
        "bidBondYuan": "投标保证金",
        "pmName": "项目经理",
        "quoteLines": "分项工程量",
        "deviationLines": "技术偏差",
        "performanceLines": "类似业绩",
        "performanceRequirement": "业绩门槛",
        "factoryRole": "原厂角色",
        "constructionPlan": "施工方案",
        "layoutPlan": "平面布置",
        "powerPlan": "配电方案",
        "omPlan": "运维方案",
        "schedulePlan": "工期安排",
        "techPlanNote": "技术方案说明",
        "bidderName": "投标人全称",
        "bidderAddress": "地址",
        "bidderPhone": "电话",
        "bidderEmail": "邮箱",
        "foundedDate": "成立日期",
        "legalPersonName": "法人姓名",
        "legalPersonAge": "年龄",
        "legalPersonIdNo": "法人身份证号",
        "legalPersonTitle": "职务",
    }.get(key, key)


def _looks_like_other_bidder(text: str, key: str) -> bool:
    if key != "tenderer" and contains_foreign_bidder(text):
        return True
    return False


def _user_prompt(
    invitation: str,
    kb_hits: list[dict[str, Any]],
    catalog_rows: list[dict[str, Any]] | None = None,
    playbooks: list | None = None,
    *,
    bidder_name: str = "",
) -> str:
    body = invitation
    parts = [
        "投标人（以本次 brief 的 bidderName 为准，不得从招标范例替换）："
        f"{bidder_name or '【待补充】'}",
        "请阅读邀请书正文并抽出 JSON。",
        "",
        "【邀请书正文】",
        body,
    ]
    if catalog_rows:
        from api.services.tenders.library_kb import catalog_prompt_lines

        parts.append("")
        parts.append("【投标资料库清单·能等价映射则复用 key；未知资料保留名称和原文，不得遗漏】")
        parts.append(catalog_prompt_lines([{**row, "hint": ""} for row in catalog_rows]))
    history_block = playbooks_prompt_block((playbooks or [])[:2])
    if history_block:
        parts.append("")
        parts.append(history_block)
    safe_hits = [
        hit
        for hit in (kb_hits or [])
        if not should_skip_kb_retrieval(
            name=str(hit.get("name") or ""),
            bidder_name=bidder_name,
            content=str(hit.get("content") or ""),
            tags=hit.get("tags") if isinstance(hit.get("tags"), list) else None,
        )
    ]
    if safe_hits:
        parts.append("")
        parts.append("【知识库摘录·仅对照资格条款，禁止套用历史投标书或他司合同】")
        for hit in safe_hits[:2]:
            name = str(hit.get("name") or "资料")
            content = str(hit.get("content") or "").strip()[:1800]
            if content:
                parts.append(f"—— {name} ——\n{content}")
    return "\n".join(parts)


def apply_kb_format_suggestions(
    brief: BidBrief,
    chapter: str,
    clips: list[dict[str, Any]] | None,
) -> list[str]:
    """本标没有格式章时，用知识库摘录补目录标题和表头，不抄函/报价正文。"""
    from api.services.tenders.format_rules import extract_document_format
    from api.services.tenders.outline import (
        choose_layout_mode,
        has_invite_format_chapter,
        hydrate_tech_excerpts,
        titles_from_format_text,
    )
    from api.services.tenders.tables import extract_dev_headers, extract_quote_headers

    if has_invite_format_chapter(chapter):
        brief.layoutMode = "outline"
        brief.requirementsDriven = False
        return []
    parts: list[str] = []
    names: list[str] = []
    for hit in clips or []:
        text = str(hit.get("content") or "").strip()
        if not text:
            continue
        if should_skip_kb_retrieval(
            name=str(hit.get("name") or ""),
            bidder_name=brief.bidderName,
            content=text,
            tags=hit.get("tags") if isinstance(hit.get("tags"), list) else None,
        ):
            continue
        parts.append(text[:4000])
        label = str(hit.get("name") or "").strip()
        if label and label not in names:
            names.append(label)
    blob = "\n\n".join(parts)
    if not blob.strip():
        return []
    src = "、".join(names[:3]) if names else "知识库"
    notes: list[str] = []
    active = [item for item in (brief.outlineItems or []) if not item.skipped]
    if not active:
        items = titles_from_format_text(blob)
        if items:
            brief.outlineItems = hydrate_tech_excerpts(items)
            brief.layoutMode = choose_layout_mode(chapter, brief.outlineItems)
            notes.append(f"目录 {len(items)} 条来自知识库（{src}），请核对，不套用其中正文")
    if not any(str(h or "").strip() for h in (brief.quoteHeaders or [])):
        layout = extract_quote_headers(blob)
        if layout is not None:
            brief.quoteHeaders = list(layout.titles)
            brief.quoteRoles = list(layout.roles)
            notes.append("报价表表头来自知识库，请核对")
    if not any(str(h or "").strip() for h in (brief.techDevHeaders or [])):
        layout = extract_dev_headers(blob)
        if layout is not None:
            brief.techDevHeaders = list(layout.titles)
            notes.append("技术偏离表表头来自知识库，请核对")
    if not any(str(h or "").strip() for h in (brief.bizDevHeaders or [])):
        layout = extract_dev_headers(blob)
        if layout is not None:
            brief.bizDevHeaders = list(layout.titles)
            notes.append("商务偏离表表头来自知识库，请核对")
    fmt = brief.documentFormat
    if fmt is None or not fmt.specified:
        sug = extract_document_format(blob)
        if sug.specified:
            brief.documentFormat = sug
            notes.append("排版建议来自知识库，请核对")
    return notes


def _merge_quote(
    brief: BidBrief,
    patch: dict[str, Any],
    invitation: str,
    invite_path,
    quote_path,
    record_sheet=None,
    source_name: str = "",
    file_sheet=None,
) -> tuple[list[str], BidBrief, bool]:
    del patch, invitation, invite_path
    notes: list[str] = []
    from api.services.tenders.quote import quote_source_notes

    sheet = file_sheet
    if sheet is None and quote_path is not None:
        try:
            sheet = parse_quote_path(quote_path)
        except Exception as exc:
            notes.append(f"报价清单《{source_name or Path(quote_path).name}》已跳过：{exc}")
    source = "file" if sheet is not None else ""
    if sheet is None and record_sheet is not None:
        sheet = record_sheet
        source = "record"
    if sheet is None and quote_path is not None:
        notes.append(
            f"报价清单《{source_name or Path(quote_path).name}》未能按表格解析，"
            "已跳过，生成时不填写报价分项。"
        )
    if sheet is None:
        if quote_path is None:
            notes.append("未上传报价清单，生成时不填写报价分项。未采用模型或历史投标书中的台数。")
        if brief.quoteAutoPrice and float(brief.bidPriceYuan or 0) == float(
            brief.quoteSourceIncTax
        ):
            brief.bidPriceYuan = 0
            notes.append("已清空上次清单自动填入的总价，避免沿用其他项目报价")
        if brief.quoteLines:
            data = brief.model_dump()
            data["quoteLines"] = []
            data["quoteSource"] = ""
            data["quoteSourceIncTax"] = 0
            brief = BidBrief.model_validate(data)
            notes.append("已清空上次表单里的分项，避免沿用其他项目工程量")
        brief.quoteTitle = ""
        brief.quoteSource = ""
        brief.quoteSourceIncTax = 0
        brief.quoteHeaders = []
        brief.quoteRoles = []
        brief.quoteSourceName = source_name or ""
        brief.quoteSourceTitle = ""
        brief.quoteSourceProjects = []
        brief.quoteMatchStatus = ""
        brief.quoteMatchNote = ""
        brief.quoteAutoPrice = False
        return notes, brief, False
    before = float(brief.bidPriceYuan or 0)
    brief = attach_sheet(
        brief,
        sheet,
        source=source,
        source_name=source_name or (Path(quote_path).name if quote_path else "报价记录"),
    )
    notes.extend(quote_source_notes(brief))
    if brief.quoteMatchStatus == "unmatched":
        return notes, brief, False
    if source == "record":
        notes.append(
            f"已引用报价记录分项 {len(sheet.lines)} 项"
            f"（《{sheet.title}》，清单含税 {sheet.total_inc_tax}）"
        )
    else:
        notes.append(
            f"已解析分项 {len(sheet.lines)} 项（《{sheet.title}》，清单含税 {sheet.total_inc_tax}）"
        )
    if before <= 0 and brief.bidPriceYuan > 0:
        notes.append("投标总价已按清单含税合计填入，可按二次报价再改")
    return notes, brief, True


_INVITE_WORD = {".doc", ".docx"}


def invitation_word_ext(filename: str | None) -> str:
    name = (filename or "").replace("\\", "/").split("/")[-1].strip()
    ext = Path(name).suffix.lower()
    if ext not in _INVITE_WORD:
        raise AppError(
            ErrorCode.VALIDATION, f"《{filename}》投标邀请书只支持 .doc 和 .docx", status_code=422
        )
    return ext


async def _dump_upload(upload: UploadFile, dest: Path) -> None:
    max_bytes = 200 * 1024 * 1024
    size = 0
    try:
        with dest.open("wb") as fh:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise AppError(
                        ErrorCode.VALIDATION,
                        f"《{upload.filename}》单文件最大 200MB",
                        status_code=422,
                    )
                fh.write(chunk)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    if size <= 0:
        dest.unlink(missing_ok=True)
        raise AppError(ErrorCode.VALIDATION, "上传文件为空", status_code=422)


async def _save_upload(upload: UploadFile):
    filename = (upload.filename or "invitation.bin").replace("\\", "/").split("/")[-1]
    ext = assert_supported(sniff_extension(filename, upload.content_type))
    dest = tender_invitations_dir() / f"{uuid4().hex[:12]}.{ext}"
    await _dump_upload(upload, dest)
    return dest


def _doc_to_docx(src: Path, dest: Path) -> None:
    convert_doc_to_docx(src, dest)


async def _save_invitation(upload: UploadFile):
    ext = invitation_word_ext(upload.filename)
    if ext == ".docx":
        return await _save_upload(upload)
    raw = tender_invitations_dir() / f"{uuid4().hex[:12]}.doc"
    await _dump_upload(upload, raw)
    docx = raw.with_suffix(".docx")
    try:
        await asyncio.to_thread(_doc_to_docx, raw, docx)
    except Exception as exc:
        logger.warning("doc to docx failed file=%r: %s", upload.filename, exc)
        raw.unlink(missing_ok=True)
        docx.unlink(missing_ok=True)
        raise AppError(
            ErrorCode.VALIDATION,
            "旧版 .doc 打不开，请在 Word 里另存为 .docx 后再上传",
            status_code=422,
        ) from exc
    raw.unlink(missing_ok=True)
    return docx


def parse_kb_ids(raw: str | None) -> list[str]:
    if raw is None or not str(raw).strip():
        return []
    text = str(raw).strip()
    if text.startswith("["):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise AppError(
                ErrorCode.VALIDATION, "kbIds 必须是 JSON 数组或逗号分隔", status_code=422
            ) from exc
        if not isinstance(data, list):
            raise AppError(ErrorCode.VALIDATION, "kbIds 必须是 JSON 数组", status_code=422)
        return [str(x).strip() for x in data if str(x).strip()]
    return [p.strip() for p in text.split(",") if p.strip()]


async def _quote_record_sheet(db: AsyncSession, user_id: int | None, public_ids: list[str] | None):
    ids = [str(x).strip() for x in (public_ids or []) if str(x).strip()]
    if not ids:
        return None
    from api.services.quotes.records import load_owned

    rows = await load_owned(db, user_id=int(user_id or 0), public_ids=ids)
    sheet = sheet_from_quote_records(rows)
    if sheet is None:
        raise AppError(ErrorCode.VALIDATION, "所选报价记录没有可用明细", status_code=422)
    return sheet
