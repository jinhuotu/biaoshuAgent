"""生成前的按卷起草策略。模型产物回写表单，记录保存和文件生成由调用方负责。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from api.services.tenders.schema import BidBrief

if TYPE_CHECKING:
    from api.services.tenders.scoring_basis import ScoringPoint

type PackageResult = tuple[dict, list[str]]
type ScoringResult = dict[str, str] | Exception

logger = logging.getLogger("api.tenders.records")


@dataclass(frozen=True, slots=True, kw_only=True)
class GenerationPlan:
    """full 是一份合卷，both 是分别输出两卷。两种模式都需要商务和技术内容。"""

    volume: str
    both: bool
    saved_chapters_only: bool

    @property
    def business(self) -> bool:
        return self.both or self.volume in {"business", "full"}

    @property
    def technical(self) -> bool:
        return self.both or self.volume in {"technical", "full"}

    @property
    def can_draft_technical(self) -> bool:
        """技术包和章节补写共用同一开关，工作台仅装配已经保存的章节。"""
        return self.technical and not self.saved_chapters_only


@dataclass(slots=True)
class DraftResult:
    catalog_facts: list[dict]
    notes: list[str]


def _scoring_facts(brief: BidBrief, invitation: str) -> dict:
    """评分正文以本次表单为准，缺项才从邀请书补充。"""
    from api.services.tenders.tender_facts import extract_tender_facts

    detail = extract_tender_facts(invitation)
    tender = detail.get("facts") or {}
    fact_map = {}
    for key, attr in (
        ("招标范围", "bidContent"),
        ("质量标准", "quality"),
        ("计划工期", "deliveryDays"),
        ("投标有效期", "bidValidityDays"),
        ("投标保证金", "bidBondYuan"),
    ):
        value = getattr(brief, attr, None)
        if value not in (None, "", 0, 0.0):
            fact_map[key] = value
    match = re.search(r"项目名称\s*[：:]\s*([^\r\n；;，,]+)", invitation)
    if match and match.group(1).strip():
        fact_map["项目名称"] = match.group(1).strip()
    else:
        value = str(tender.get("项目名称") or "").strip()
        if value:
            fact_map["项目名称"] = value
    for key in ("建设地点", "资金来源", "安全要求", "工程概况", "招标范围", "质量标准", "计划工期"):
        value = str(tender.get(key) or "").strip()
        if len(value) > 80:
            value = re.split(r"[。；，,]", value, maxsplit=1)[0].strip()
        if value and value not in {"无", "见招标文件", "/", "—"}:
            fact_map.setdefault(key, value)
    if not tender:
        logger.warning("邀请书里没有可识别的项目信息：%s", detail.get("notes") or [])
    return fact_map


def _load_scoring_points(invitation_id: str, invitation: str) -> list[ScoringPoint]:
    """先解析格式章，没有评分项才读本邀请书的 Word 原件。"""
    from docx import Document

    from api.services.tenders.assets import _INVITE_ID_RE, tender_invitations_dir
    from api.services.tenders.pdf_format import _word_format_file
    from api.services.tenders.scoring_basis import read_scoring_points, word_scoring_blocks

    notes: list[str] = []

    def read(path: Path | None) -> list[ScoringPoint]:
        blocks = list(word_scoring_blocks(Document(str(path)))) if path and path.is_file() else []
        return read_scoring_points(invitation, blocks=blocks or None, notes=notes)

    try:
        template = _word_format_file(invitation_id)
    except Exception as exc:
        logger.warning("评分项格式章定位失败：%s", type(exc).__name__)
        template = None

    points = read(template)
    # 与正文加载使用同一套邀请书编号校验，空编号或非本系统编号不能作为文件名。
    invitation_id = (invitation_id or "").strip()
    if points or not _INVITE_ID_RE.fullmatch(invitation_id):
        return points
    original = tender_invitations_dir() / f"{invitation_id}.docx"
    if not original.is_file() or original == template:
        return []
    points = read(original)
    if points:
        logger.info("评分项来源=原始邀请书：path=%s count=%d", original, len(points))
    return points


async def _prepare_scoring_drafts(db: AsyncSession, brief: BidBrief) -> dict[str, str]:
    """同批评分项共享一次序列化的项目事实，按评分表顺序收集正文。"""
    from api.services.models.runtime import build_llm_client
    from api.services.tenders.assets import load_invitation_text
    from api.services.tenders.generation_parallel import ordered_generation
    from api.services.tenders.scoring_points import generate_scoring_narrative

    invitation = load_invitation_text(brief.invitationId)
    points = _load_scoring_points(brief.invitationId, invitation)
    logger.info("scoring points parsed: count=%d", len(points))
    if not points:
        logger.warning("记录层无评分项，跳过预生成")
        return {}
    client = await build_llm_client(db, "pro")
    logger.info("scoring narrative client: %s", type(client).__name__)
    facts = json.dumps(_scoring_facts(brief, invitation), ensure_ascii=False)

    async def generate(point: ScoringPoint):
        body = await generate_scoring_narrative(
            client,
            item=point.item,
            criterion=point.criterion,
            chapter=point.target_section,
            facts=facts,
            score=f"{point.item_score_min} / {point.item_score_max}",
            instructions=(
                "章节首项之前会统一承接项目事实；本项正文从评分细则的动宾要素和具体安排开始，"
                "后续评分项不得重复项目事实前缀。全文四段、段间空行、180至420字。"
                "禁止虚构人员姓名、证书编号、业绩数量、财务数字；未提供信息留空，不写无、待补充、待核实；评分项名在同一句不得重复两次以上。"
            ),
        )
        return point.item, body

    results = await ordered_generation(
        [lambda point=point: generate(point) for point in points],
        stage="scoring_narrative",
        labels=[p.item for p in points],
    )
    drafted = {}
    for item, body in results:
        if item and body:
            drafted[item] = body
        elif item:
            logger.warning("评分项正文为空：%s", item)
    filled = len(drafted)
    requested = len(points)
    logger.info(
        "scoring drafts: points=%d requested=%d filled=%d failed=%d",
        len(points),
        requested,
        filled,
        requested - filled,
    )
    if requested and filled / requested < 0.8:
        logger.warning("评分项正文生成不足，已按兜底模式输出，请核对")
    return drafted


async def _prepare_other_pledges(db: AsyncSession, existing_titles: list[str]) -> list[str]:
    from api.services.models.runtime import build_llm_client

    client = await build_llm_client(db, "pro")
    prompt = (
        "角色：投标人。任务：为“（十）投标人认为需要提交的其他承诺”写8至10条承诺，总字数1000至1600。"
        "只能写“我方承诺”“我方将”“我方保证”表态句，每条100至180字、独立成段，不用分号串多个主题。"
        "严禁人名、证书编号、业绩项目名称与数量、财务数字、人员编制具体数；严禁出现无、暂无、待补充。"
        "不要复述项目名或招标范围全文，最多提及项目名称一次。已提交主题不得重复：企业信誉、扬尘防治、廉政、项目经理无在建、反商业贿赂、履约情况、招标活动、其他承诺。"
        "已有承诺子节：" + "、".join(existing_titles)
    )
    raw = await client.complete([{"role": "user", "content": prompt}], mode="pro")
    text = str(raw or "").strip()
    return [part.strip() for part in re.split(r"\n\s*\n|\n", text) if part.strip()]


def _technical_input(
    brief: BidBrief, reference_ids: list[str], *, parallel: bool = False
) -> BidBrief:
    """并行任务必须隔离表单。额外资料只供本次起草，不能写回用户选择的来源列表。"""
    if not parallel and not reference_ids:
        return brief
    draft = brief.model_copy(deep=True)
    if reference_ids:
        draft.techPlanSourceIds = [*brief.techPlanSourceIds, *reference_ids]
    return draft


async def _parallel_scoring_and_package(
    brief: BidBrief, reference_ids: list[str]
) -> tuple[ScoringResult, PackageResult]:
    """两项任务使用独立会话和表单。先检查阻断错误，再允许后续模型调用。"""
    from api.services.tenders.technical_package import draft_package
    from db.session import AsyncSessionLocal

    scoring_brief = brief.model_copy(deep=True)
    package_brief = _technical_input(brief, reference_ids, parallel=True)

    async def scoring_job():
        async with AsyncSessionLocal() as worker_db:
            return await _prepare_scoring_drafts(worker_db, scoring_brief)

    async def package_job():
        async with AsyncSessionLocal() as worker_db:
            return await draft_package(worker_db, package_brief)

    scoring, package = await asyncio.gather(scoring_job(), package_job(), return_exceptions=True)
    # gather 会把子任务取消也作为结果返回，取消不能按普通评分异常降级。
    if isinstance(scoring, BaseException) and not isinstance(scoring, Exception):
        raise scoring
    if isinstance(package, BaseException):
        raise package
    return scoring, package


async def _other_pledges(db: AsyncSession, brief: BidBrief) -> list[str]:
    """其他承诺是可选项，模型失败时沿用组卷器的默认处理。"""
    existing_titles = [item.title for item in brief.outlineItems if "承诺" in (item.title or "")]
    started = time.perf_counter()
    try:
        pledges = await _prepare_other_pledges(db, existing_titles)
        logger.info("other pledges generated: count=%d", len(pledges))
        return pledges
    except Exception as exc:
        logger.warning("其他承诺模型生成异常类型：%s", type(exc).__name__, exc_info=True)
        return []
    finally:
        logger.info("perf stage=other pledges seconds=%.3f", time.perf_counter() - started)


def _needs_technical_body(brief: BidBrief, source_tech_ids: set[str]) -> bool:
    """仅原始大纲里未完成且未被手工编辑的技术章节能触发自动补写。"""
    return any(
        not item.skipped
        and item.id in source_tech_ids
        and item.kind in {"tech_plan", "tech_chapter"}
        and (item.draftStatus or "").lower() not in {"manual", "edited"}
        and (not (item.draftBody or "").strip() or "未完整生成" in (item.draftBody or ""))
        for item in brief.outlineItems
    )


def _unused_source_notes(brief: BidBrief) -> list[str]:
    """即使不调用模型也要核对上传资料的来源，继续提示不匹配或待核验的文件。"""
    from api.services.tenders.technical_sources import user_sources

    notes: list[str] = []
    user_sources(brief.techPlanSourceIds, brief=brief, notes=notes)
    notes.append("本次未启用技术方案自动起草，上传技术资料未送入模型")
    return notes


async def _prepare_technical(
    db: AsyncSession,
    brief: BidBrief,
    plan: GenerationPlan,
    *,
    source_tech_ids: set[str],
    reference_ids: list[str],
    package_result: PackageResult | None,
) -> list[str]:
    """先尝试整包起草。技术包未产出时，仅允许本次需要生成的技术卷补写章节。"""
    notes: list[str] = []
    if plan.can_draft_technical:
        if package_result is None:
            from api.services.tenders.technical_package import draft_package

            package_result = await draft_package(db, _technical_input(brief, reference_ids))
        package, package_notes = package_result
        notes.extend(package_notes)
        if package:
            brief.technicalPackage = package
            return notes

        if brief.autoDraftTechPlan or _needs_technical_body(brief, source_tech_ids):
            from api.services.tenders.gen_tech_plan import draft_technical_plan

            # 起草器会自行校验来源，不提前重复读取资料，也不把临时引用写回用户表单。
            prepared, chapter_notes = await draft_technical_plan(
                db, _technical_input(brief, reference_ids)
            )
            brief.outlineItems = prepared.outlineItems
            brief.deviationLines = prepared.deviationLines
            brief.techScorecard = prepared.techScorecard
            return [*notes, *chapter_notes]

    if brief.techPlanSourceIds and not (brief.autoDraftTechPlan and plan.technical):
        notes.extend(_unused_source_notes(brief))
    return notes


async def _prepare_business_response(
    db: AsyncSession, brief: BidBrief, facts: list[dict]
) -> list[str]:
    """商务响应只回写章节、商务偏离行及表头，不替换技术卷资料。"""
    from api.services.tenders.gen_biz_resp import draft_business_response

    prepared, notes = await draft_business_response(
        db,
        brief,
        library_facts=facts,
        kb_ids=brief.bizRespKbIds,
    )
    brief.outlineItems = prepared.outlineItems
    brief.bizDeviationLines = prepared.bizDeviationLines
    brief.bizDevHeaders = prepared.bizDevHeaders
    return notes


async def prepare_drafts(
    db: AsyncSession,
    brief: BidBrief,
    plan: GenerationPlan,
    *,
    facts: list[dict],
    reference_ids: list[str],
    source_tech_ids: set[str],
) -> DraftResult:
    """按卷准备正文。评分失败可降级，技术包异常和任务取消必须传回调用方。"""
    notes: list[str] = []
    scoring_drafts: dict[str, str] = {}
    other_pledges: list[str] = []
    package_result = None

    if plan.business:
        # 只有两条路径都启用且有数据库会话时才并行。单卷与离线调用保持串行。
        if plan.can_draft_technical and db is not None:
            scoring, package_result = await _parallel_scoring_and_package(brief, reference_ids)
        else:
            try:
                scoring = await _prepare_scoring_drafts(db, brief)
            except Exception as exc:
                scoring = exc
        if isinstance(scoring, Exception):
            logger.warning("评分叙述预生成异常类型：%s", type(scoring).__name__, exc_info=scoring)
            notes.append(f"评分叙述预生成失败，已走降级：{scoring}")
        else:
            scoring_drafts = scoring
        other_pledges = await _other_pledges(db, brief)

    # 各阶段返回自己的提示，避免技术补写覆盖前面的评分降级信息。
    technical_notes = await _prepare_technical(
        db,
        brief,
        plan,
        source_tech_ids=source_tech_ids,
        reference_ids=reference_ids,
        package_result=package_result,
    )
    notes.extend(technical_notes)
    if plan.business and brief.autoDraftBizResp:
        notes.extend(await _prepare_business_response(db, brief, facts))

    # 扫描件事实和两种预生成正文通过已有的 catalog_facts 接口交给组卷器。
    catalog_facts = list(facts)
    if scoring_drafts:
        catalog_facts.append({"_scoring_drafts": scoring_drafts})
    if other_pledges:
        catalog_facts.append({"_other_pledges": other_pledges})
    return DraftResult(catalog_facts, notes)
