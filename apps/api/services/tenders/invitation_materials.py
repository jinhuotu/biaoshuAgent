"""邀请书资料匹配。区分资料库原件、模型建议项和本次复核确认的提交要求。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.services.ai.llm import LLMClient
from api.services.tenders.classifier import bind_requirements, biz_clause_filled
from api.services.tenders.match import attachment_match_notes, build_attachment_match
from api.services.tenders.performance_tracker import PerformanceTracker
from api.services.tenders.placeholders import collect_slots, this_bid_keys
from api.services.tenders.schema import BidBrief, PlaceholderItem


@dataclass
class InvitationMaterials:
    """同一次解析使用同一份真实文件计数。新增占位项只能表示待补资料。"""

    catalog: list[PlaceholderItem]
    rows: list[dict[str, Any]]
    extras: list[PlaceholderItem]
    created_keys: list[str]
    has_agent: bool

    def apply_candidates(self, brief: BidBrief) -> None:
        """报价合并可能重建表单，先把本次识别到的候选项写入表单。"""
        brief.extraPlaceholders = self.extras
        brief.requiredSlotKeys = [slot.key for slot in self.extras if slot.key]
        brief.includeSlotKeys = list(brief.requiredSlotKeys)
        brief.includePlaceholders = False

    def bind_candidates(self, brief: BidBrief, text: str) -> set[str]:
        """先按模型候选项取默认值，再用本标大纲与条款校准，供后续补全章节使用。"""
        initial_keys = this_bid_keys(
            extra=self.extras,
            catalog=self.catalog,
            required_keys=[item.key for item in self.extras],
            include_keys=None,
            has_agent=self.has_agent,
        )
        self.select(brief, text, initial_keys)
        self.bind(brief)
        return set(attachment_match_notes(self.match(brief)))

    def select(self, brief: BidBrief, text: str, keys: tuple[list[str], list[str]]) -> None:
        """大纲补全和资料复核都可能改变本标的必交项，两次选择共用同一规则。"""
        required, included = keys
        brief.requiredSlotKeys, brief.includeSlotKeys = this_bid_keys(
            extra=brief.extraPlaceholders,
            catalog=self.catalog,
            required_keys=required,
            include_keys=included,
            has_agent=self.has_agent,
            outline_items=brief.outlineItems,
            requirements=brief.bidRequirements,
            source_text=text,
            material_demands=brief.materialDemands,
        )

    def bind(self, brief: BidBrief) -> None:
        """按原件数量判定要求是否已满足。只在需求驱动模式下按新大纲重新绑定。"""
        file_counts = {
            str(row["key"]): int(row.get("fileCount") or 0) for row in self.rows if row.get("key")
        }
        brief.bidRequirements = bind_requirements(
            brief.bidRequirements,
            catalog=self.catalog,
            file_counts=file_counts,
            outline_items=brief.outlineItems,
            performance_lines=brief.performanceLines,
            deviation_lines=brief.deviationLines,
            layout_mode=brief.layoutMode,
            biz_filled=biz_clause_filled(brief),
        )

    def match(self, brief: BidBrief, *, include_new: bool = False) -> dict[str, Any]:
        rows = self.rows
        if include_new:
            known = {str(row.get("key") or "") for row in rows}
            rows = rows + [
                {"key": slot.key, "title": slot.title, "hint": slot.hint, "fileCount": 0}
                for slot in brief.extraPlaceholders
                if slot.key not in known
            ]
        return build_attachment_match(
            rows,
            required_keys=brief.requiredSlotKeys,
            include_keys=brief.includeSlotKeys,
            created_keys=self.created_keys,
        )


@dataclass
class ReviewedMaterials:
    slots: list[PlaceholderItem]
    attachment_match: dict[str, Any]
    notes: list[str]


async def review_materials(
    db: AsyncSession,
    brief: BidBrief,
    materials: InvitationMaterials,
    *,
    text: str,
    path: Path,
    client: LLMClient,
    patch: dict[str, Any],
    previous_notes: set[str],
    notes: list[str],
    tracker: PerformanceTracker,
) -> ReviewedMaterials:
    """按补全后的大纲与原文复核。替换旧匹配提示，只展示最终结果。"""
    from api.services.tenders.material_intents import recognize_material_demands
    from api.services.tenders.requirement_bid import prepare_requirements_bid

    requirement_notes = prepare_requirements_bid(brief, text=text)
    with tracker.track("material_review"):
        review_notes = await recognize_material_demands(
            brief,
            catalog=materials.catalog,
            text=text,
            source_path=path,
            client=client,
            db=db,
            persist_source=True,
            semantic_payload=patch,
        )

    materials.select(brief, text, (list(brief.requiredSlotKeys), list(brief.includeSlotKeys)))
    slots = collect_slots(
        brief.extraPlaceholders,
        catalog=materials.catalog,
        include_keys=brief.includeSlotKeys,
        outline_items=brief.outlineItems,
    )
    report = materials.match(brief, include_new=True)
    notes = [note for note in [*notes, *review_notes] if note not in previous_notes]
    notes.extend(attachment_match_notes(report))
    if brief.requirementsDriven:
        notes = [
            note
            for note in notes
            if "公司固定模板" not in note and "承诺函只填单位和日期" not in note
        ]
        notes.extend(requirement_notes)
        materials.bind(brief)
    return ReviewedMaterials(slots, report, notes)
