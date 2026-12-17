"""技术要求筛选和评分自查，整卷起草、单章补写及草稿检查共用。"""

from __future__ import annotations

import re

from api.services.tenders.schema import BidBrief, BidRequirement, DeviationLine


def technical_requirements(brief: BidBrief, invitation: str) -> list[BidRequirement]:
    """合并已确认要求、技术评分行及通用抽取结果。相同文本优先保留评分项。"""
    from api.services.tenders.classifier import extract_requirements

    rows = list(brief.bidRequirements or [])
    rows.extend(scoring_requirements(invitation))
    rows.extend(extract_requirements(invitation))
    seen = set()
    out = []
    for row in sorted(rows, key=lambda row: not is_scoring(row)):
        text = (row.text or "").strip()
        if not text or text in seen:
            continue
        scoring = is_scoring(row)
        if not scoring and (
            row.volume == "business"
            or row.category
            in {
                "qualification",
                "performance",
                "financial",
            }
        ):
            continue
        if (
            not scoring
            and row.volume != "technical"
            and row.category not in {"scoring", "technical"}
            and row.targetKind not in {"tech_plan", "tech_chapter", "tech_dev"}
        ):
            continue
        seen.add(text)
        out.append(row)
    return out


def is_scoring(req: BidRequirement) -> bool:
    return req.category.strip().lower() == "scoring" or req.scoreWeight is not None


def scoring_requirements(invitation: str) -> list[BidRequirement]:
    """仅在技术评分区段补取通用分类器可能遗漏的评分行。"""
    in_technical = False
    out = []
    for raw in (invitation or "").splitlines():
        line = raw.strip().strip("| ")
        compact = re.sub(r"\s+", "", line)
        if re.search(r"技术(?:部分|评分|评审|得分|指标)", compact):
            in_technical = True
        elif re.search(r"(?:商务|价格|报价)(?:部分|评分|评审|得分)", compact):
            in_technical = False
        if not in_technical or not 8 <= len(compact) <= 180:
            continue
        if not re.search(r"(?:评分|得分|分值|\d+(?:\.\d+)?分|技术参数|技术指标)", compact):
            continue
        if re.fullmatch(r"技术(?:部分|评分|评审|得分|指标)[：:]?", compact):
            continue
        out.append(
            BidRequirement(
                id=f"ts{len(out) + 1:02d}",
                text=compact[:120],
                category="scoring",
                strength=(
                    "mandatory"
                    if any(mark in compact for mark in ("★", "※", "必须", "不得"))
                    else "important"
                    if any(mark in compact for mark in ("▲", "重要性", "重要技术参数"))
                    else "general"
                ),
                volume="technical",
            )
        )
        if len(out) >= 30:
            break
    return out


def score_point_kind(req: BidRequirement) -> str:
    text = req.text or ""
    if req.category == "format" or any(
        mark in text for mark in ("排版", "页码", "暗标", "格式要求")
    ):
        return "格式要求"
    if req.strength == "mandatory" or any(
        mark in text for mark in ("★", "※", "必须", "不得", "应当")
    ):
        return "必须响应"
    if req.strength == "important" or any(mark in text for mark in ("▲", "重要性", "重要技术参数")):
        return "重要响应（负偏离扣分）"
    return "加分项" if is_scoring(req) else "必须响应"


def scorecard(
    requirements: list[BidRequirement], titles: list[str], deviations: list[DeviationLine]
) -> str:
    """自查表只供核对，不得当作章节正文。"""
    lines = ["评分点自查表（仅自检，不写入投标正文）", "类型｜招标评分点｜响应及证明｜所在章节"]
    if not requirements:
        lines.append("【待补充】｜未识别到技术评分项，请核对招标评分办法｜【待补充】｜【待补充】")
        return "\n".join(lines)
    by_requirement = {re.sub(r"\s+", "", d.requirement): d for d in deviations}
    for req in requirements:
        hit = by_requirement.get(re.sub(r"\s+", "", req.text))
        chapter = next((title for title in titles if title in (hit.response if hit else "")), "")
        chapter = chapter or (req.targetTitle if req.targetTitle in titles else "【待补充】")
        response = (hit.response if hit else "").strip() or "【待补充】"
        lines.append(f"{score_point_kind(req)}｜{req.text}｜{response}｜{chapter}")
    return "\n".join(lines)


def separate_scorecard(brief: BidBrief, requirements: list[BidRequirement]) -> BidBrief:
    """从偏离表分出评分响应，保持人工填写的其他行及原始顺序。"""
    scoring = [row for row in requirements if is_scoring(row)]
    texts = {re.sub(r"\s+", "", row.text) for row in scoring}
    checks, deviations = [], []
    for line in brief.deviationLines:
        if re.sub(r"\s+", "", line.requirement) in texts:
            checks.append(line)
        else:
            deviations.append(line)
    report = scorecard(scoring, [item.title for item in brief.outlineItems], checks)
    return brief.model_copy(update={"techScorecard": report, "deviationLines": deviations})
