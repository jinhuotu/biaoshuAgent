"""施工评标办法前附表。保留原行与位置，组分只来自分值构成或组标题。"""
from __future__ import annotations

import re

from api.services.bidgen.integrated_parser import _compact, _score_bounds
from api.services.bidgen.tender_parser import ScoreCriterion

_POINT = r"\d+(?:\.\d+)?"
_GROUP = re.compile(rf"^(施工组织设计|技术标|商务标|投标报价|综合标)(?:评分标准|评审标准)?"
                    rf"(?:[（(](?:总分|满分)?({_POINT})分?[）)]?)?$")
_FACTOR_HEADERS = {"评分因素", "评审因素", "评分要素", "项目", "评分项目", "评审项目"}
_RULE_HEADERS = {"参考评分标准", "评分标准", "评审标准", "评分细则", "评审内容"}
_SCORE_HEADERS = {"分值", "满分", "评审计分", "得分", "分数", "分值（分）", "分值(分)"}
_RANGE = re.compile(r"(\d+(?:\.\d+)?)\s*[-~～－—–至]\s*(\d+(?:\.\d+)?)\s*分?")
_VOLUMES = {"施工组织设计": "technical", "技术标": "technical", "商务标": "business",
            "投标报价": "business", "综合标": "comprehensive"}


def _vetoes(blocks, source):
    active = False
    result = []
    for index, block in enumerate(blocks, 1):
        text = block.text.strip(" \u200b")
        if not text:
            continue
        if re.fullmatch(r"[★☆]?(?:否决投标的?情形|废标条款|否决投标条款)", _compact(text)):
            active = True
            continue
        if not active:
            continue
        if re.match(r"第.{1,6}章|附件\s*\d+", text):
            break
        if text.startswith("本附件") or text.endswith(("：", ":")):
            continue
        if result and not result[-1]["rule"].endswith(("；", ";", "。")) and not block.number_id:
            result[-1]["rule"] += text
            result[-1]["endBlock"] = index
        else:
            result.append(dict(sourcePath=source, block=index, endBlock=index, rule=text))
    return result


def _scores(item, score):
    low, high = _score_bounds(item.factor, "")
    if match := _RANGE.fullmatch(score):
        low, high = map(float, match.groups())
    elif re.fullmatch(r"\d+(?:\.\d+)?分?", score):
        high = float(score.rstrip("分"))
    item.factor = re.sub(r"^[（(]\d+[)）]\s*", "", item.factor)
    item.factor = re.sub(r"\s*(?:满分)?[（(]\s*[\d.]+\s*分\s*[）)]$", "", item.factor).strip()
    item.min_score, item.max_score = low, high
    item.details["method"] = "individual" if high is not None else "qualitative"
    rule = _compact(item.rule)
    if high is not None and re.search(r"(?:暂按|均按|采用|按)满分(?:计算|计入)|直接得满分", rule):
        item.details.update(method="fixed", fixedScore=high)
    elif fixed := re.search(r"(?:固定得分为?|统一计|均得|固定计)(\d+(?:\.\d+)?)分", rule):
        item.details.update(method="fixed", fixedScore=float(fixed[1]))


def parse_construction_scores(blocks, source, info):
    """Only take ownership after a construction score group has been identified."""
    if not any("评标办法前附表" in _compact(b.text) for b in blocks):
        return
    if not any(re.search("施工组织设计|综合标|技术标", _compact("".join(row)))
               for b in blocks for row in b.rows):
        return
    summaries, items = {}, []
    active = False
    volume = group = clause = parent = ""
    table = 0
    score_column = None
    inline_vetoes = []
    for index, block in enumerate(blocks, 1):
        if block.kind != "table":
            if not re.fullmatch(r"(?:续表|表续|[（(]续[）)]|[-—]?\d+[-—]?)", _compact(block.text)):
                active = False
                volume = ""
            continue
        table += 1
        for line, row in enumerate(block.rows, 1):
            if not any(row):
                continue
            cells = [_compact(c) for c in row]
            raw = "".join(cells)
            loc = dict(block=index, table=table, row=line, cells=row)
            header = bool(_FACTOR_HEADERS.intersection(cells) and _RULE_HEADERS.intersection(cells))
            if header:
                active = True
                score_column = next((i for i, text in enumerate(cells) if text in _SCORE_HEADERS), None)
                if not any(_GROUP.fullmatch(c) for c in cells):
                    continue
            if any(c in {"否决投标条件", "否决投标的情形", "否决条件", "废标条件"} for c in cells):
                inline_vetoes.append(dict(sourcePath=source, block=index, endBlock=index,
                                          rule=" ".join(row), source=loc))
                continue
            if len(row) >= 3 and (cells[0] == "2.2.1" or "分值构成" in raw or not any(cells[:2])):
                for title, points in re.findall(rf"(技术标|商务标|综合标)[:：]({_POINT})分", raw):
                    summaries.setdefault(_VOLUMES[title], {}).update(total=float(points), sourcePath=source, source=loc)
            if not active:
                continue
            # Clauses and group cells may be merged horizontally or continued vertically.
            offset = 1 if not cells[0] or re.fullmatch(r"\d+(?:\.\d+)*(?:[（(]\d+[）)])?", cells[0]) else 0
            match = _GROUP.fullmatch(cells[offset]) if len(cells) > offset else None
            if match:
                group = match[1]
                volume = _VOLUMES[group]
                parent = ""
                clause = cells[0] if offset else ""
                summary = summaries.setdefault(volume, dict(sourcePath=source, source=loc))
                if match[2]:
                    summary.setdefault("total", float(match[2]))
                offset += 1
            elif not volume:
                continue
            elif offset and len(cells) > 1 and cells[1] in ("", "分）", "分)"):
                offset += 1
            tail = row[offset:]
            if not tail or header or _compact(tail[0]) in _FACTOR_HEADERS:
                continue
            if ("不可行" in raw and ("不再" in raw or "否决" in raw)) or (
                    "整体评审" in raw and ("满分" in raw or "不合格" in raw)):
                summaries[volume].update(method="overall", condition="".join(tail), conditionSource=loc)
                continue
            prev = items[-1] if items and items[-1].volume == volume else None
            score = ""
            if len(tail) >= 3:
                # Prefer a labelled score column, then try the trailing column of a merged row.
                for col in (score_column, len(row)-1):
                    if col is not None and offset < col < len(row) and (
                            _RANGE.fullmatch(cells[col]) or re.fullmatch(rf"{_POINT}分?", cells[col])):
                        score = cells[col]
                        tail = row[offset:col] + row[col+1:]
                        break
            merged_parent = len(tail) >= 3 and tail[1] and parent and score
            if prev and (not tail[0] or len(tail) == 1) and not merged_parent:
                prev.rule += "".join(tail)
                prev.details["sources"].append(loc)
                continue
            if len(tail) < 2:
                continue
            if (prev and line == 1 and not match and not score and not cells[0] and prev.rule
                    and not re.search(r"[。；;！）)]$", prev.rule) and not re.match(r"^[（(]\d+", tail[0])):
                prev.factor += tail[0]
                prev.rule += "".join(tail[1:])
                prev.details["sources"].append(loc)
                continue
            fields = [v for v in tail if v]
            if len(fields) < 2:
                continue
            if len(tail) >= 3 and score and tail[1]:
                parent = tail[0] or parent
                factor = " · ".join(filter(None, [parent, tail[1]]))
                rule = "".join(tail[2:])
            else:
                factor, rule = fields[0], "".join(fields[1:])
            item = ScoreCriterion(f"C-{len(info.criteria)+len(items)+1:03d}", volume, "", group,
                                  factor, None, None, rule, source_path=source,
                                  details=dict(clause=clause, sources=[loc], scoreText=score))
            items.append(item)
    if not items:
        return
    for item in items:
        _scores(item, item.details["scoreText"])
        if summaries[item.volume].get("method") == "overall":
            item.details["method"] = "overall"
            item.min_score = item.max_score = None
    info.criteria.extend(items)
    info.score_groups.extend(dict(volume=k, **v) for k, v in summaries.items())
    info.veto_conditions.extend(inline_vetoes)
    info.veto_conditions.extend(_vetoes(blocks, source))
