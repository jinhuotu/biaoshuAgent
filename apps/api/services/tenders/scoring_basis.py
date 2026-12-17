"""从原表读取评分点、匹配响应章节并标明引用出处。这里不访问模型或起草正文。"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace

_EVIDENCE_TERMS = (
    "证书",
    "执照",
    "证明",
    "扫描件",
    "截图",
    "合同",
    "报表",
    "报告",
    "许可证",
    "发票",
    "凭证",
    "资质文件",
    "缴税",
    "社保",
    "信用中国",
    "公示系统",
)
_NARRATIVE_TERMS = (
    "方案",
    "措施",
    "计划",
    "体系",
    "管理",
    "控制",
    "组织",
    "部署",
    "承诺",
    "建议",
    "理解",
    "分析",
    "目标",
    "安排",
    "程序",
    "说明",
    "流程",
    "构想",
    "对策",
)


def score_item_kind(item_name: str, criterion: str) -> str:
    """区分证据、方案和混合评分项，决定后续的响应方式。"""
    text = f"{item_name or ''}{criterion or ''}"
    evidence = any(term in text for term in _EVIDENCE_TERMS)
    narrative = any(term in text for term in _NARRATIVE_TERMS)
    if evidence and narrative:
        return "mixed"
    if evidence:
        return "evidence"
    return "narrative"


@dataclass(frozen=True)
class ScoringPoint:
    clause_no: str
    group: str
    group_score: int | None
    item: str
    item_score_min: int | None
    item_score_max: int | None
    criterion: str
    source_block: int
    target_section: str = ""


_CHAPTER = re.compile(r"^第[一二三四五六七八九十百0-9]+章")
_SCORE = re.compile(
    r"(?:[（(]\s*(?P<wrapped>\d+)\s*分\s*[）)]|"
    r"(?<![\d.．\-－–—~～至(（])(?:(?P<zero>0)\s*[-－–—~～至]\s*)?(?P<plain>\d+)\s*分)\s*$"
)
_CLAUSE = re.compile(
    r"(?:\d+(?:\.\d+)*\s*(?:[（(]\d+[）)])?|"
    r"[（(][一二三四五六七八九十0-9]+[）)]|\d+[.、]\d+(?:\.\d+)*)"
)
_EVALUATION = re.compile(
    r"(?:第[一二三四五六七八九十百0-9]+章)?(?:评标|评审)办法(?:[（(][^）)]+[）)])?"
)
_TOTAL_ENTRY = re.compile(
    r"(?:^|[；;])\s*(?:[（(][一二三四五六七八九十0-9]+[）)])?"
    r"\s*([^：:；;]+?)[：:]\s*(\d+)\s*分"
)


def _score(text):
    match = _SCORE.search(text)
    if not match or re.search(r"[\-－–—~～至.．]\s*$", text[: match.start()]):
        return text.strip(), None, None
    return (
        text[: match.start()].strip(),
        0 if match["zero"] else None,
        int(match["wrapped"] or match["plain"]),
    )


def _item_name(text):
    return re.sub(r"^\s*(?:[（(]\d+[）)]|\d+[.、])\s*", "", text).strip()


def criterion_name(text: str) -> str:
    """从评分细则移除分值、编号和空白，供技术包匹配及评分正文共用。"""
    label, _, _ = _score(re.sub(r"\s+", "", text))
    return _item_name(label)


def _title(text):
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"^\s*(?:\(?\d+\)|[一二三四五六七八九十]+、|\d+[.、])\s*", "", text)
    return re.sub(r"\s+", "", text).removesuffix("及附录")


def read_scoring_points(invitation, scoring_result=None, *, blocks=None, notes=None):
    """原表决定分值。已有抽取结果仅用于核对相同评分细则的差异。"""
    notes = [] if notes is None else notes
    if blocks is None:
        blocks = (
            (i, line.strip(), [line.split("|")] if "|" in line else [])
            for i, line in enumerate(invitation.splitlines())
        )
    extracted_scores = {
        row["requirement"].strip(): row.get("maxScore")
        for row in (scoring_result or {}).get("rows", [])
        if isinstance(row, dict)
        and isinstance(row.get("requirement"), str)
        and isinstance(row.get("maxScore"), int | float)
    }
    active = False
    totals = {}
    points = []
    clause = group = subgroup = ""
    group_score = None
    nested = None
    group_points = []

    def flush_nested():
        nonlocal nested
        if nested:
            parent, children = nested
            declared = parent.item_score_max
            scores = [point.item_score_max for point in children]
            if not children or (len(children) == 1 and parent.criterion):
                group_points.append(parent)
            else:
                group_points.extend(children)
                if None not in scores and sum(scores) != declared:
                    notes.append(f"评分子组{parent.item}原表{declared}分，细项合计{sum(scores)}分")
            nested = None

    def flush_group():
        flush_nested()
        if any(point.item_score_max is not None for point in group_points):
            points.extend(group_points)
        group_points.clear()

    for number, heading, rows in blocks:
        compact = re.sub(r"\s+", "", heading)
        if not rows:
            if _EVALUATION.fullmatch(compact):
                active = True
            elif active and _CHAPTER.match(compact):
                break
        if not active:
            continue
        for row in rows:
            cells = [cell.strip() for cell in row]
            if len(cells) != 4:
                continue
            number_cell, group_cell, item_cell, criterion = cells
            entries = _TOTAL_ENTRY.findall(criterion)
            if len(entries) >= 2:
                flush_group()
                clause = group = subgroup = ""
                for name, total in entries:
                    totals[name.strip()] = int(total)
                continue
            found = bool(_CLAUSE.fullmatch(number_cell))
            row_clause = unicodedata.normalize("NFKC", number_cell)
            name, _, declared = _score(group_cell)
            group_heading = bool(
                "评分标准" in group_cell or re.search(r"[（(]\s*\d+\s*分\s*[）)]$", group_cell)
            )
            child_number = bool(re.fullmatch(r"[（(][一二三四五六七八九十0-9]+[）)]", number_cell))
            if group_heading and (
                name.removesuffix("评分标准") != group
                or (found and not child_number and row_clause != clause)
            ):
                flush_group()
                clause = row_clause if found else ""
                group = name.removesuffix("评分标准").strip()
                group_score = totals.get(group, declared)
                if declared is not None and group in totals and declared != totals[group]:
                    notes.append(f"评分组{group}分值组成{totals[group]}分，评分表{declared}分")
                subgroup = ""
            elif (group_cell and not group_heading) or (
                number_cell and not child_number and row_clause != clause
            ):
                flush_group()
                clause = group = subgroup = ""
            if not group or "报价" in group or not (item_cell or criterion):
                continue
            item, item_min, item_max = _score(item_cell)
            detail, detail_min, detail_max = _score(criterion)
            if item_cell and not (
                nested and nested[0].item == _item_name(item).removesuffix("评分标准")
            ):
                flush_nested()
                if (
                    item.endswith("评分标准")
                    and not re.match(r"^\d+、", item)
                    and detail_max is not None
                ):
                    subgroup = item.removesuffix("评分标准")
                elif (
                    item_max is not None
                    and item_min is None
                    and re.search(r"[（(]\s*\d+\s*分\s*[）)]$", item_cell)
                ):
                    parent = ScoringPoint(
                        clause,
                        group,
                        group_score,
                        _item_name(item).removesuffix("评分标准"),
                        detail_min,
                        item_max,
                        criterion,
                        number,
                    )
                    nested = (parent, [])
            if nested:
                name = _item_name(detail)
                if name:
                    point = ScoringPoint(
                        clause, group, group_score, name, detail_min, detail_max, criterion, number
                    )
                    nested[1].append(point)
                continue
            original = criterion or item_cell
            name = _item_name(detail if subgroup or not item else item)
            if not name:
                continue
            minimum, maximum = (
                (detail_min, detail_max) if detail_max is not None else (item_min, item_max)
            )
            if (
                maximum is not None
                and original in extracted_scores
                and extracted_scores[original] != maximum
            ):
                notes.append(
                    f"{clause} {name}：原表{maximum}分，已有抽取结果{extracted_scores[original]}分"
                )
            group_points.append(
                ScoringPoint(
                    clause, subgroup or group, group_score, name, minimum, maximum, original, number
                )
            )
    flush_group()
    for name in dict.fromkeys(point.group for point in points):
        rows = [point for point in points if point.group == name]
        maxima = [point.item_score_max for point in rows]
        expected = rows[0].group_score
        if expected is not None and None not in maxima and sum(maxima) != expected:
            notes.append(f"评分组{name}原表{expected}分，子项合计{sum(maxima)}分")
    return points


def title_similarity(left, right):
    left, right = _title(left), _title(right)
    if not left or not right:
        return 0
    if left == right:
        return 1

    def grams(text):
        return {text[i : i + 2] for i in range(len(text) - 1)}

    a, b = grams(left), grams(right)
    overlap = len(a & b) / max(1, len(a | b))
    if (left in right or right in left) and abs(len(left) - len(right)) <= 4:
        return max(0.7, overlap)
    return overlap if overlap >= 0.7 else 0


def match_scoring_sections(points, sections, notes):
    """按章节原题和原件中的编制提示匹配，歧义和缺项写入提示。"""
    groups = dict.fromkeys(point.group for point in points)
    candidates = []
    for group in groups:
        for title, cue in sections:
            score = max(title_similarity(group, title), title_similarity(group, cue))
            if score:
                candidates.append((score, group, title))
    matches = {}
    used = set()
    for _, group, title in sorted(candidates, key=lambda row: -row[0]):
        if group in matches or title in used:
            note = f"章节与评分组存在多义：{title} / {group}"
            if note not in notes:
                notes.append(note)
            continue
        matches[group] = title
        used.add(title)
    for group in (name for name in groups if name not in matches):
        total = next(point.group_score for point in points if point.group == group)
        notes.append(
            f"评分组{group}（{total if total is not None else '分值未标注'}分）在目录中无对应章节"
        )
    return [replace(point, target_section=matches.get(point.group, "")) for point in points]


def word_scoring_blocks(doc):
    """保留原件正文的块序号和表格边界，便于回查评分条款。"""
    from docx.oxml.ns import qn

    def text(el):
        return "".join(node.text or "" for node in el.iter(qn("w:t"))).strip()

    for i, el in enumerate(doc.element.body):
        if el.tag == qn("w:tbl"):
            yield (
                i,
                "",
                [
                    [text(cell) for cell in row.findall(qn("w:tc"))]
                    for row in el.findall(qn("w:tr"))
                ],
            )
        elif el.tag == qn("w:p"):
            yield i, text(el), []


_ENTITY_SCORE_TERMS = re.compile(
    r"人员|姓名|性别|年龄|职务|身份证|职称|证书|项目经理|负责人|法人|代表|公司|企业|单位|住所|地址|电话|传真|网址|邮编|成立|营业期限|注册资本|信用代码|资质|业绩|财务|净资产|营收"
)
_EXCLUDED_CHAPTER = re.compile(r"^第[一二三四五六七八九十0-9]+章\s*(?:评标|评审)办法")
_FORMAT_CHAPTER = re.compile(r"^第[一二三四五六七八九十0-9]+章\s*(?:投标|响应)文件格式")


def _citation_grams(text: str) -> set[str]:
    compact = re.sub(r"\s+", "", str(text or ""))
    return {compact[i : i + 2] for i in range(max(0, len(compact) - 1))}


def _citation_overlap(left: str, right: str) -> float:
    a, b = _citation_grams(left), _citation_grams(right)
    return len(a & b) / max(1, len(a | b))


def _fact_records(value):
    if isinstance(value, dict):
        value = value.get("clauses", value.get("facts", value))
    if isinstance(value, dict):
        rows = []
        for key, item in value.items():
            if isinstance(item, dict):
                name = str(item.get("name") or key)
                text = str(item.get("value") or "").strip()
                clause = str(key)
            else:
                name, text, clause = str(key), str(item or "").strip(), str(key)
            if text:
                rows.append((clause, name, text))
        return rows
    rows = []
    for item in value or ():
        if not isinstance(item, dict):
            continue
        clause = str(item.get("clause") or item.get("clause_no") or item.get("number") or "")
        name = str(item.get("name") or item.get("field") or item.get("label") or "")
        text = str(item.get("value") or item.get("text") or "").strip()
        if text:
            rows.append((clause, name, text))
    return rows


def source_citation(point, blocks, uploaded=(), library_facts=()):
    """先查前附表和原件，再查本次上传及资料库。主体类信息不取自招标要求。"""

    def item_value(text):
        match = re.match(r"^" + re.escape(point.item) + r"\s*[:：]\s*(.+)$", text.strip())
        if match and not re.search(r"我方承诺|本公司保证", match[1]):
            return match[1]
        return ""

    query = f"{point.item} {point.criterion}"
    entity_only = bool(_ENTITY_SCORE_TERMS.search(query))

    if not entity_only:
        best = None
        for clause, name, value in _fact_records(library_facts):
            score = max(_citation_overlap(query, name), _citation_overlap(point.item, name))
            if score >= 0.5 and (best is None or score > best[0]):
                best = (score, clause, value)
        if best is not None:
            return best[2], f"【招标原文·前附表 {best[1]}】"

    # Word 原件可能以迭代器传入。下方需多次遍历同一批块，不能在识别章节时耗尽。
    if not isinstance(blocks, list | tuple):
        blocks = tuple(blocks)
    chapter_names = [
        str(heading).strip() for _, heading, _ in blocks if _CHAPTER.match(str(heading).strip())
    ]
    excluded_found = any(
        _EXCLUDED_CHAPTER.match(name) or _FORMAT_CHAPTER.match(name) for name in chapter_names
    )
    active_chapter = ""
    placeholder_count: dict[str, int] = {}
    for _, heading, _ in blocks:
        heading = str(heading).strip()
        if _CHAPTER.match(heading):
            active_chapter = heading
        if any(token in heading for token in ("电子签章", "（盖单位章", "（签字）")):
            placeholder_count[active_chapter] = placeholder_count.get(active_chapter, 0) + 1

    active_chapter = ""
    if not entity_only:
        for number, heading, rows in blocks:
            heading = str(heading).strip()
            if _CHAPTER.match(heading):
                active_chapter = heading
            if excluded_found and (
                _EXCLUDED_CHAPTER.match(active_chapter) or _FORMAT_CHAPTER.match(active_chapter)
            ):
                continue
            if (
                not excluded_found
                and active_chapter
                and placeholder_count.get(active_chapter, 0) < 3
            ):
                continue
            texts = [
                heading,
                *("：".join(str(cell) for cell in row if str(cell).strip()) for row in rows),
            ]
            for text in texts:
                if (
                    len(text.strip()) < 60
                    or max(
                        _citation_overlap(point.item, text),
                        _citation_overlap(point.criterion, text),
                    )
                    < 0.5
                ):
                    continue
                if not re.search(r"我方承诺|本公司保证", text):
                    return text.strip(), f"【招标原文·原版块 {number}】"

    for record in uploaded:
        if record.subject_match and (value := item_value(record.text)):
            return value, record.marker()
    for fact in library_facts or ():
        if not isinstance(fact, dict) or not fact.get("fileId"):
            continue
        for field in fact.get("fields") or ():
            if not isinstance(field, dict):
                continue
            if value := item_value(f"{field.get('name', '')}：{field.get('value', '')}"):
                return value, f"【资料库·{fact['fileId']}】"
    return None
