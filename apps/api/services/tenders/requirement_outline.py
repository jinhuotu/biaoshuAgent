"""从全文要求合成分组大纲并按卷筛选。调用方负责选择模式、取文件与写入。"""

from __future__ import annotations

import re

from api.services.tenders.classifier import classify_content
from api.services.tenders.outline import compact_title, renumber_outline
from api.services.tenders.schema import BidBrief, OutlineItem
from api.services.tenders.volume_rules import is_volume_label, item_volume, title_goes_technical

_GROUPS = (
    ("qualification", "第一部分 资格证明"),
    ("response", "第二部分 商务与技术文件"),
    ("commitment", "第三部分 承诺函"),
    ("quote", "第四部分 报价文件"),
)
# 只编入投标人应提交的章节，不能把评分规则和采购方要求原样列入大纲。
_SECTIONS = (
    ("qualification", "法定代表人身份证明", "legal_id", ("身份证明",)),
    ("qualification", "授权委托书", "auth", ("授权委托",)),
    ("qualification", "营业执照", "scan", ("营业执照",)),
    ("qualification", "财务状况证明", "scan", ("财务", "审计报告")),
    ("qualification", "税收及社会保障资金证明", "scan", ("税收", "社保", "社会保障")),
    ("qualification", "无重大违法记录声明", "commitment_copy", ("重大违法",)),
    ("qualification", "资质证明", "scan", ("资质",)),
    ("response", "投标函", "letter", ("投标函", "响应函")),
    ("response", "采购需求商务偏离表", "biz_dev", ("商务偏离", "商务偏差", "合同条款")),
    ("response", "技术方案", "tech_plan", ("技术方案", "响应方案", "实施方案")),
    ("response", "质量保证方案", "tech_chapter", ("质量",)),
    ("response", "安装实施方案", "tech_chapter", ("安装", "实施")),
    ("response", "调试方案", "tech_chapter", ("调试", "试运行")),
    ("response", "验收交付方案", "tech_chapter", ("验收", "交付")),
    ("response", "售后服务方案", "tech_chapter", ("售后", "保修", "质保")),
    ("response", "应急保障方案", "tech_chapter", ("应急", "故障")),
    ("response", "技术偏离表", "tech_dev", ("技术偏离", "技术偏差", "技术参数")),
    ("commitment", "投标承诺函", "commitment_copy", ("承诺函", "承诺书")),
    ("quote", "投标报价及分项报价表", "quote", ("报价", "开标一览表")),
)
_EXTRA_EVIDENCE = (
    ("医疗器械注册及备案证明", ("医疗器械注册", "医疗器械产品相关备案")),
    ("医疗器械经营及生产许可证明", ("医疗器械经营许可", "医疗器械生产许可")),
    ("救护车公告目录证明", ("救护车", "公告目录")),
    ("信用记录证明", ("信用中国", "信用记录")),
    ("类似项目业绩证明", ("类似业绩", "类似项目业绩")),
)


def has_submission_requirements(brief: BidBrief, text: str) -> bool:
    """结构化要求和全文关键词任一命中即可进入格式完整性检查。"""
    return any(
        req.targetKind or req.category in {"qualification", "material", "scoring"}
        for req in brief.bidRequirements
    ) or any(word in text for _, _, _, words in _SECTIONS for word in words)


def _bucket(item: OutlineItem) -> str:
    if item.kind == "quote":
        return "quote"
    if item.kind in {"tech_plan", "tech_chapter", "tech_dev", "biz_dev", "letter"}:
        return "response"
    if title_goes_technical(item.title):
        return "response"
    if item.kind == "commitment_copy" and "重大违法" not in item.title:
        return "commitment"
    return "qualification"


def _named_forms(text: str, lines: list[str]) -> list[str]:
    """政策表单按规范化名称去重，保留较完整的原始标题及首次出现顺序。"""
    # 条件适用的声明也要保留，声明中的事实仍待人工核实。
    candidates = re.findall(r"《([^》]{2,40})》", text)
    quoted = set(candidates)
    candidates.extend(line for line in lines if len(line) <= 40)
    forms: dict[str, str] = {}
    form_keys = {compact_title(row[1]) for row in _SECTIONS}
    for title in candidates:
        title = title.strip()
        pattern = r"[^：:。；;\n]{2,35}(?:声明函|承诺函|承诺书)(?:[（(]货物[)）])?"
        if not re.fullmatch(pattern, title):
            continue
        if title not in quoted and any(word in title for word in ("提供", "提交", "应当", "必须")):
            continue
        key = compact_title(title)
        if key in form_keys or key in {"投标人承诺函", "投标人承诺书"}:
            continue
        key = re.sub(r"[（(]货物[)）]$", "", key)
        key = key.replace("福利性单位", "福利单位").replace("福利企业", "福利单位")
        if len(title) > len(forms.get(key, "")):
            forms[key] = title
    return list(forms.values())


def _section_specs(
    brief: BidBrief, lines: list[str], forms: list[str]
) -> list[tuple[str, str, str, tuple[str, ...]]]:
    """基础章节、具名表单、附加证明、分类要求的顺序决定生成章节的稳定 ID。"""
    specs = list(_SECTIONS)
    for title in forms:
        bucket = (
            "qualification"
            if any(word in title for word in ("企业类型", "中小企业", "福利", "资格"))
            else "commitment"
        )
        specs.append((bucket, title, "commitment_copy", (title,)))
    for title, words in _EXTRA_EVIDENCE:
        if any(any(word in line for word in words) for line in lines):
            specs.append(("qualification", title, "scan", words))
    for req in brief.bidRequirements:
        title = req.targetTitle.strip()
        if (
            not title
            or len(title) > 40
            or not req.targetKind
            or classify_content(title).role != "chapter"
            or any(compact_title(title) == compact_title(row[1]) for row in specs)
        ):
            continue
        item = OutlineItem(title=title, kind=req.targetKind)
        specs.append((_bucket(item), title, req.targetKind, (title,)))
    return specs


def _matches_section(item: OutlineItem, title: str, kind: str, words: tuple[str, ...]) -> bool:
    """同名即可匹配。异名时按类型判断，扫描件等可重复类型还需命中关键词。"""
    if compact_title(item.title) == compact_title(title):
        return True
    if item.kind != kind:
        return False
    return kind in {
        "auth",
        "legal_id",
        "letter",
        "quote",
        "biz_dev",
        "tech_dev",
        "tech_plan",
    } or any(word in item.title for word in words)


def synthesize_outline(brief: BidBrief, text: str) -> list[str]:
    """保留手工编辑和原始证据，每个已有章节至多使用一次。"""
    group_titles = {compact_title(title) for _, title in _GROUPS}
    original = [
        item
        for item in brief.outlineItems
        if not item.id.startswith("req-group-")
        and not is_volume_label(item.title)
        and compact_title(item.title) not in group_titles
    ]
    used: set[int] = set()
    groups: dict[str, list[OutlineItem]] = {key: [] for key, _ in _GROUPS}
    added = []
    # 结构化要求最多提取 40 条，另扫全文以保留后面的具名表单。
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    lines.extend(req.text for req in brief.bidRequirements if req.text)
    forms = _named_forms(text, lines)
    named_forms = set(forms)
    specs = _section_specs(brief, lines, forms)
    for index, (bucket, title, kind, words) in enumerate(specs):
        hit = next(
            (
                item
                for item in original
                if id(item) not in used and _matches_section(item, title, kind, words)
            ),
            None,
        )
        evidence = list(dict.fromkeys(line for line in lines if any(w in line for w in words)))
        if hit is None:
            hit = OutlineItem(
                id=f"req-section-{index:02d}",
                title=title,
                kind=kind,
                source="generate",
                inviteExcerpt="\n".join(evidence[:8]),
            )
            added.append(title)
        else:
            used.add(id(hit))
            hit = hit.model_copy(deep=True)
            if evidence and not hit.inviteExcerpt:
                hit.inviteExcerpt = "\n".join(evidence[:8])
        if title in named_forms and not hit.rawTitle:
            hit.rawTitle = title
        hit.level = 3 if kind == "tech_chapter" else 2
        groups[bucket].append(hit)
    for item in original:
        if id(item) in used:
            continue
        # 要求和评分语句不能直接当作目录标题。
        if item.kind == "unknown" and classify_content(item.title).role != "chapter":
            continue
        if not item.title.strip():
            continue
        kept = item.model_copy(deep=True)
        kept.level = 2
        groups[_bucket(kept)].append(kept)
    # 分组标题自带“第几部分”，普通章节的编号清理只能处理组内条目。
    result: list[OutlineItem] = []
    for key, title in _GROUPS:
        result.append(
            OutlineItem(
                id=f"req-group-{key}",
                title=title,
                kind="unknown",
                source="generate",
                level=1,
            )
        )
        children = groups[key]
        for source, item in zip(children, renumber_outline(children), strict=True):
            # 具名表单的原文是来源信息，即使和显示标题相同也需要保留。
            if source.rawTitle in named_forms:
                item.rawTitle = source.rawTitle
            result.append(item)

    brief.outlineItems = result
    return added


def volume_items(brief: BidBrief, volume: str) -> list[OutlineItem]:
    """裁卷后只保留至少含一个可见子项的分组。"""
    out = []
    group = None
    for item in brief.outlineItems:
        if item.id.startswith("req-group-"):
            group = item
            continue
        if item.skipped:
            continue
        if (
            volume in {"business", "technical"}
            and item_volume(
                kind=item.kind,
                title=item.title,
                key=item.id,
            )
            != volume
        ):
            continue
        if group is not None:
            out.append(group)
            group = None
        out.append(item)
    return out
