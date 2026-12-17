from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field


class QuoteLineIn(BaseModel):
    seq: str = ""
    code: str = ""
    name: str = ""
    spec: str = ""
    unit: str = "项"
    qty: Decimal = Decimal("0")
    unitPrice: Decimal = Decimal("0")
    costPrice: Decimal = Decimal("0")
    sellPrice: Decimal = Decimal("0")
    amount: Decimal = Decimal("0")
    source: str = "manual"
    matchName: str = ""
    matchScore: float = 0
    matchStatus: str = "none"
    note: str = ""


def load_quote_lines(raw: object) -> list[QuoteLineIn]:
    """从历史记录还原有效报价行，跳过格式异常的行，保留原始顺序。"""
    if not isinstance(raw, list):
        return []
    rows: list[QuoteLineIn] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            rows.append(QuoteLineIn.model_validate(item))
        except Exception:
            continue
    return rows


class IngestLine(BaseModel):
    seq: str = ""
    group_path: list[str] = Field(default_factory=list)
    code: str = ""
    name: str = ""
    spec: str = ""
    unit: str = ""
    qty: Decimal = Decimal("0")
    unit_price: Decimal = Decimal("0")
    cost_price: Decimal = Decimal("0")
    amount: Decimal = Decimal("0")
    source: str = "manual"
    evidence: dict[str, Any] = Field(default_factory=dict)
    confidence: float = 1.0
    status: str = "confirmed"
    notes: list[str] = Field(default_factory=list)


class IngestResult(BaseModel):
    stage: str = "parsed"
    projectName: str = ""
    projectNameInferred: bool = False
    lines: list[IngestLine] = Field(default_factory=list)
    quality: dict[str, Any] = Field(default_factory=dict)
    counts: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class QuoteRatesIn(BaseModel):
    laborCoef: Decimal = Field(Decimal("0"), ge=0)
    measureRate: Decimal = Field(Decimal("0.03"), ge=0, le=1)
    manageRate: Decimal = Field(Decimal("0.05"), ge=0, le=1)
    profitRate: Decimal = Field(Decimal("0.08"), ge=0, le=1)
    taxRate: Decimal = Field(Decimal("0.13"), ge=0, le=1)
    budgetCoef: Decimal = Field(Decimal("1.05"), ge=0)
    contingencyRate: Decimal = Field(Decimal("0.03"), ge=0, le=1)


class GenerateQuoteIn(BaseModel):
    purpose: Literal["cost", "quote", "budget"] = "quote"
    projectName: str = Field("", max_length=120)
    note: str = Field("", max_length=2000)
    location: str = Field("", max_length=128)
    durationDays: float | None = None
    bidCeiling: Decimal | None = Field(None, ge=0)
    competition: Literal["conservative", "balanced", "aggressive"] = "balanced"
    targetMargin: Decimal | None = Field(None, ge=0, le=1)
    taxRate: Decimal = Field(Decimal("0.13"), ge=0, le=1)
    baseId: str = Field("", max_length=32)
    baseName: str = Field("", max_length=128)
    packId: str = Field("default_charger", max_length=64)
    costingModel: Literal["cost_plus", "market_down", "quota"] = "cost_plus"
    rates: QuoteRatesIn | None = None
    applyVerifyFixes: bool = False
    schemeName: str = Field("", max_length=32)
    forceExport: bool = False
    lines: list[QuoteLineIn] = Field(default_factory=list)


class VerifyQuoteIn(BaseModel):
    lines: list[QuoteLineIn] = Field(default_factory=list)
    applyFixes: bool = False
    packId: str = Field("default_charger", max_length=64)


class CostQuoteIn(BaseModel):
    lines: list[QuoteLineIn] = Field(default_factory=list)
    rates: QuoteRatesIn | None = None
    purpose: Literal["cost", "quote", "budget"] = "quote"
    projectName: str = Field("", max_length=120)
    location: str = Field("", max_length=128)
    durationDays: float | None = None
    bidCeiling: Decimal | None = Field(None, ge=0)
    competition: Literal["conservative", "balanced", "aggressive"] = "balanced"
    targetMargin: Decimal | None = Field(None, ge=0, le=1)
    packId: str = Field("default_charger", max_length=64)
    costingModel: Literal["cost_plus", "market_down", "quota"] = "cost_plus"
    referenceTotal: Decimal | None = Field(None, ge=0)
    downRate: Decimal | None = Field(None, ge=0, le=1)


class CatalogCandidatesIn(BaseModel):
    baseId: str = Field(..., min_length=1, max_length=32)
    name: str = Field(..., min_length=1, max_length=200)
    spec: str = Field("", max_length=2000)
    code: str = Field("", max_length=64)
    limit: int = Field(8, ge=1, le=20)
    packId: str = Field("default_charger", max_length=64)
