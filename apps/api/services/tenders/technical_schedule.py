"""计划表取舍只依赖技术包、正文和招标工期，不修改 Word。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from api.services.tenders.body_tables import markdown_blocks
from api.services.tenders.format_rules import technical_chapter_key as chapter_key


def _has_schedule_topic(name, points):
    return any(term in name or any(term in p["title"] for p in points) for term in _SCHEDULE_TOPICS)


_SCHEDULE_TOPICS = ("施工", "实施", "进度", "计划")
_SCHEDULE_HEADERS = (
    ("阶段", "节点", "工序", "环节"),
    ("工作", "任务", "内容", "措施"),
    ("时间", "工期", "区间", "周期", "时序", "安排", "时限"),
    ("核验", "验收", "判据", "记录", "检查", "成果"),
)


def _schedule_cells(spec):
    columns = spec.get("columns") or []
    indices = [
        next((i for i, col in enumerate(columns) if any(term in col for term in terms)), None)
        for terms in _SCHEDULE_HEADERS
    ]
    stage, work, time, evidence = indices
    if (
        not spec.get("rows")
        or None in (stage, time, evidence)
        or len(set(indices) - {None}) != (4 if work is not None else 3)
    ):
        return None
    result = []
    for row in spec["rows"]:
        if max(i for i in indices if i is not None) >= len(row):
            return None
        # 旧版三列表把工作内容放在阶段列，保留这一回退规则。
        values = [str(row[i if i is not None else stage]).strip() for i in indices]
        if not all(values):
            return None
        result.append(values)
    return result


def _within_duration(rows, duration):
    limit = re.search(r"\d+", duration)
    for _, _, time, _ in rows:
        days = re.findall(
            r"(?i)\bD\s*(\d+)|(?:第|累计)?\s*(\d+)\s*(?:日历天|工作日|天|日)(?!期)", time
        )
        if any(not limit or not 0 < int(a or b) <= int(limit.group()) for a, b in days):
            return False
        if "工作日" in time and "工作日" not in duration:
            return False
        if re.search(r"\d+\s*[年月]", time):
            return False
    return True


def _schedule_from_prose(points, duration):
    """从评分项提取时间、工作和核验依据，证据不足时留空。"""
    evidence = re.compile(
        r"(?:^|[。；，])(?:并)?(?:以|通过|保存|留存|留有|保留)"
        r"([^；。]*(?:记录|台账|清单|纪要|凭证|签认|报表|确认)[^；。]*)"
    )
    deliverable = re.compile(
        r"(?:办理|建立|留存|形成|保存|保留)[^，；。]*(?:记录|台账|清单|纪要|凭证|签认|报表|确认)[^，；。]*"
    )
    shared_evidence = re.compile(r"核验方式以([^。；]+?)(?:作为依据|[。；]|$)")
    timing = re.compile(
        r"^(?:在|于)?([\u4e00-\u9fff]{2,18}?(?:阶段|期间|过程中|前|后|时))"
        r"(?=[，：:]|按|配合|组织|开展|提交|建立|落实|汇总|编制|办理|对|由|及时|严格)"
    )
    by_point = []
    for point in points:
        rows = []
        for block in markdown_blocks(point["body"]):
            if not isinstance(block, str):
                continue
            shared = shared_evidence.search(block)
            for sentence in re.split(r"[。！？；]", block):
                period = timing.search(sentence)
                if not period:
                    continue
                work = sentence[period.end() :].lstrip("，：:")
                proof = evidence.search(work)
                output = deliverable.search(work) if not proof else None
                verification = (
                    proof[1] if proof else output[0] if output else shared[1] if shared else ""
                )
                work = work[: proof.start()] if proof else work
                if not work.strip() or not verification:
                    continue
                when = period.group(1)
                stage = re.sub(r"(?:阶段|期间|过程中|前|后|时)$", "", when)
                row = [stage, work, when, verification]
                if row not in rows:
                    rows.append(row)
        if rows and _within_duration(rows, duration):
            by_point.append((point["id"], rows))
    if by_point:
        best = max(by_point, key=lambda entry: len(entry[1]))
        if len(best[1]) >= 2:
            return best
        if len(by_point) >= 2:
            return best[0], [row for _, rows in by_point for row in rows]
    return None, []


def chapter_schedules(chapters, points_by_chapter, specs, duration):
    """每个结构化计划只分配一次，已分配的章节不再接收第二张计划表。"""
    plans = {}
    for spec in specs:
        rows = _schedule_cells(spec)
        if not rows or not _within_duration(rows, duration):
            continue
        title = str(spec.get("title") or "")
        terms = [word for word in ("设计", "施工", "安装", "采购", "调试", "验收") if word in title]
        ranked = []
        for chapter in chapters:
            name = chapter["title"]
            points = points_by_chapter[name]
            if name in plans or (
                spec.get("chapter") and chapter_key(spec["chapter"]) != chapter_key(name)
            ):
                continue
            if not _has_schedule_topic(name, points):
                continue
            for point in points:
                score = sum(word in point["title"] for word in terms)
                ranked.append(
                    (
                        (score, sum(word in name for word in terms), "实施" in name),
                        name,
                        point["id"],
                    )
                )
        if ranked:
            _, name, point = max(ranked, key=lambda candidate: candidate[0])
            plans[name] = point, rows
    return plans


@dataclass(frozen=True)
class ChapterSchedule:
    """进度表只落到选中的评分项。其他评分项的普通表格原样保留。"""

    point_id: str | None = None
    table: dict | None = None
    replace: bool = False
    missing: bool = False


def choose_schedule(title, points, plans, duration: str) -> ChapterSchedule:
    """优先使用已分配的结构化计划，其次保留有效的正文表，最后才尝试按原文提取。"""
    target, rows = plans.get(title, (None, []))
    replace = False
    valid_markdown = False
    for point in points:
        for block in markdown_blocks(point["body"]):
            if not isinstance(block, dict):
                continue
            cells = _schedule_cells(block)
            if not cells:
                continue
            if rows and point["id"] == target:
                replace = True
            if _within_duration(cells, duration):
                valid_markdown = True

    if not rows:
        if valid_markdown or not _has_schedule_topic(title, points):
            return ChapterSchedule()
        target, rows = _schedule_from_prose(points, duration)
        if not rows:
            return ChapterSchedule(missing=True)
    return ChapterSchedule(
        point_id=target,
        table={"columns": ["阶段", "工作内容", "时间安排", "执行与核验方式"], "rows": rows},
        replace=replace,
    )


def schedule_date_note(invitation: str, delivery_days: int) -> str:
    """只引用明确给出的起止日期，不能把投标日当作开工日。"""
    from datetime import date

    source = re.sub(r"\s+", "", invitation)
    dates = {}
    for m in re.finditer(
        r"(?:计划)?(开工|开始|启动|竣工|完成|结束)(?:日期|时间)[:：]?(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})日?",
        source,
    ):
        try:
            value = date(*map(int, m.group(2, 3, 4)))
        except ValueError:
            continue
        dates.setdefault("start" if m.group(1) in {"开工", "开始", "启动"} else "end", value)
    labels = []
    if dates.get("start"):
        labels.append("招标文件计划开始日期：" + dates["start"].isoformat())
    if dates.get("end"):
        labels.append("招标文件计划完成日期：" + dates["end"].isoformat())
    if (
        dates.get("start")
        and dates.get("end")
        and delivery_days > 0
        and (dates["end"] - dates["start"]).days not in {delivery_days - 1, delivery_days}
    ):
        labels.append(
            "计划起止日期与给定日历工期存在口径差异，须核定后换算绝对节点，不擅自改写招标日期"
        )
    return "；".join(labels) + ("。" if labels else "")


def contract_duration(invitation: str) -> str:
    """计划表使用招标原文的工期和单位，不自行换算工作日。"""
    stated = re.search(
        r"(?:计划|总)工期[\s|：:]*([^\n|。；，,\d]*\d+\s*(?:日历天|工作日|天|日))", invitation
    )
    return stated.group(1).strip() if stated else ""
