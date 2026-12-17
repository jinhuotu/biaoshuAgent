"""投标文件生成记录：入库、列表、详情、审批。"""

from __future__ import annotations

import hashlib
import logging
import time
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.services.approval_flow import (
    KEY_DONE,
    KEY_SUBMIT,
    default_steps,
    display_step_name,
    find_step,
    get_tender_flow,
    next_step_on_pass,
    public_steps,
    review_steps,
    snapshot_from_steps,
    steps_from_snapshot,
    user_can_act_on_record,
    user_can_act_on_step,
)
from api.services.bidgen import task_version
from api.services.permissions import user_is_superuser
from api.services.tenders.assets import tenders_output_dir
from api.services.tenders.generate import (
    generate_bid,
    generate_pair,
    generate_volume,
    volume_pair_status,
)
from api.services.tenders.generation_drafts import GenerationPlan, prepare_drafts
from api.services.tenders.generation_materials import (
    GenerationMaterials,
    Media,
    match_attachments,
    prepare_materials,
    word_binding_outline,
    word_candidates,
)
from api.services.tenders.record_access import get_record_row as _get_row
from api.services.tenders.record_policy import (
    LOCKED_STATUSES as LOCKED_STATUSES,
)
from api.services.tenders.record_policy import (
    STATUS_APPROVED,
    STATUS_DRAFT,
    STATUS_LOST,
    STATUS_PENDING,
    STATUS_PROCESSING,
    STATUS_SUBMITTED,
    STATUS_WON,
    TASK_STATUSES,
    source_of,
    workflow_locked,
)
from api.services.tenders.record_policy import (
    assert_owner_or_admin as _assert_owner_or_admin,
)
from api.services.tenders.schema import BidBrief, PlaceholderItem
from common.errors import AppError, ErrorCode
from common.times import to_epoch_ms
from db.models.tender import TenderApprovalLog, TenderRecord
from db.models.user import User

logger = logging.getLogger("api.tenders.records")

APPROVAL_STEPS = tuple(str(item.get("name") or "") for item in default_steps())
REVIEW_STEPS = tuple(str(item.get("name") or "") for item in review_steps(default_steps()))
ACTION_SUBMIT = "submit"
ACTION_PASS = "pass"
ACTION_REJECT = "reject"
ACTION_MARK = "mark"


def infer_project_type(name: str) -> str:
    text = name or ""
    if any(key in text for key in ("数据中心", "机房")):
        return "数据中心"
    if any(key in text for key in ("安防", "监控", "公安")):
        return "安防系统"
    if any(key in text for key in ("园区", "智慧城市", "交通", "综合体")):
        return "智慧园区"
    return "弱电工程"


def deadline_from_brief(brief: BidBrief | dict | None) -> str:
    if brief is None:
        return ""
    raw = brief.bidDate if isinstance(brief, BidBrief) else str(brief.get("bidDate") or "")
    return (raw or "").strip()[:16]


def _now() -> datetime:
    return datetime.now(UTC)


def record_to_dict(
    row: TenderRecord,
    *,
    include_brief: bool = False,
    extra: dict[str, object] | None = None,
) -> dict[str, object]:
    docx_ok = bool((row.docx_file or "").strip()) and (tenders_output_dir() / row.docx_file).is_file()
    tech_name = (getattr(row, "tech_docx_file", None) or "").strip()
    tech_ok = bool(tech_name) and (tenders_output_dir() / tech_name).is_file()
    pdf_ok = bool(row.pdf_file) and (tenders_output_dir() / str(row.pdf_file)).is_file()
    status = (getattr(row, "status", None) or STATUS_PROCESSING).strip() or STATUS_PROCESSING
    submitted_at = getattr(row, "submitted_at", None)
    decided_at = getattr(row, "decided_at", None)
    snapshot_steps = steps_from_snapshot(getattr(row, "approval_snapshot", None))
    raw_step = getattr(row, "current_step", None) or ""
    current_found = find_step(snapshot_steps, raw_step) if snapshot_steps else None
    data: dict[str, object] = {
        "id": row.public_id,
        "projectName": row.project_name or "",
        "tenderer": row.tenderer or "",
        "bidPriceYuan": float(row.bid_price_yuan or 0),
        "legalPersonName": row.legal_person_name or "",
        "docxFile": row.docx_file,
        "techDocxFile": tech_name or None,
        "pdfFile": row.pdf_file,
        "downloadName": row.download_name or "",
        "techDownloadName": (getattr(row, "tech_download_name", None) or "") or None,
        "pdfDownloadName": row.pdf_download_name,
        "warnings": row.warnings if isinstance(row.warnings, list) else [],
        "username": row.username or "",
        "createdAt": to_epoch_ms(row.created_at),
        "docxAvailable": docx_ok,
        "techDocxAvailable": tech_ok,
        "pdfAvailable": pdf_ok,
        "status": status,
        "deadline": getattr(row, "deadline", None) or "",
        "projectType": getattr(row, "project_type", None) or "",
        "currentStep": display_step_name(snapshot_steps, raw_step),
        "currentStepKey": str((current_found or {}).get("key") or raw_step),
        "approvalSteps": public_steps(snapshot_steps) if snapshot_steps else None,
        "submittedAt": to_epoch_ms(submitted_at) if submitted_at else None,
        "decidedAt": to_epoch_ms(decided_at) if decided_at else None,
        "workflowLocked": workflow_locked(status),
        "userId": int(row.user_id or 0),
    }
    stored = "business"
    if isinstance(row.brief_json, dict):
        v = str(row.brief_json.get("generateVolume") or "")
        if v in {"business", "technical", "full"}:
            stored = v
        demands = row.brief_json.get('materialDemands') or []
        data['materialIntentComplete'] = bool(row.brief_json.get('materialIntentComplete'))
        data['materialCoverage'] = {
            volume:[{key:d.get(key) for key in ('id','title','text','section','level','slotKey','reviewRequired')}
                    | {'status':d['outcomes'][volume],
                       'placement':(d.get('placements') or {}).get(volume,'') if isinstance(d.get('placements'),dict) else ''}
                    for d in demands if isinstance(d,dict)
                    and isinstance(d.get('outcomes'),dict) and d['outcomes'].get(volume) in {'filled','pasted','placeholder'}]
            for volume in ('business','technical','full')
        }
    data.update(volume_pair_status(stored, business_ready=docx_ok, technical_ready=tech_ok))
    source = source_of(row)
    if source:
        data.update({"source": "bidgen", "sourceTaskId": source.get("taskId"),
                     "versionConfirmed": bool(source.get("confirmedAt"))})
    from api.services.tenders.qa import qa_summary

    data.update(qa_summary(row.public_id))
    if include_brief and isinstance(row.brief_json, dict):
        data["brief"] = row.brief_json
    if extra:
        data.update(extra)
    return data


# 旧调用仍可使用私有名称，跨模块调用统一使用公开入口。
_record_to_dict = record_to_dict


def require_format_confirm(brief: BidBrief) -> None:
    if brief.requirementsDriven:
        return
    if (brief.layoutMode or "").strip() != "outline":
        return
    if brief.formatConfirmed:
        return
    raise AppError(
        ErrorCode.VALIDATION,
        "请先预览并确认使用这份格式章模板",
        status_code=422,
    )


def _brief_generate_issues(brief: BidBrief) -> list[str]:
    issues: list[str] = []
    if not (brief.projectName or "").strip():
        issues.append("项目名称")
    if not (brief.tenderer or "").strip():
        issues.append("招标人")
    if not (brief.bidderName or "").strip():
        issues.append("投标人全称")
    if bool(brief.authEnabled) and not (brief.agentName or "").strip():
        issues.append("委托代理人")
    if bool(brief.authEnabled) and not (brief.agentIdNo or "").strip():
        issues.append("代理人身份证号")
    return issues


def _normalize_agent_input(brief: BidBrief) -> None:
    """只保留本次用户提交的代理人；历史值不得静默进入渲染数据。"""
    name = (brief.agentName or "").strip()
    source = (getattr(brief, "agentNameSource", "") or "").strip().lower()
    if source == "history":
        name = ""
        brief.agentName = ""
    elif name:
        # 旧记录没有来源字段时，已有非空值只能按当前请求值兼容处理。
        brief.agentNameSource = "user"
    else:
        brief.agentName = ""
        brief.agentNameSource = ""

    legal = ''.join((brief.legalPersonName or '').split())
    if name and legal and ''.join(name.split()) == legal:
        logger.warning("代理人姓名与法定代表人相同，按未填代理人处理：%s", brief.agentName)
        name = ""
        brief.agentName = ""
        brief.agentNameSource = ""

    if not name:
        # 代理人为空时，证号不能单独回填或参与后续渲染。
        brief.agentIdNo = ""
        brief.agentIdNoSource = ""
        return
    id_no = (brief.agentIdNo or "").strip()
    id_source = (getattr(brief, "agentIdNoSource", "") or "").strip().lower()
    if id_source == "history":
        brief.agentIdNo = ""
        brief.agentIdNoSource = ""
    elif id_no:
        brief.agentIdNoSource = "user"
    else:
        brief.agentIdNoSource = ""


def _missing_required_titles(
    required_keys: list[str],
    slots: list[PlaceholderItem],
    media: dict,
) -> list[str]:
    titles = {item.key: item.title or item.key for item in slots}
    missing: list[str] = []
    for key in required_keys:
        files = media.get(key) if isinstance(media, dict) else None
        if not files:
            missing.append(titles.get(key) or key)
    return missing


def _missing_slot_warnings(missing: list[str]) -> list[str]:
    return [f'资料库缺少{title}，请在资料库对应项上传' for title in dict.fromkeys(missing)]


def _output_exists(name: str | None) -> bool:
    n = (name or "").strip()
    return bool(n) and (tenders_output_dir() / n).is_file()


async def _word_library_inputs(
    db: AsyncSession,
    brief: BidBrief,
) -> tuple[list[dict], dict[str, Path]]:
    """生成时核对 Word 来源快照。资料库尚未创建可以继续，权限和读取错误必须上抛。"""
    from api.services.cablepkg.word_materials import bind
    from api.services.tenders import library_kb as library
    from api.services.tenders.schema import WordMaterialBinding

    try:
        base = await library.read_library_base(db)
    except AppError as exc:
        if exc.status_code != 404:
            raise
        return [], {}
    documents = await library._list_docs(db, base.id)
    entries, sources = word_candidates(brief, documents)
    outline = word_binding_outline(brief, entries)
    bindings, review = bind(outline, entries, [b.model_dump() for b in brief.libraryBindings])
    # 保留过期快照，重试时不能静默采用已变更的资料版本。
    retained = {binding.targetId: binding for binding in brief.libraryBindings}
    retained.update(
        {binding["targetId"]: WordMaterialBinding.model_validate(binding) for binding in bindings}
    )
    brief.libraryBindings = list(retained.values())
    brief.libraryBindingReview = review[:400]
    return bindings, sources


async def _generate_for_record(
    db: AsyncSession,
    brief: BidBrief,
    *,
    peer_ready: bool = False,
    material_owner_id: int | None = None,
    company_user: User | None = None,
    previous_bidder: dict | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
    """演示只适用于未绑定公司的请求，指定公司时必须先授权并在其资料库范围内生成。"""
    from api.services.tenders.demo import build_demo_output, demo_enabled

    if demo_enabled() and not brief.bidderCompanyId:
        generated = await build_demo_output(brief)
        empty = {"matched": [], "missingFiles": [], "createdItems": []}
        return generated, empty
    extra = {"material_owner_id": material_owner_id} if material_owner_id is not None else {}
    if brief.bidderCompanyId:
        from api.services.tenders.classic_company import (
            authorize_company_bidder,
            validate_record_bidder,
        )
        from api.services.tenders.library_scope import use_company_base

        if company_user is None:
            raise AppError(ErrorCode.FORBIDDEN, "无法校验投标公司权限", status_code=403)
        base = await authorize_company_bidder(db, company_user, brief)
        if previous_bidder is not None:
            validate_record_bidder(previous_bidder, brief)
        with use_company_base(base):
            return await _prepare_and_generate(db, brief, peer_ready=peer_ready, **extra)
    return await _prepare_and_generate(db, brief, peer_ready=peer_ready, **extra)


def _apply_confirmed_quote(brief: BidBrief, owner_id: int | None) -> None:
    """确认表只允许在原任务和原用户范围内复用，报价按原表金额列逐行相加。"""
    from decimal import Decimal

    from api.services.bid_table_import import load_import

    try:
        imported = load_import(brief.bidTableImportId)
    except (ValueError, OSError) as exc:
        raise AppError(
            ErrorCode.VALIDATION, "已确认填报数据无法读取，请重新导入确认", status_code=422
        ) from exc
    if (
        imported.get("owner") != owner_id
        or not imported.get("confirmed")
        or imported.get("invitationId") != brief.invitationId
    ):
        raise AppError(
            ErrorCode.VALIDATION, "Invalid confirmed table import for this task", status_code=422
        )

    quotes = [row for row in imported["rows"] if row["kind"] == "quote"]
    if not quotes:
        return
    total = sum((Decimal(row["values"][9]) for row in quotes), Decimal(0))
    if brief.bidPriceYuan and abs(Decimal(str(brief.bidPriceYuan)) - total) > Decimal("0.01"):
        raise AppError(
            ErrorCode.VALIDATION,
            "投标总价与已确认填报数据不一致，请核对价格或重新导入确认",
            status_code=422,
        )
    brief.bidPriceYuan = float(total)


async def _prepare_brief(db: AsyncSession, brief: BidBrief, owner_id: int | None) -> list[str]:
    """先校验报价来源和业绩主体，再按邀请书补全要求，最后校验本次表单。"""
    from api.services.tenders.company_materials import library_bidder_name, scope_performance_lines
    from api.services.tenders.outline import classify_kind
    from api.services.tenders.quote import validate_quote_source
    from api.services.tenders.requirement_bid import prepare_requirements_bid

    if not brief.bidderName.strip():
        brief.bidderName = await library_bidder_name(db)
    quote_notes = validate_quote_source(brief)
    brief.performanceLines, perf_notes = scope_performance_lines(brief)
    quote_notes.extend(perf_notes)
    requirement_notes = prepare_requirements_bid(brief)
    if not (brief.bidDate or "").strip():
        brief.bidDate = date.today().isoformat()
    # 代理人字段只认本次请求；不要从同公司历史记录静默回填姓名或证号。
    _normalize_agent_input(brief)
    issues = _brief_generate_issues(brief)
    if issues:
        raise AppError(
            ErrorCode.VALIDATION,
            ("清单与本次标书不匹配，未采用。" if brief.quoteMatchStatus == "unmatched" else "")
            + "请先完善："
            + "、".join(issues),
            status_code=422,
        )
    require_format_confirm(brief)
    if brief.bidTableImportId:
        _apply_confirmed_quote(brief, owner_id)

    for item in brief.outlineItems:
        corrected = classify_kind(item.rawTitle or item.title)
        if item.draftStatus in {"manual", "edited"}:
            continue
        if item.kind == "unknown" or "投标人基本情况表" in item.title:
            item.kind = corrected
    return [*quote_notes, *requirement_notes]


def _missing_for_volume(materials: GenerationMaterials, plan: GenerationPlan) -> list[str]:
    """关键项即使未显式勾选也要核对。单卷只提示本卷缺项。"""
    from api.services.tenders.categories import slot_volume
    from api.services.tenders.placeholders import CRITICAL_SLOT_KEYS

    critical = [slot.key for slot in materials.slots if slot.key in CRITICAL_SLOT_KEYS]
    checked = list(dict.fromkeys([*materials.required_keys, *critical]))
    missing = _missing_required_titles(checked, materials.slots, materials.media)
    if plan.both or plan.volume == "full":
        return missing
    titles = {item.title or item.key: item.key for item in materials.slots}
    return [
        title for title in missing if slot_volume(titles.get(title) or title, title) == plan.volume
    ]


def _generation_warnings(
    brief: BidBrief,
    plan: GenerationPlan,
    materials: GenerationMaterials,
    media: Media,
    *,
    missing: list[str],
    notes: list[str],
) -> list[str]:
    """依次输出绑定、准备、渲染和按卷检查提示，重复项保留首次出现的位置。"""
    from api.services.tenders.categories import business_soft_issues, technical_soft_issues

    binding_notes = [
        "Word 资料绑定待确认：" + str(item.get("targetId") or "") + "；" + item["reason"]
        for item in brief.libraryBindingReview
        if item.get("status") == "needs_review"
    ]
    warnings = list(dict.fromkeys([*binding_notes, *notes]))
    pending_perf = materials.pending_performance
    if pending_perf and plan.volume != "technical":
        warnings.append(
            f"类似业绩有 {pending_perf} 个合同/发票尚未抽出摘要，本次未做 OCR（避免拖慢生成）。"
            "可在资料库重新上传或稍后补抽后再生成。"
        )
    for note in _missing_slot_warnings(missing):
        if note not in warnings:
            warnings.append(note)
    for note in technical_soft_issues(
        brief, slots=materials.slots, media=media, required_keys=materials.required_keys
    ):
        if not plan.technical and str(note).startswith("技术标"):
            continue
        if not plan.business and str(note).startswith("商务标"):
            continue
        if note not in warnings:
            warnings.append(note)
    if brief.autoDraftBizResp and plan.business:
        for note in business_soft_issues(brief):
            if note not in warnings:
                warnings.append(note)
    return warnings


def _generated_volume_status(plan: GenerationPlan, generated: dict, peer_ready: bool) -> dict:
    """两卷一起重生成时必须使用本次结果。单卷重生成可以沿用另一卷的已有文件。"""
    business_ready = bool(generated.get("docxFile"))
    technical_ready = bool(generated.get("techDocxFile"))
    if not plan.both and peer_ready:
        business_ready = business_ready or plan.volume == "technical"
        technical_ready = technical_ready or plan.volume == "business"
    return volume_pair_status(
        "business" if plan.both else plan.volume,
        business_ready=business_ready,
        technical_ready=technical_ready,
    )


def _remove_resolved_warnings(warnings: list[str], outcomes: list[dict]) -> list[str]:
    """仅核销已复制或填好的 Word 章节，绑定失败的缺件提示仍需保留。"""
    from api.services.cablepkg.word_materials import section_key

    placed = {
        section_key(row["targetTitle"]) for row in outcomes if row["status"] in {"copied", "filled"}
    }
    remaining = []
    for warning in warnings:
        if isinstance(warning, str) and warning.startswith("资料库缺少"):
            title = warning.removeprefix("资料库缺少").split("，请")[0]
            if section_key(title) in placed:
                continue
        remaining.append(warning)
    return remaining


async def prepare_and_generate(
    db: AsyncSession,
    brief: BidBrief,
    *,
    peer_ready: bool = False,
    material_owner_id: int | None = None,
    workbench_attachments: dict[str, list[Path]] | None = None,
    saved_chapters_only: bool = False,
    confirmed_batch=None,
) -> tuple[dict[str, object], dict[str, object]]:
    """就地补全表单并返回生成结果和附件匹配报告。此处不保存记录或改变审批状态。"""
    # 融合批次已有确认后的模板和资料，不允许再次从普通资料库选取。
    if confirmed_batch is not None:
        from starlette.concurrency import run_in_threadpool

        require_format_confirm(brief)
        return await run_in_threadpool(confirmed_batch.assemble, brief, material_owner_id)

    from api.services.tenders.expiry_check import generation_expiry_warnings
    from api.services.tenders.library_kb import catalog_placeholders
    from api.services.tenders.match import attachment_match_notes
    from api.services.tenders.material_intents import recognize_material_demands

    t0 = time.perf_counter()
    # 需求补全和 Word 绑定都可能增加章节，补写时只认原始技术章节。
    source_tech_ids = {
        item.id
        for item in brief.outlineItems
        if item.kind in {"tech_plan", "tech_chapter"} and not item.skipped
    }
    brief_notes = await _prepare_brief(db, brief, material_owner_id)
    catalog = await catalog_placeholders(db)
    word_bindings, word_sources = await _word_library_inputs(db, brief)
    intent_notes = await recognize_material_demands(brief, catalog=catalog, db=db)
    t_catalog = time.perf_counter()

    materials = await prepare_materials(
        db,
        brief,
        catalog,
        material_owner_id=material_owner_id,
        workbench_attachments=workbench_attachments,
    )
    plan = GenerationPlan(
        volume=generate_volume(brief),
        both=bool(brief.generateBoth),
        saved_chapters_only=saved_chapters_only,
    )
    missing = _missing_for_volume(materials, plan)
    t_prep = time.perf_counter()

    drafts = await prepare_drafts(
        db,
        brief,
        plan,
        facts=await materials.scoped_facts(db, word_sources),
        reference_ids=materials.reference_ids,
        source_tech_ids=source_tech_ids,
    )
    media = materials.scan_media()
    gen_kw = dict(
        catalog_slots=materials.slots, catalog_media=media, catalog_facts=drafts.catalog_facts
    )
    if word_bindings:
        gen_kw.update(word_bindings=word_bindings, word_sources=word_sources)
    if plan.both:
        generated = generate_pair(brief, **gen_kw)
    else:
        generated = generate_bid(brief, **gen_kw)
    t_docx = time.perf_counter()

    notes = [*brief_notes, *materials.notes, *intent_notes, *drafts.notes]
    notes.extend(generated.get("warnings") or [])
    warnings = _generation_warnings(brief, plan, materials, media, missing=missing, notes=notes)
    outcomes = generated.get("wordMaterialOutcomes") or []
    attachment_match = await match_attachments(db, materials, media, outcomes, word_bindings)
    for note in attachment_match_notes(attachment_match):
        if note not in warnings:
            warnings.append(note)
    elapsed = time.perf_counter() - t0
    warnings.append(
        f"生成耗时约 {elapsed:.1f}s"
        f"（资料 {t_catalog - t0:.1f}s / 准备 {t_prep - t_catalog:.1f}s"
        f" / Word {t_docx - t_prep:.1f}s）"
    )
    status = _generated_volume_status(plan, generated, peer_ready)
    generated.update(status)
    note = str(status.get("otherVolumeNote") or "")
    if note and note not in warnings:
        warnings.append(note)
    warnings.extend(await generation_expiry_warnings(db, attachment_match, media))
    generated["warnings"] = _remove_resolved_warnings(warnings, outcomes)
    return generated, attachment_match


_prepare_and_generate = prepare_and_generate


def _apply_generated_files(row: TenderRecord, brief: BidBrief, generated: dict[str, object]) -> None:
    row.project_name = (brief.projectName or "").strip()[:256]
    row.tenderer = (brief.tenderer or "").strip()[:256]
    row.bid_price_yuan = float(brief.bidPriceYuan or 0)
    row.legal_person_name = (brief.legalPersonName or "").strip()[:64]
    vol = generate_volume(brief)
    both = bool(brief.generateBoth)
    biz_file = generated.get("docxFile")
    if biz_file:
        row.docx_file = str(biz_file)
        row.download_name = str(generated.get("downloadName") or "")
    if vol == "full" and not both:
        row.tech_docx_file = None
        row.tech_download_name = None
    tech_file = generated.get("techDocxFile")
    if tech_file:
        row.tech_docx_file = str(tech_file)
        row.tech_download_name = generated.get("techDownloadName") or None
    if both or vol != "technical":
        row.pdf_file = generated.get("pdfFile") or None
        row.pdf_download_name = generated.get("pdfDownloadName") or None
    row.warnings = list(generated.get("warnings") or [])
    row.brief_json = brief.model_dump(mode="json")
    row.deadline = deadline_from_brief(brief)
    if not (row.project_type or "").strip():
        row.project_type = infer_project_type(row.project_name)


def _unlink_output(name: str | None) -> None:
    if not name:
        return
    out_dir = tenders_output_dir()
    path = (out_dir / str(name)).resolve()
    try:
        if path.is_file() and path.is_relative_to(out_dir.resolve()):
            path.unlink(missing_ok=True)
    except OSError:
        pass
    if str(name).lower().endswith(".docx"):
        from api.services.tenders.preview_pdf import unlink_preview_pdf

        unlink_preview_pdf(str(name))


async def create_record_from_generate(
    db: AsyncSession,
    brief: BidBrief,
    *,
    user_id: int,
    username: str,
) -> dict[str, object]:
    from api.services.tenders.technical_sources import source_file_limit
    from common.config import get_settings

    try:
        source_file_limit(get_settings(), strict=True)
        return await _create_record_from_generate(db, brief, user_id=user_id, username=username)
    except (AttributeError, TypeError) as exc:
        import logging

        logging.getLogger(__name__).exception("生成入口遇到配置或代码不兼容")
        raise AppError(ErrorCode.INTERNAL, "服务端配置未生效，请重启后端", status_code=503) from exc


async def _create_record_from_generate(
    db: AsyncSession,
    brief: BidBrief,
    *,
    user_id: int,
    username: str,
) -> dict[str, object]:
    """生成 Word。未到下载定稿前记为草稿，不出现在生成记录里。"""
    extra = {'material_owner_id': user_id} if brief.bidTableImportId or any(c.enabled for c in brief.materialSelections.values()) else {}
    if brief.bidderCompanyId:
        extra["company_user"] = await db.get(User, user_id)
    generated, attachment_match = await _generate_for_record(db, brief, **extra)
    # 没走到下载定稿前只留草稿，列表里看不到；换一份时清掉本人旧草稿
    await _drop_user_drafts(db, user_id)
    row = TenderRecord(
        public_id=uuid4().hex[:16],
        user_id=user_id,
        username=(username or "").strip()[:64],
        status=STATUS_DRAFT,
        current_step="",
        project_type=infer_project_type((brief.projectName or "").strip()),
        deadline=deadline_from_brief(brief),
        docx_file=str(generated.get("docxFile") or ""),
        download_name=str(generated.get("downloadName") or ""),
    )
    _apply_generated_files(row, brief, generated)
    db.add(row)
    await db.commit()
    await db.refresh(row)
    from api.services.tenders.bid_archive import schedule_archive

    schedule_archive(int(row.id))
    out = _record_to_dict(row)
    out["warnings"] = generated.get("warnings") or []
    out["defaultsUsed"] = generated.get("defaultsUsed")
    out["imageQuality"] = generated.get("imageQuality") or {}
    out["wordMaterialOutcomes"] = generated.get("wordMaterialOutcomes") or []
    out["libraryBindings"] = [b.model_dump() for b in brief.libraryBindings]
    out["libraryBindingReview"] = brief.libraryBindingReview
    out["attachmentMatch"] = attachment_match
    return out


async def _drop_user_drafts(db: AsyncSession, user_id: int) -> None:
    rows = (
        await db.execute(
            select(TenderRecord).where(
                TenderRecord.user_id == int(user_id),
                TenderRecord.status == STATUS_DRAFT,
            )
        )
    ).scalars().all()
    from api.services.tenders.bid_archive import forget_record

    for row in rows:
        _purge_record_files(row)
        await forget_record(db, int(row.id))
        await db.delete(row)
    if rows:
        await db.flush()


async def publish_record(
    db: AsyncSession,
    public_id: str,
    *,
    user: User,
    admin: bool,
) -> dict[str, object]:
    """走到下载定稿后，草稿才进入生成记录。已入库的再点一次不动。"""
    row = await _get_row(db, public_id)
    _assert_owner_or_admin(row, user, admin=admin)
    if (row.status or "") == STATUS_DRAFT:
        row.status = STATUS_PROCESSING
        await db.commit()
        await db.refresh(row)
    return _record_to_dict(row)


def _filter_clause(
    *,
    q: str | None,
    status: str | None,
    owner: str | None,
    user_id: int | None,
    project_type: str | None,
):
    clauses = []
    keyword = (q or "").strip()
    if keyword:
        like = f"%{keyword}%"
        clauses.append(
            or_(
                TenderRecord.project_name.like(like),
                TenderRecord.tenderer.like(like),
                TenderRecord.username.like(like),
            )
        )
    if status and status in TASK_STATUSES:
        clauses.append(TenderRecord.status == status)
    if owner and owner.strip():
        clauses.append(TenderRecord.username == owner.strip())
    if user_id is not None:
        clauses.append(TenderRecord.user_id == int(user_id))
    if project_type and project_type.strip():
        clauses.append(TenderRecord.project_type == project_type.strip())
    if not clauses:
        return None
    return and_(*clauses) if len(clauses) > 1 else clauses[0]


async def list_records(
    db: AsyncSession,
    *,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
    status: str | None = None,
    owner: str | None = None,
    user_id: int | None = None,
    project_type: str | None = None,
    record_ids: list[int] | None = None,
    submitted_only: bool = False,
    pending_for: User | None = None,
) -> dict[str, object]:
    clause = _filter_clause(
        q=q, status=status, owner=owner, user_id=user_id, project_type=project_type
    )
    base = select(func.count()).select_from(TenderRecord)
    stmt = select(TenderRecord).order_by(TenderRecord.id.desc())
    if clause is not None:
        base = base.where(clause)
        stmt = stmt.where(clause)
    # 草稿还没到下载定稿，不进生成记录 / 工作任务
    base = base.where(TenderRecord.status != STATUS_DRAFT)
    stmt = stmt.where(TenderRecord.status != STATUS_DRAFT)
    if submitted_only:
        base = base.where(TenderRecord.submitted_at.is_not(None))
        stmt = stmt.where(TenderRecord.submitted_at.is_not(None))
    if record_ids is not None:
        if not record_ids:
            return {"total": 0, "items": []}
        base = base.where(TenderRecord.id.in_(record_ids))
        stmt = stmt.where(TenderRecord.id.in_(record_ids))
    if pending_for is not None:
        rows = (await db.execute(stmt.limit(500))).scalars().all()
        if not user_is_superuser(pending_for):
            rows = [
                row
                for row in rows
                if user_can_act_on_record(
                    pending_for,
                    getattr(row, "approval_snapshot", None),
                    getattr(row, "current_step", None),
                )
            ]
        total = len(rows)
        start = max(0, offset)
        end = start + max(1, min(limit, 200))
        rows = rows[start:end]
    else:
        total = int((await db.execute(base)).scalar_one() or 0)
        rows = (
            await db.execute(stmt.offset(max(0, offset)).limit(max(1, min(limit, 200))))
        ).scalars().all()
    extras = await _list_log_extras(db, [int(r.id) for r in rows])
    return {
        "total": total,
        "items": [_record_to_dict(r, extra=extras.get(int(r.id))) for r in rows],
    }


async def _list_log_extras(
    db: AsyncSession, record_ids: list[int]
) -> dict[int, dict[str, object]]:
    if not record_ids:
        return {}
    rows = (
        await db.execute(
            select(TenderApprovalLog)
            .where(TenderApprovalLog.record_id.in_(record_ids))
            .order_by(TenderApprovalLog.id.desc())
        )
    ).scalars().all()
    extras: dict[int, dict[str, object]] = {}
    for log in rows:
        rid = int(log.record_id)
        if rid in extras:
            continue
        extras[rid] = {
            "lastAction": log.action,
            "lastComment": log.comment or "",
            "lastActor": log.username or "",
        }
    return extras


async def get_record(db: AsyncSession, public_id: str) -> dict[str, object]:
    row = await _get_row(db, public_id)
    rid = int(row.id) if getattr(row, "id", None) is not None else 0
    extras = await _list_log_extras(db, [rid] if rid else [])
    log_rows = list(getattr(row, "approval_logs", None) or [])
    logs = [
        {
            "id": int(item.id),
            "action": item.action,
            "step": item.step,
            "comment": item.comment or "",
            "username": item.username or "",
            "createdAt": to_epoch_ms(item.created_at),
        }
        for item in sorted(log_rows, key=lambda x: int(x.id or 0))
    ]
    extra = dict(extras.get(rid) or {})
    extra["approvalLogs"] = logs
    return _record_to_dict(row, include_brief=True, extra=extra)


def _purge_record_files(row: TenderRecord) -> list[str]:
    task_version.purge_snapshot(row, remove_source=True)
    removed: list[str] = []
    for name in (row.docx_file, getattr(row, "tech_docx_file", None), row.pdf_file):
        if name:
            _unlink_output(str(name))
            removed.append(str(name))
    from api.services.tenders.qa import unlink_qa_report

    unlink_qa_report(row.public_id)
    return removed


async def delete_record(
    db: AsyncSession,
    public_id: str,
    *,
    user: User,
    admin: bool,
) -> dict[str, object]:
    """删除生成记录，并尽量清理对应 Word / 资质 PDF 文件。"""
    row = await _get_row(db, public_id)
    if admin:
        pass
    else:
        _assert_owner_or_admin(row, user, admin=False)
        if workflow_locked(row.status):
            raise AppError(ErrorCode.VALIDATION, "审批中或已定稿的任务不能删除", status_code=422)
    from api.services.tenders.bid_archive import forget_record

    removed = _purge_record_files(row)
    payload = _record_to_dict(row)
    await forget_record(db, int(row.id))
    await db.delete(row)
    await db.commit()
    return {"deleted": True, "id": payload["id"], "removedFiles": removed}


async def clear_mine_records(
    db: AsyncSession,
    *,
    user: User,
    admin: bool,
) -> dict[str, object]:
    """清空当前用户自己的生成记录。管理员可删本人名下含审批中的任务。"""
    rows = (
        (await db.execute(select(TenderRecord).where(TenderRecord.user_id == int(user.id))))
        .scalars()
        .all()
    )
    from api.services.tenders.bid_archive import forget_record

    deleted = 0
    skipped = 0
    removed_files: list[str] = []
    ids: list[str] = []
    for row in rows:
        if not admin and workflow_locked(row.status):
            skipped += 1
            continue
        removed_files.extend(_purge_record_files(row))
        ids.append(str(row.public_id))
        await forget_record(db, int(row.id))
        await db.delete(row)
        deleted += 1
    await db.commit()
    return {
        "deleted": deleted,
        "skipped": skipped,
        "ids": ids,
        "removedFiles": removed_files,
    }


async def regenerate_from_record(
    db: AsyncSession,
    public_id: str,
    *,
    user: User,
    admin: bool,
    brief: BidBrief | None = None,
) -> dict[str, object]:
    """用当前表单（或记录快照）覆盖同一条记录的 Word，不改工作流状态。"""
    row = await _get_row(db, public_id)
    _assert_owner_or_admin(row, user, admin=admin)
    if workflow_locked(row.status):
        raise AppError(ErrorCode.VALIDATION, "当前状态不可重新生成，请先驳回或解锁", status_code=422)
    if source_of(row):
        raise AppError(ErrorCode.VALIDATION, "请从新版标书编制页面重新生成该任务", status_code=422)
    if brief is None:
        if not isinstance(row.brief_json, dict) or not row.brief_json:
            raise AppError(ErrorCode.VALIDATION, "该记录没有保存表单，无法重新生成", status_code=422)
        try:
            brief = BidBrief.model_validate(row.brief_json)
        except Exception as exc:
            raise AppError(ErrorCode.VALIDATION, f"记录表单无法解析：{exc}", status_code=422) from exc
    if 'libraryBindings' not in brief.model_fields_set and isinstance(row.brief_json, dict):
        previous = BidBrief.model_validate(row.brief_json)
        if previous.invitationId == brief.invitationId:
            brief.libraryBindings = previous.libraryBindings
    if isinstance(row.brief_json, dict):
        from api.services.tenders.classic_company import preserve_record_company

        preserve_record_company(row.brief_json, brief)
    old_docx, old_tech, old_pdf = row.docx_file, getattr(row, "tech_docx_file", None), row.pdf_file
    vol = generate_volume(brief)
    both = bool(brief.generateBoth)
    if both:
        peer_ready = False
    elif vol == "technical":
        peer_ready = _output_exists(old_docx)
    else:
        peer_ready = _output_exists(old_tech)
    extra = {'material_owner_id': int(row.user_id)} if brief.bidTableImportId or any(c.enabled for c in brief.materialSelections.values()) else {}
    if brief.bidderCompanyId:
        extra["company_user"] = user
        if isinstance(row.brief_json, dict):
            extra["previous_bidder"] = row.brief_json
    generated, attachment_match = await _generate_for_record(db, brief, peer_ready=peer_ready, **extra)
    _apply_generated_files(row, brief, generated)
    await db.commit()
    await db.refresh(row)
    if (both or vol != "technical") and old_docx and old_docx != row.docx_file:
        _unlink_output(old_docx)
    if (both or vol != "business") and old_tech and old_tech != getattr(row, "tech_docx_file", None):
        _unlink_output(str(old_tech))
    if (both or vol != "technical") and old_pdf and old_pdf != row.pdf_file:
        _unlink_output(str(old_pdf))
    from api.services.tenders.qa import unlink_qa_report

    if both:
        unlink_qa_report(row.public_id, volume="business")
        unlink_qa_report(row.public_id, volume="technical")
    else:
        unlink_qa_report(row.public_id, volume=vol)
    from api.services.tenders.bid_archive import schedule_archive

    schedule_archive(int(row.id), volumes=["business", "technical"] if both else [vol])
    out = _record_to_dict(row)
    out["warnings"] = generated.get("warnings") or []
    out["defaultsUsed"] = generated.get("defaultsUsed")
    out["imageQuality"] = generated.get("imageQuality") or {}
    out["wordMaterialOutcomes"] = generated.get("wordMaterialOutcomes") or []
    out["libraryBindings"] = [b.model_dump() for b in brief.libraryBindings]
    out["libraryBindingReview"] = brief.libraryBindingReview
    out["attachmentMatch"] = attachment_match
    return out


async def _add_log(
    db: AsyncSession,
    row: TenderRecord,
    *,
    user: User,
    action: str,
    step: str,
    comment: str = "",
) -> None:
    db.add(
        TenderApprovalLog(
            record_id=int(row.id),
            user_id=int(user.id),
            username=(user.username or "").strip()[:64],
            action=action,
            step=(step or "")[:32],
            comment=(comment or "").strip()[:2000],
        )
    )


async def submit_for_approval(
    db: AsyncSession,
    public_id: str,
    *,
    user: User,
    admin: bool,
) -> dict[str, object]:
    row = await _get_row(db, public_id)
    _assert_owner_or_admin(row, user, admin=admin)
    if (row.status or STATUS_PROCESSING) != STATUS_PROCESSING:
        raise AppError(ErrorCode.VALIDATION, "只有编制中的任务可以提交审批", status_code=422)
    task_version.validate_for_approval(row)
    biz_ok = bool((row.docx_file or "").strip()) and (tenders_output_dir() / row.docx_file).is_file()
    tech_name = (getattr(row, "tech_docx_file", None) or "").strip()
    tech_ok = bool(tech_name) and (tenders_output_dir() / tech_name).is_file()
    if not biz_ok and not tech_ok:
        raise AppError(ErrorCode.VALIDATION, "Word 文件缺失，无法提交审批", status_code=422)
    flow = await get_tender_flow(db, can_edit=False)
    steps = flow.get("steps") if isinstance(flow, dict) else None
    chain = review_steps(steps if isinstance(steps, list) else default_steps())
    if not chain:
        raise AppError(ErrorCode.VALIDATION, "请先配置至少一个审批环节", status_code=422)
    snapshot_steps = steps if isinstance(steps, list) else default_steps()
    row.status = STATUS_PENDING
    row.approval_snapshot = snapshot_from_steps(snapshot_steps)
    row.current_step = str(chain[0].get("key") or KEY_SUBMIT)
    row.submitted_at = _now()
    await _add_log(
        db,
        row,
        user=user,
        action=ACTION_SUBMIT,
        step=str(chain[0].get("name") or row.current_step)[:32],
        comment="",
    )
    await db.commit()
    await db.refresh(row)
    extras = await _list_log_extras(db, [int(row.id)])
    return _record_to_dict(row, extra=extras.get(int(row.id)))


async def decide_approval(
    db: AsyncSession,
    public_id: str,
    *,
    user: User,
    passed: bool,
    comment: str = "",
) -> dict[str, object]:
    row = await _get_row(db, public_id)
    if (row.status or "") != STATUS_PENDING:
        raise AppError(ErrorCode.VALIDATION, "当前任务不在待审批状态", status_code=422)
    steps = steps_from_snapshot(getattr(row, "approval_snapshot", None))
    if not steps:
        flow = await get_tender_flow(db, can_edit=False)
        raw_steps = flow.get("steps") if isinstance(flow, dict) else None
        steps = raw_steps if isinstance(raw_steps, list) else default_steps()
    reviews = review_steps(steps)
    current = find_step(steps, row.current_step) or (reviews[0] if reviews else None)
    if not user_can_act_on_step(user, current):
        raise AppError(ErrorCode.FORBIDDEN, "当前环节不由你审批", status_code=403)
    now = _now()
    if passed:
        new_status, new_step = next_step_on_pass(row.current_step, steps)
        if new_status == STATUS_APPROVED:
            task_version.validate_for_approval(row, final=True)
        row.status = new_status
        row.current_step = new_step
        if new_status == STATUS_APPROVED:
            row.decided_at = now
        log_step = display_step_name(steps, new_step)[:32]
        await _add_log(
            db,
            row,
            user=user,
            action=ACTION_PASS,
            step=log_step,
            comment=comment,
        )
    else:
        row.status = STATUS_PROCESSING
        task_version.revoke_confirmation(row)
        row.current_step = KEY_SUBMIT
        row.decided_at = now
        await _add_log(
            db,
            row,
            user=user,
            action=ACTION_REJECT,
            step=KEY_SUBMIT,
            comment=comment or "驳回",
        )
    await db.commit()
    await db.refresh(row)
    extras = await _list_log_extras(db, [int(row.id)])
    return _record_to_dict(row, extra=extras.get(int(row.id)))


async def mark_result(
    db: AsyncSession,
    public_id: str,
    *,
    user: User,
    admin: bool,
    status: str,
) -> dict[str, object]:
    target = (status or "").strip()
    if target not in {STATUS_SUBMITTED, STATUS_WON, STATUS_LOST}:
        raise AppError(ErrorCode.VALIDATION, "结果只能是已提交 / 已中标 / 已失败", status_code=422)
    row = await _get_row(db, public_id)
    _assert_owner_or_admin(row, user, admin=admin)
    current = row.status or STATUS_PROCESSING
    if target in {STATUS_SUBMITTED, STATUS_WON}:
        task_version.validate_for_approval(row, final=True)
    if target == STATUS_SUBMITTED and current != STATUS_APPROVED:
        raise AppError(ErrorCode.VALIDATION, "审批通过后才能标记已提交", status_code=422)
    if target in {STATUS_WON, STATUS_LOST} and current not in {STATUS_APPROVED, STATUS_SUBMITTED}:
        raise AppError(ErrorCode.VALIDATION, "审批通过后才能标记中标结果", status_code=422)
    row.status = target
    row.current_step = KEY_DONE
    await _add_log(db, row, user=user, action=ACTION_MARK, step=row.current_step, comment=target)
    await db.commit()
    await db.refresh(row)
    if target in {STATUS_WON, STATUS_LOST}:
        try:
            from api.services.tenders.bid_marks import seed_record_marks

            await seed_record_marks(db, row)
        except Exception:
            logging.getLogger("api.tenders.records").exception("章节初标失败 record=%s", row.id)
    extras = await _list_log_extras(db, [int(row.id)])
    return _record_to_dict(row, extra=extras.get(int(row.id)))


async def record_ids_for_actor(
    db: AsyncSession,
    *,
    user_id: int,
    actions: tuple[str, ...],
) -> list[int]:
    rows = (
        await db.execute(
            select(TenderApprovalLog.record_id)
            .where(
                TenderApprovalLog.user_id == int(user_id),
                TenderApprovalLog.action.in_(actions),
            )
            .distinct()
        )
    ).all()
    return [int(r[0]) for r in rows]


def _qa_brief(row: TenderRecord) -> BidBrief:
    if not isinstance(row.brief_json, dict) or not row.brief_json:
        raise AppError(ErrorCode.VALIDATION, "该记录没有保存表单，无法自检", status_code=422)
    try:
        return BidBrief.model_validate(row.brief_json)
    except Exception as exc:
        raise AppError(ErrorCode.VALIDATION, f"记录表单无法解析：{exc}", status_code=422) from exc


def _record_qa_volume(brief: BidBrief, volume: str | None = None) -> str:
    """综合标始终按完整标检查，兼容仍发送 business 的旧前端。"""
    from api.services.tenders.qa import normalize_qa_volume

    generated = generate_volume(brief)
    if generated == "full" and not brief.generateBoth:
        return "full"
    want = (volume or "").strip().lower()
    if want == "full":
        raise AppError(ErrorCode.VALIDATION, "该记录不是综合标，请选择商务标或技术标", status_code=422)
    return normalize_qa_volume(want or generated)


def _qa_generated_file(
    row: TenderRecord,
    brief: BidBrief,
    volume: str | None = None,
) -> str:
    biz = (row.docx_file or "").strip()
    tech = (getattr(row, "tech_docx_file", None) or "").strip()
    resolved = _record_qa_volume(brief, volume)
    if resolved == "full":
        if biz:
            return biz
        raise AppError(ErrorCode.VALIDATION, "该记录没有完整投标文件 Word，无法自检", status_code=422)
    want = (volume or "").strip().lower()
    if want == "technical":
        if tech:
            return tech
        raise AppError(ErrorCode.VALIDATION, "该记录没有技术标 Word，无法自检", status_code=422)
    if want == "business":
        if biz:
            return biz
        raise AppError(ErrorCode.VALIDATION, "该记录没有商务标 Word，无法自检", status_code=422)
    vol = generate_volume(brief)
    if vol == "technical" and tech:
        return tech
    if biz:
        return biz
    if tech:
        return tech
    raise AppError(ErrorCode.VALIDATION, "该记录没有 Word 文件，无法自检", status_code=422)


async def inspect_record_qa(
    db: AsyncSession,
    public_id: str,
    *,
    volume: str | None = None,
) -> dict[str, object]:
    """对照邀请书对已生成 Word 做 AI 质检。"""
    from api.services.tenders.qa import inspect_bid

    row = await _get_row(db, public_id)
    brief = _qa_brief(row)
    target = _qa_generated_file(row, brief, volume)
    vol = _record_qa_volume(brief, volume)
    return await inspect_bid(
        db,
        public_id=row.public_id,
        brief=brief,
        docx_file=str(target),
        source="generated",
        volume=vol,
    )


async def inspect_record_qa_upload(
    db: AsyncSession,
    public_id: str,
    *,
    data: bytes,
    filename: str,
    volume: str | None = None,
) -> dict[str, object]:
    """对照邀请书对用户上传的终稿 Word 做复检。"""
    from api.services.tenders.qa import inspect_bid, normalize_qa_volume, save_qa_upload

    row = await _get_row(db, public_id)
    brief = _qa_brief(row)
    path = save_qa_upload(row.public_id, data)
    vol = _record_qa_volume(brief, volume)
    vol = normalize_qa_volume(vol)
    biz = (row.docx_file or "").strip()
    tech = (getattr(row, "tech_docx_file", None) or "").strip()
    label = (tech if vol == "technical" else biz) or path.name
    return await inspect_bid(
        db,
        public_id=row.public_id,
        brief=brief,
        docx_file=str(label),
        bid_path=path,
        source="upload",
        upload_name=filename,
        volume=vol,
    )


def get_saved_qa(
    public_id: str,
    *,
    volume: str | None = None,
    docx_file: str | None = None,
) -> dict[str, object]:
    from api.services.tenders.qa import load_qa_report, normalize_qa_volume

    vol = normalize_qa_volume(volume) if volume else None
    report = load_qa_report(public_id, volume=vol)
    if not report:
        return {"report": None}
    source = str(report.get("source") or "generated")
    if source == "upload":
        try:
            from api.services.tenders.qa import qa_upload_path

            path = qa_upload_path(public_id)
            stat = path.stat()
            current = hashlib.sha256(f"{stat.st_mtime_ns}:{stat.st_size}".encode("ascii")).hexdigest()[:24]
            stale = bool(report.get("inputFingerprint") and current != report.get("inputFingerprint"))
            if not report.get("inputFingerprint"):
                checked = int(report.get("checkedAt") or 0) / 1000
                stale = stat.st_mtime > checked if checked else False
        except (OSError, AppError):
            stale = True
        report["stale"] = stale
    else:
        stale = bool(
            docx_file and report.get("docxFile") and str(report.get("docxFile")) != str(docx_file)
        )
        if not stale and docx_file:
            try:
                from api.services.tenders.generate import resolve_output_file

                path = resolve_output_file(docx_file)
                stat = path.stat()
                if report.get("inputFingerprint"):
                    current = hashlib.sha256(f"{stat.st_mtime_ns}:{stat.st_size}".encode("ascii")).hexdigest()[:24]
                    stale = current != report.get("inputFingerprint")
                else:
                    checked = int(report.get("checkedAt") or 0) / 1000
                    stale = stat.st_mtime > checked if checked else False
            except (OSError, AppError):
                stale = True
        report["stale"] = stale
    return {"report": report}


async def get_record_qa(
    db: AsyncSession, public_id: str, *, volume: str | None = None
) -> dict[str, object]:
    from api.services.tenders.qa import load_qa_report, normalize_qa_volume

    row = await _get_row(db, public_id)
    want = (volume or "").strip().lower()
    vol = normalize_qa_volume(want) if want else None
    brief = _qa_brief(row)
    if generate_volume(brief) == "full" and not brief.generateBoth:
        vol = "full"
    elif vol == "full":
        _record_qa_volume(brief, vol)
    if not vol:
        latest = load_qa_report(row.public_id)
        vol = normalize_qa_volume(str((latest or {}).get("volume") or ""))
    tech = (getattr(row, "tech_docx_file", None) or "").strip()
    biz = (row.docx_file or "").strip()
    docx = tech if vol == "technical" else biz
    return get_saved_qa(row.public_id, volume=vol, docx_file=docx)
