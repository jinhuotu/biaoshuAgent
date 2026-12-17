"""从正文识别已填写的投标主体，供知识库过滤和标书校验共同使用。"""

import re

COMPANY_RE = re.compile(
    r"[\u4e00-\u9fffA-Za-z0-9·（）()]{2,60}(?:有限责任公司|股份有限公司|有限公司|事务所|合作社|研究院)"
)
BIDDER_RE = re.compile(
    r"(?:投标人|响应人|供应商|承包人|乙方|卖方)(?:名称|全称)?\s*[:：]\s*([^\n；;。]{2,100})"
)


def company_key(value: object) -> str:
    return re.sub(r"[\s　（）()]", "", str(value or "")).casefold()


def same_company(left: object, right: object, *, left_code: str = "", right_code: str = "") -> bool:
    """仅在双方都有信用代码时按代码比较，否则要求规范化后的名称非空且相同。"""
    left_code = re.sub(r"\s+", "", str(left_code or "")).upper()
    right_code = re.sub(r"\s+", "", str(right_code or "")).upper()
    if left_code and right_code:
        return left_code == right_code
    key = company_key(left)
    return bool(key and key == company_key(right))


def named_bidders(text: str) -> list[str]:
    """按首次出现的顺序去重，跳过资格要求和待填写提示。"""
    names = []
    for match in BIDDER_RE.finditer(text or ""):
        raw = match.group(1).strip()
        if re.search(
            r"必须|应当|须为|须是|具备|应为|具有|资格|提供|提交|填写|签字|盖章|[_＿]", raw
        ):
            continue
        company = COMPANY_RE.search(raw)
        if company:
            names.append(company.group())
    return list(dict.fromkeys(names))


def foreign_bidder(text: str, bidder_name: str = "") -> bool:
    return any(not same_company(name, bidder_name) for name in named_bidders(text))
