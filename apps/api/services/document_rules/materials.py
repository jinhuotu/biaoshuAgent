"""共享资料标题清洗与类别识别，不依赖标书占位符或知识库检索。"""

import re
from functools import lru_cache

_COMPACT = re.compile(r"[\s/（）()【】\[\]:：·,，。、\-—_]+")
# 邀请书常写全称，资料库是短名；同族才复用，避免拿身份证去顶信用截图。
_KIND_PHRASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "credit",
        (
            "信用中国",
            "国家企业信用信息公示系统",
            "公示系统",
            "企业查询",
            "信用报告",
            "重大税收违法",
            "失信被执行人",
            "信用信息公示",
            "企业信息公示",
            "股东及出资信息",
            "公共信用信息报告",
            "企业信用查询",
            "失信查询",
            "信用截图",
            "信用查询",
            "无不良记录截图",
        ),
    ),
    ("id_legal", ("法定代表人身份证", "法人身份证", "法人代表身份证")),
    ("identity", ("身份证",)),
    (
        "id_agent",
        (
            "授权代理人身份证",
            "委托代理人身份证",
            "授权委托人身份证",
            "委托人身份证",
            "被授权人身份证",
            "代理人身份证",
        ),
    ),
    ("license", ("营业执照",)),
    ("bank_permit", ("开户许可", "开户许可证", "基本账户", "基本户")),
    ("iso", ("iso", "质量体系", "管理体系认证", "体系认证证书", "体系证书")),
    ("qualification", ("企业资质", "施工资质", "投标人资质", "资质证书")),
    ("safety", ("安全生产许可证", "安全生产许可")),
    ("bond", ("投标保证金", "保证金缴存", "保证金回单")),
    ("finance", ("财务审计", "审计报告", "完税证明", "财务报表", "财务报告", "财务状况")),
    ("social", ("社保缴纳", "社保缴费", "社保证明")),
    (
        "perf",
        (
            "类似业绩",
            "类似项目",
            "合同及发票",
            "业绩证明",
            "业绩合同",
            "同类业绩",
            "业绩文件",
            "业绩一览表",
        ),
    ),
    ("product", ("检测报告", "型式试验", "3c认证", "ccc认证", "3c", "型号证明", "产品合格证")),
    ("seal", ("签章页", "盖章页")),
    ("commitment", ("承诺书", "承诺函", "无违法", "无行贿")),
)


def compact_title(text: str) -> str:
    return _COMPACT.sub("", normalize_material_title(text)).casefold()


def normalize_material_title(text: str, *, fold_case: bool = True) -> str:
    """Strip numbering and annotations while retaining a standalone main name."""
    value = re.sub(r"\s+", "", str(text or ""))
    number_prefix = (
        r"^(?:(?:第[零〇一二三四五六七八九十百千\d]+[章节])"
        r"|(?:[（(][零〇一二三四五六七八九十百千\d]+[）)])"
        r"|(?:[零〇一二三四五六七八九十百千]+[、.．])"
        r"|(?:\d+(?:[.．]\d+)*[、.．）)])|(?:[A-Za-z][.．、]))+"
    )
    value = re.sub(number_prefix, "", value)
    value = re.sub(r"(?:等材料|等资料|等)$", "", value)
    original = value
    while re.search(r"[（(【\[「][^（）()【】\[\]「」]*[）)】\]」]", value):
        value = re.sub(r"[（(【\[「][^（）()【】\[\]「」]*[）)】\]」]", "", value)
    if not value.strip("：:，,。；;"):
        descriptions = re.findall(r"[（(【\[「]([^（）()【】\[\]「」]*)[）)】\]」]", original)
        value = next(
            (
                part
                for part in descriptions
                if part and not re.match(r"^(?:如有|若|如果|如非)", part)
            ),
            "",
        )
    value = re.sub(r"[【】\[\]「」（）()]", "", value)
    value = re.sub(r"(?:等材料|等资料|等)$", "", value).strip("：:，,。；;")
    return value.casefold() if fold_case else value


# 词表固定，只在加载时清洗一次。正文中的括号可能包含完整资料名，不能按标题规则丢弃。
_SEARCH_PHRASES = tuple(
    (kind, tuple(filter(None, map(compact_title, phrases)))) for kind, phrases in _KIND_PHRASES
)


@lru_cache(maxsize=8192)
def _cached_kinds(text: str) -> frozenset[str]:
    text = re.sub(r"(?:不要|不得|禁止)(?:用|拿)[^。；;]*(?:顶替|替代)", "", text or "")
    n = _COMPACT.sub("", text).casefold()
    if len(n) < 4:
        return frozenset()
    # 「身份证明」含「身份证」三字，不能当成证件扫描件。
    n = n.replace("身份证明", "")
    if len(n) < 4:
        return frozenset()
    hits: set[str] = set()
    for kind, phrases in _SEARCH_PHRASES:
        if any(phrase in n for phrase in phrases):
            hits.add(kind)
    if hits & {"id_legal", "id_agent"}:
        hits.discard("identity")
    if "iso" in hits and not re.search(r"企业资质|施工资质|投标人资质", n):
        hits.discard("qualification")
    return frozenset(hits)


def material_kinds(text: str) -> set[str]:
    """调用方可增删返回的类别，不会污染其他请求的缓存。"""
    return set(_cached_kinds(text))
