"""资料项定义和键名规范。资料匹配和上传无需加载 Word 排版模块。"""

from __future__ import annotations

from api.services.tenders.schema import PlaceholderItem

DEFAULT_SLOTS: tuple[PlaceholderItem, ...] = (
    PlaceholderItem(
        key="id_legal",
        title="法定代表人身份证正反面",
        hint="可放多位法定代表人。每人上传正面和反面，正面识别姓名和证号；做标书时再选本标用谁。",
    ),
    PlaceholderItem(
        key="id_agent",
        title="授权代理人身份证及近半年社保缴纳证明",
        hint="法人亲自投标可划掉本项。须为本人证件。",
    ),
    PlaceholderItem(
        key="license",
        title="营业执照",
        hint="企业法人营业执照副本扫描件，不要用身份证或其他证件顶替。",
    ),
    PlaceholderItem(
        key="bank_permit",
        title="开户许可证",
        hint="基本账户开户许可证扫描件。",
    ),
    PlaceholderItem(
        key="iso",
        title="ISO/质量管理体系认证证书",
        hint="按邀请书资质标题一对一提供，不要拿其他证书顶。",
    ),
    PlaceholderItem(
        key="perf",
        title="类似项目合同及发票",
        hint="签约主体须与本次投标人一致。上传后识别项目、签约主体和合同金额，按本次招标条款筛选。",
    ),
    PlaceholderItem(
        key="finance",
        title="近三年财务审计报告 / 完税证明",
        hint="按招标文件资格审查条款提供。纳税完税放本项，不要和社保证明混放。",
    ),
    PlaceholderItem(
        key="social",
        title="社保缴纳证明",
        hint="近半年社保缴纳证明。与纳税完税、身份证分开上传。",
    ),
    PlaceholderItem(
        key="credit",
        title="信用中国查询页及国家企业信用信息公示（股东）",
        hint="截图须含查询日期。",
    ),
    PlaceholderItem(
        key="product",
        title="所投产品检测报告 / 认证 / 参数证明",
        hint="产品型号、参数和认证应与招标要求一致。",
    ),
    PlaceholderItem(
        key="bond",
        title="投标保证金缴存回单",
        hint="按邀请书载明的金额与账户缴纳后替换。",
    ),
    PlaceholderItem(
        key="seal",
        title="投标文件签章页",
        hint="逐页盖投标人公章；法定代表人签字或盖章。",
    ),
)

CRITICAL_SLOT_KEYS = frozenset(item.key for item in DEFAULT_SLOTS if item.key != "product")

TECH_DRAWING_KEY = "tech_drawings"
TECH_DRAWING_SLOT = PlaceholderItem(
    key=TECH_DRAWING_KEY,
    title="本项目图纸",
    hint="本标平面图、系统图或施工图。换一份邀请书需重新上传，不要用其他项目图纸。",
)


def normalize_slot_keys(keys: list[str] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in keys or []:
        key = str(raw or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out
