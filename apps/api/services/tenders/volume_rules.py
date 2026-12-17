"""按资料键、章节类型和标题确定卷别。解析和生成共用这些规则。"""

from __future__ import annotations

from api.services.tenders.material_slots import TECH_DRAWING_KEY

BUSINESS_SLOT_KEYS = frozenset(
    {
        "id_legal",
        "id_agent",
        "perf",
        "finance",
        "credit",
        "bond",
        "seal",
        "license",
        "bank_permit",
        "iso",
        "commitment",
    }
)
TECHNICAL_SLOT_KEYS = frozenset({"product", TECH_DRAWING_KEY})

_TECH_TITLE_MARK = (
    "方案",
    "组织设计",
    "质量",
    "安全",
    "进度",
    "措施",
    "保证体系",
    "技术规格",
    "图纸",
    "工艺",
    "信息化",
    "风险",
    "环保",
    "售后",
    "培训",
    "验收",
    "调试",
    "运维",
    "偏离",
    "偏差",
)
_TECH_KINDS = frozenset({"tech_dev", "tech_plan", "tech_chapter"})
_BIZ_KINDS = frozenset(
    {
        "letter",
        "legal_id",
        "auth",
        "quote",
        "biz_dev",
        "commitment_copy",
        "performance",
        "factory",
        "company",
    }
)
_VOLUME_LABELS = frozenset({"商务标", "技术标", "商务部分", "技术部分", "商务标书", "技术标书"})
# 资格词先于「质量 / 安全 / 进度」，避免质量保证金进技术卷。
_BIZ_TITLE_CUE = (
    "保证金",
    "资格",
    "营业执照",
    "执照",
    "资质",
    "财务",
    "信用",
    "承诺函",
    "承诺书",
    "授权",
    "投标函",
    "商务偏离",
    "商务偏差",
    "业绩",
)
_TECH_TITLE_CUE = (
    "技术标准",
    "技术参数",
    "技术方案",
    "施工组织",
    "施工方案",
    "实施方案",
    "技术偏离",
    "技术偏差",
)


def _title_cue(title: str) -> str:
    n = "".join((title or "").split())
    if not n:
        return ""
    if any(k in n for k in _BIZ_TITLE_CUE):
        return "business"
    if title_goes_technical(n) or any(k in n for k in _TECH_TITLE_CUE):
        return "technical"
    return ""


def slot_volume(key: str, title: str = "") -> str:
    if key in TECHNICAL_SLOT_KEYS:
        return "technical"
    if key in BUSINESS_SLOT_KEYS:
        return "business"
    cue = _title_cue(title)
    if cue:
        return cue
    blob = f"{key}{title}"
    if any(mark in blob for mark in _TECH_TITLE_MARK):
        return "technical"
    return "business"


def is_volume_label(title: str) -> bool:
    n = "".join((title or "").split())
    n = n.replace("投标文件", "").replace("响应文件", "")
    return n in _VOLUME_LABELS


def item_volume(*, kind: str = "", title: str = "", key: str = "") -> str:
    kind = (kind or "").strip()
    if kind in _TECH_KINDS:
        return "technical"
    # 函/报价/商务偏离等已定则不改卷，避免动商务标生成。
    if kind in _BIZ_KINDS:
        return "business"
    cue = _title_cue(title)
    if cue:
        return cue
    if title_goes_technical(title):
        return "technical"
    return slot_volume(key, title)


def title_goes_technical(title: str) -> bool:
    n = "".join((title or "").split())
    if not n:
        return False
    if "发包人代表" in n:
        return True
    if "撤换" in n and "发包人" in n:
        return True
    return False
