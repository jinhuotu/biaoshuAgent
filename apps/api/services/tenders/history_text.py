"""起草与归档共用的历史片段清理规则。读取历史写法无需加载归档任务。"""

from __future__ import annotations

import re

from api.services.document_rules.bidder import foreign_bidder
from api.services.tenders.schema import BidBrief

HIST_BASE_ID = "tenderhist01"

_MONEY_RE = re.compile(
    r"(?:人民币|RMB|￥|¥)\s*[0-9０-９][0-9０-９,，.]*"
    r"|[0-9０-９][0-9０-９,，.]*\s*(?:万元|万|元整|元)"
    r"|[零壹贰叁肆伍陆柒捌玖拾佰仟万亿]{2,}[圆元]整?"
)
_ID_RE = re.compile(r"\d{17}[\dXx]")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_COMPANY_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9（）()]{2,40}有限公司")


def sanitize_text(text: str, brief: BidBrief | None = None) -> str:
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not raw.strip():
        return ""
    bidder = ""
    if brief is not None:
        bidder = (brief.bidderName or "").strip()
    if bidder and bidder != "投标人" and len(bidder) >= 4:
        raw = raw.replace(bidder, "投标人")
    for needle in _needles(brief):
        raw = raw.replace(needle, "")
    raw = _ID_RE.sub("", raw)
    raw = _PHONE_RE.sub("", raw)
    raw = _EMAIL_RE.sub("", raw)
    raw = _MONEY_RE.sub("（金额略）", raw)
    kept: list[str] = []
    for line in raw.split("\n"):
        if _digit_line(line):
            continue
        kept.append(_drop_foreign_sentences(line))
    return "\n".join(part for part in kept if part.strip()).strip()


def _needles(brief: BidBrief | None) -> list[str]:
    if brief is None:
        return []
    vals = [
        brief.projectName,
        brief.tenderer,
        brief.tenderNo,
        brief.bidderAddress,
        brief.bidderPhone,
        brief.bidderFax,
        brief.bidderEmail,
        brief.bidderWebsite,
        brief.legalPersonIdNo,
        brief.agentIdNo,
    ]
    if brief.bidPriceYuan:
        amount = float(brief.bidPriceYuan)
        text = str(int(amount)) if amount == int(amount) else str(amount)
        vals.append(text)
    out: list[str] = []
    for raw in vals:
        s = str(raw or "").strip()
        # 太短的项目名会误伤普通词
        if len(s) < 4 or s in out:
            continue
        out.append(s)
    out.sort(key=len, reverse=True)
    return out


def _digit_line(line: str) -> bool:
    raw = re.sub(r"\s+", "", line or "")
    if len(raw) < 6:
        return False
    digits = sum(ch.isdigit() for ch in raw)
    return digits / len(raw) >= 0.75


def _drop_foreign_sentences(line: str) -> str:
    parts = re.split(r"(?<=[。！？；])", line)
    kept: list[str] = []
    for part in parts:
        if foreign_bidder(part) or _other_company(part):
            continue
        kept.append(part)
    return "".join(kept).strip()


def _other_company(text: str) -> bool:
    for match in _COMPANY_RE.finditer(text or ""):
        name = match.group(0)
        if "投标人" in name:
            continue
        return True
    return False
