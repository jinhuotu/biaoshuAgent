"""技术章节导语与招标事实。生成和清理使用同一组导语模板。"""

import hashlib
import re

from api.services.tenders.format_rules import peel_toc_lead

_FACT_LABELS = {
    "projectName": "项目名称",
    "project": "项目名称",
    "scope": "招标范围",
    "contractScope": "合同范围",
    "durationDays": "工期",
    "deliveryDays": "工期",
    "quality": "质量标准",
    "constructionSite": "建设地点",
    "engineeringObject": "工程对象",
    "technicalInput": "技术输入",
    "bidValidityDays": "投标有效期",
    "bidBondYuan": "投标保证金",
    "建设地点": "建设地点",
    "计划工期": "工期",
    "项目名称": "项目名称",
}
_INTRO_STARTS = (
    "针对“{title}”的任务边界，先拆解{points}",
    "围绕“{title}”的实施链条，安排{points}",
    "以“{title}”的验收结果为牵引，落实{points}",
)
_INTRO_ENDINGS = (
    "围绕{point}留存过程记录并核对责任接口。",
    "按{point}的审查结果安排后续工作。",
    "在{point}的交接环节确认成果清单。",
    "对{point}留存检查和整改记录。",
)
_INTRO_DETAILS = (
    "，先把输入条件、责任接口和验收证据排成闭环",
    "，同步梳理前置条件、过程控制与成果确认",
    "，将关键动作、复核节点和留痕要求逐项落位",
    "，按成果清单、责任人和复核频次组织执行",
    "，把风险触发、处置动作和关闭标准连成链条",
    "，明确资料版本、审批边界及后续交接方式",
    "，围绕可交付成果建立检查顺序和反馈路径",
    "，把本项要求转成现场可执行的检查口径",
)


def _invitation_validity_phrase(source):
    """只有招标原文明确给出数值和单位时才写入有效期。"""
    match = re.search(r"投标有效期[^\d\r\n]*(\d+)\s*(日历天|工作日|天|日)", source)
    if not match:
        return "投标有效期满足招标文件要求"
    return f"投标有效期为{match.group(1)}{match.group(2)}"


def _intro_fact_parts(
    chapter, brief, *, first: bool, facts: dict, source: str, duration: str
) -> list[str]:
    values: dict[str, str] = {}
    project = str(getattr(brief, "projectName", "") or "").strip()
    if project:
        values["项目名称"] = project
    if duration:
        values["工期"] = duration
    scope = str(getattr(brief, "bidContent", "") or "").strip()
    if scope:
        values["招标范围"] = scope
    bond = getattr(brief, "bidBondYuan", None)
    if bond is not None:
        values["投标保证金"] = f"{bond:g}元"
    for key, value in facts.items():
        label = _FACT_LABELS.get(str(key))
        value = str(value or "").strip()
        if label and value and label not in values:
            values[label] = value

    if first:
        ordered = ["项目名称", "工期", "质量标准", "招标范围"]
        parts = [f"{label}为{values[label]}" for label in ordered if label in values]
        parts.append(_invitation_validity_phrase(source))
        if "投标保证金" in values:
            parts.append(f"投标保证金为{values['投标保证金']}")
        return parts

    if "设计" in chapter:
        scope = re.search(r"设计招标范围[：:]([^。\n]+)", source)
        terms = re.findall(
            r"[\u4e00-\u9fff]{2,}设计", scope.group(1) if scope else values.get("招标范围", "")
        )
        if terms:
            return ["设计交付核对" + "、".join(term.removeprefix("本项目的") for term in terms[:2])]
    if any(token in chapter for token in ("施工", "实施", "进度", "计划", "安装")) and duration:
        return [f"以{duration}的合同工期约束工序衔接"]
    if any(token in chapter for token in ("交付", "验收", "服务", "维护")):
        scope = re.search(r"竣工验收(?:及|和|与)移交(?:备案)?", values.get("招标范围", ""))
        if scope:
            return [f"将{scope.group()}纳入交接核验"]
    if any(token in chapter for token in ("质量", "检验", "验收")) and values.get("质量标准"):
        return [f"按合同质量标准（{values['质量标准']}）复核成果"]
    return []


def chapter_intro(chapter, brief, *, display_title=None, first=False, source="", duration=""):
    package = brief.technicalPackage if isinstance(brief.technicalPackage, dict) else {}
    source_title = str(chapter or "").strip() or "本章"
    chapter_title = peel_toc_lead(str(display_title or source_title))
    sections = [
        str(row.get("title") or "").strip()
        for row in package.get("sections", [])
        if isinstance(row, dict) and str(row.get("chapter") or "").strip() == source_title
    ]
    sections = list(dict.fromkeys(item for item in sections if item))
    facts = package.get("chapterFacts") if isinstance(package.get("chapterFacts"), dict) else {}
    points = [peel_toc_lead(item).replace(chapter_title, chapter_title[-2:]) for item in sections]
    fact_parts = _intro_fact_parts(
        chapter_title, brief, first=first, facts=facts, source=source, duration=duration
    )
    point_text = "、".join(points[:2]) or "评分要点、实施边界与验收条件"
    digest = hashlib.sha1(peel_toc_lead(source_title).encode("utf-8")).digest()
    start = _INTRO_STARTS[digest[0] % len(_INTRO_STARTS)].format(
        title=chapter_title, points=point_text
    )
    detail = _INTRO_DETAILS[digest[2] % len(_INTRO_DETAILS)]
    facts_text = "。".join(fact_parts)
    ending = _INTRO_ENDINGS[digest[1] % len(_INTRO_ENDINGS)].format(
        point=points[-1] if points else "评分要求"
    )
    return start + detail + "。" + (facts_text + "。" if facts_text else "") + ending
