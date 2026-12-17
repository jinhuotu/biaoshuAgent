"""按既有大纲起草技术方案。先匹配本项目资料、分离评分自查，再填充可编辑章节。"""

from __future__ import annotations

import json
import logging
import re

from sqlalchemy.ext.asyncio import AsyncSession

from api.services.tenders import technical_scoring, technical_sources
from api.services.tenders.assets import load_invitation_text
from api.services.tenders.generation_parallel import complete_json, ordered_generation
from api.services.tenders.knowledge_recall import style_guide as _style_guide
from api.services.tenders.prompts import get_prompt
from api.services.tenders.schema import BidBrief, BidRequirement, DeviationLine
from api.services.tenders.scoring_basis import score_item_kind
from api.services.tenders.tech_text import is_tech_chapter_kind
from api.services.tenders.technical_scoring import separate_scorecard
from api.services.tenders.technical_sources import build_source_index, user_sources_for
from api.services.tenders.technical_upload import save_tech_source as save_tech_source
from common.config import get_settings
from common.errors import AppError, ErrorCode

# 保留旧调用方使用的导入名，评分和资料模块不通过这些别名互相调用。
_is_scoring = technical_scoring.is_scoring
_technical_requirements = technical_scoring.technical_requirements
_score_point_kind = technical_scoring.score_point_kind
_scorecard = technical_scoring.scorecard
_scoring_requirements = technical_scoring.scoring_requirements
pending_sources = technical_sources.pending_sources
_user_sources = technical_sources.user_sources
_source_dir = technical_sources.source_dir
_source_file_limit = technical_sources.source_file_limit

logger = logging.getLogger("api.tenders.gen_tech_plan")
_ROUTE_TOPICS = {
    "goods": "技术参数逐条响应；技术响应/偏离表；配置说明；证明材料清单",
    "service": (
        "总体服务方案；质量保证体系；应急预案（风险识别、应对动作、响应时间线、物资清单）；团队配置"
    ),
    "engineering": (
        "施工部署；主要施工方案及技术措施；质量保证；安全生产；"
        "进度计划；应急预案；文明施工与环保；资源配备"
    ),
}
_ROUTE_LABELS = {"goods": "货物", "service": "服务", "engineering": "工程"}


def _facts(brief: BidBrief) -> str:
    rows = []
    for label, value in (
        ("投标人", brief.bidderName),
        ("项目名称", brief.projectName),
        ("项目内容", brief.bidContent),
    ):
        if str(value or "").strip():
            rows.append(f"{label}：{str(value).strip()}")
    # Schema defaults are not evidence of a promised duration or quality target.
    if brief.deliveryDays > 0:
        rows.append(f"工期/交货期：{brief.deliveryDays} 日")
    if brief.quality:
        rows.append(f"质量目标：{brief.quality}")
    return "\n".join(rows) or "（未提供可核实的项目事实）"


def _narrative_fallback(title: str, requirements: list[BidRequirement], brief: BidBrief) -> str:
    """Deterministic narrative fallback when no evidence source is available."""
    names = [
        req.text.strip()
        for req in requirements
        if score_item_kind(req.text, req.text) != "evidence"
    ]
    topic = "；".join(names[:5]) or title
    project = (brief.projectName or "本项目").strip()
    quality = (brief.quality or "质量要求").strip()
    return (
        f"{project}围绕{topic}组织本章响应，依据评分细则逐项说明实施思路。\n"
        f"我方理解，本章重点是把目标、组织、管理、控制和验收衔接起来，形成可执行的工作闭环。\n"
        f"我方将结合项目实际安排工作界面、过程检查、风险识别和纠偏程序，持续核对{quality}，并保留必要记录。"
    )


def _decode_payload(raw: str, titles: list[str]) -> tuple[list[tuple[str, str]], list[dict]]:
    text = (raw or "").lstrip("\ufeff \t\r\n")
    try:
        # Some reasoning models append analysis after a complete JSON answer.
        # raw_decode preserves Chinese quotes inside the JSON strings.
        payload, _ = json.JSONDecoder().raw_decode(text)
    except json.JSONDecodeError:
        from api.services.layouts.parse import extract_json_object

        try:
            payload = extract_json_object(raw, prefer_keys=("chapters", "deviations"))
        except AppError as exc:
            if exc.status_code != 422:
                raise
            payload = {}
    if not isinstance(payload, dict):
        payload = {}
    chapters = payload.get("chapters")
    if not isinstance(chapters, list):
        chapters = []
    pairs = []
    for row in chapters:
        if isinstance(row, dict):
            title, body = row.get("title"), row.get("body")
            if not isinstance(title, str) or not isinstance(body, str):
                continue
            title, body = title.strip(), body.strip()
            if title in titles and body and title not in [p[0] for p in pairs]:
                pairs.append((title, body))
    # 只接收原目录中有正文的章节，缺章由调用方按标题重试。
    return pairs, payload.get("deviations") if isinstance(payload.get("deviations"), list) else []


async def draft_technical_plan(
    db: AsyncSession,
    brief: BidBrief,
    *,
    client=None,
    recall=None,
) -> tuple[BidBrief, list[str]]:
    """在副本上起草，仅填充已有且未人工编辑的技术章节。"""
    from api.services.tenders.quote import validate_quote_source

    brief = brief.model_copy(deep=True)
    quote_notes = validate_quote_source(brief)
    editable = [
        i
        for i in brief.outlineItems
        if not i.skipped
        and is_tech_chapter_kind(i.kind)
        and (i.draftStatus or "").lower() not in {"edited", "manual"}
        and (
            not (i.draftBody or "").strip()
            or i.draftStatus == "drafted"
            or "未完整生成" in (i.draftBody or "")
        )
    ]
    invitation = load_invitation_text(brief.invitationId)
    source_notes = quote_notes + (
        ["技术标：邀请书正文为空，技术评分项依据【待补充】；请重新识别邀请书"]
        if not invitation
        else []
    )
    source_ids = brief.techPlanSourceIds
    evidence_enabled = get_settings().evidence_enabled
    pending = []
    source_index = (
        build_source_index(source_ids, brief=brief, notes=source_notes, pending=pending)
        if evidence_enabled
        else []
    )
    if pending:
        source_notes.append(
            "待核验资料："
            + "\n".join(
                f"{row['label']}｜{row['状态']}｜{row['原因']}｜{row['首段 40 字']}"
                for row in pending
            )
        )
    all_requirements = _technical_requirements(brief, invitation)
    pending_without_evidence = bool(
        pending
        and not source_index
        and not any(
            score_item_kind(req.text, req.text) in {"narrative", "mixed"}
            for req in all_requirements
        )
    )
    user_source_text = (
        "" if evidence_enabled else _user_sources(source_ids, brief=brief, notes=source_notes)
    )
    requirements = [r for r in all_requirements if not _is_scoring(r)][:60]
    brief = separate_scorecard(brief, all_requirements)
    from api.services.tenders.classifier import classify_procurement_type

    route = classify_procurement_type(
        "\n".join((brief.techPlanNote or "", brief.bidContent or "", invitation)),
        [i.title for i in brief.outlineItems],
    )
    if not editable:
        covered = {re.sub(r"\s+", "", d.requirement) for d in brief.deviationLines}
        deviations = list(brief.deviationLines)
        for req in requirements:
            if re.sub(r"\s+", "", req.text) in covered:
                continue
            chapter = (
                req.targetTitle if req.targetTitle in {i.title for i in brief.outlineItems} else ""
            )
            deviations.append(
                DeviationLine(
                    seq=str(len(deviations) + 1),
                    requirement=req.text,
                    response=f"【待补充】；证明材料：【待补充】（见「{chapter}」）"
                    if chapter
                    else "【待补充】；证明材料：【待补充】（章节位置【待补充】）",
                    deviation="待确认",
                )
            )
        return brief.model_copy(update={"deviationLines": deviations}), [
            *source_notes,
            "技术章节均已人工编辑或无可填章节，未覆盖原文",
            brief.techScorecard,
        ]
    knowledge = []
    if getattr(brief, "techPlanKbIds", []):
        if recall is None:
            from api.services.tenders.knowledge_recall import recall_knowledge

            recall = recall_knowledge
        knowledge, _ = await recall(
            db,
            invitation,
            getattr(brief, "techPlanKbIds", []),
            query=f"{_ROUTE_LABELS[route]}技术方案 {_ROUTE_TOPICS[route]}",
            quiet=True,
            bidder_name=brief.bidderName,
        )
    from api.services.tenders.tech_draft import load_past

    historical = []
    if db is not None:
        for item in editable[:8]:
            samples, _ = await load_past(db, item, getattr(brief, "techPlanKbIds", []), brief=brief)
            historical.extend(samples[:2])
    style = _style_guide(
        [str(x.get("content") or "") for x in knowledge[:4] if isinstance(x, dict)] + historical[:8]
    )
    if (
        client is None
        and not pending_without_evidence
        and not any(
            score_item_kind(req.text, req.text) in {"narrative", "mixed"}
            for req in all_requirements
        )
    ):
        from api.services.models.runtime import build_llm_client

        client = await build_llm_client(db, "pro")
    titles = [i.title for i in editable]
    user_input = "\n\n".join(
        x
        for x in (
            (brief.techPlanNote or "").strip(),
            user_source_text,
        )
        if x
    )
    sections = [
        "【用户输入，最高优先级】\n" + (user_input or "（无）"),
        "【招标技术要求】\n"
        + ("\n".join(f"{n + 1}. {r.text}" for n, r in enumerate(requirements)) or "（未提取到）"),
        "【知识库与历史技术标写法参考，仅保留结构，不含历史数据】\n" + style,
        "【本项目事实】\n" + _facts(brief),
        f"【采购类型】{_ROUTE_LABELS[route]}类\n【实质技术响应主题】{_ROUTE_TOPICS[route]}",
    ]
    pairs: list[tuple[str, str]] = []
    devs: list[dict] = []
    generated_count = 0
    pro_call_count = 0
    chapter_sources = {}
    if evidence_enabled:
        # 单独的“技术方案”总章没有细分标题。多章时仍严格按章节匹配，避免串用资料。
        single_chapter = sum(
            is_tech_chapter_kind(item.kind) and not item.skipped for item in brief.outlineItems
        ) == 1
        for title in titles:
            chapter_sources[title] = user_sources_for(
                source_index,
                chapter_title=title,
                project_name=brief.projectName if single_chapter else "",
                requirements=[req for req in all_requirements if req.targetTitle == title],
                notes=source_notes,
            )

    def source_sections(group):
        if not evidence_enabled:
            return []
        return [
            "仅使用本章节已核验的证据作为事实。缺件保留【待补充】，不得编造事实。",
            *(f"【章节证据：{title}】\n{chapter_sources[title]}" for title in group),
        ]

    async def generate_group(group):
        nonlocal pro_call_count
        if pending_without_evidence:
            return [(title, "【待补充】本卷无可检索的上传资料") for title in group], []
        if client is None:
            return [
                (
                    title,
                    _narrative_fallback(
                        title,
                        [req for req in all_requirements if req.targetTitle == title],
                        brief,
                    ),
                )
                for title in group
            ], []
        pro_call_count += 1
        raw = await complete_json(
            client,
            [
                {
                    "role": "system",
                    "content": (
                        get_prompt(
                            "tech_plan_system",
                            route_label=_ROUTE_LABELS[route],
                            route_topics=_ROUTE_TOPICS[route],
                        )
                    ),
                },
                {
                    "role": "user",
                    "content": "\n\n".join(
                        [
                            *sections,
                            *source_sections(group),
                            "【本轮仅允许填充的既有章节标题，按此顺序】\n" + "\n".join(group),
                        ]
                    ),
                },
            ],
            mode="pro",
        )
        group_pairs, group_devs = _decode_payload(raw, group)
        group_pairs = [(title, body) for title, body in group_pairs if "未完整生成" not in body]
        returned = {title for title, _ in group_pairs}
        for title in group:
            if title in returned:
                continue
            pro_call_count += 1
            retry = await complete_json(
                client,
                [
                    {
                        "role": "system",
                        "content": get_prompt(
                            "tech_plan_system",
                            route_label=_ROUTE_LABELS[route],
                            route_topics=_ROUTE_TOPICS[route],
                        ),
                    },
                    {
                        "role": "user",
                        "content": "\n\n".join(
                            [
                                *sections,
                                *source_sections([title]),
                                "Return chapters JSON with a complete body "
                                "for this existing chapter only: "
                                + title,
                            ]
                        ),
                    },
                ],
                mode="pro",
            )
            repaired, extra_devs = _decode_payload(retry, [title])
            if not repaired or any("未完整生成" in body for _, body in repaired):
                raise AppError(
                    ErrorCode.VALIDATION,
                    f"技术章节「{title}」未返回有效正文，请重试生成",
                    status_code=422,
                )
            group_pairs.extend(repaired)
            group_devs.extend(extra_devs)
        return group_pairs, group_devs

    group_size = 1 if evidence_enabled else 2
    groups = [titles[start : start + group_size] for start in range(0, len(titles), group_size)]
    results = await ordered_generation(
        [lambda group=group: generate_group(group) for group in groups],
        stage="technical_plan",
        labels=[" / ".join(group) for group in groups],
    )
    logger.info(
        "generation stage=technical_plan pro_calls=%s chapters=%s", pro_call_count, len(titles)
    )
    for group_pairs, group_devs in results:
        generated_count += len(group_pairs)
        pairs.extend(group_pairs)
        devs.extend(group_devs)
    drafted = dict(pairs)
    # 保留人工填写的偏离行，仅为未覆盖的要求补行。
    existing = {re.sub(r"\s+", "", d.requirement) for d in brief.deviationLines}
    deviations = list(brief.deviationLines)
    for req in requirements:
        if re.sub(r"\s+", "", req.text) in existing:
            continue
        hit = next(
            (
                d
                for d in devs
                if isinstance(d, dict) and str(d.get("requirement") or "").strip() == req.text
            ),
            None,
        )
        # 评分项已移入自查表。普通方案要求有明确响应时保留，未返回时不虚增偏离行。
        if score_item_kind(req.text, req.text) != "evidence" and not str(
            (hit or {}).get("response") or ""
        ).strip():
            continue
        chapter = str((hit or {}).get("chapter") or "").strip()
        valid_titles = [i.title for i in brief.outlineItems]
        if chapter not in valid_titles:
            chapter = req.targetTitle if req.targetTitle in valid_titles else ""
        response = str((hit or {}).get("response") or "【待补充】").strip()
        deviation = str((hit or {}).get("deviation") or "待确认").strip()
        evidence = str((hit or {}).get("evidence") or "【待补充】").strip()
        deviations.append(
            DeviationLine(
                seq=str(len(deviations) + 1),
                requirement=req.text,
                response=f"{response}；证明材料：{evidence}（见「{chapter}」）"
                if chapter
                else f"{response}；证明材料：{evidence}（章节位置【待补充】）",
                deviation=deviation,
            )
        )
    updated = [
        i.model_copy(update={"draftBody": drafted[i.title], "draftStatus": "drafted"})
        if i.title in drafted and i in editable
        else i
        for i in brief.outlineItems
    ]
    notes = [
        *source_notes,
        f"技术方案已填充 {generated_count} 个既有章节",
        brief.techScorecard,
    ]
    return brief.model_copy(update={"outlineItems": updated, "deviationLines": deviations}), notes
