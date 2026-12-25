"""单卷 Word 文件的写入与终检。各阶段共享路径，不能跨阶段复用旧的 Document。"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter

from docx import Document
from docx.document import Document as WordDocument
from docx.oxml.ns import qn

from api.services.tenders import technical_toc
from api.services.tenders.schema import BidBrief, DocumentFormat, PlaceholderItem
from common.errors import AppError, ErrorCode

logger = logging.getLogger("api.tenders.generate")


@dataclass(slots=True, kw_only=True)
class VolumeDocument:
    """一次生成只管理一卷。目录格式和警告属于本卷，不能与并行任务共用。"""

    brief: BidBrief
    path: Path
    volume: str
    catalog_slots: list[PlaceholderItem] | None
    catalog_media: dict[str, list[Path]] | None
    catalog_facts: list | None
    warnings: list[str]
    preserve_headings: bool = field(default=False, init=False)

    def assemble(self, qualification_pdf: Path | None) -> None:
        """先生成正文骨架。后续还会插入资料和表格，所以此时不做最终分页。"""
        try:
            from api.services.tenders.assemble import assemble_bid_docx
        except ImportError as exc:
            raise AppError(
                ErrorCode.INTERNAL,
                "组卷模块加载失败。Windows 下改后端代码不会自动重载，"
                "请重启 API 后再点「生成并预览」。",
                status_code=500,
            ) from exc

        builder = assemble_bid_docx
        if self.brief.requirementsDriven:
            from api.services.tenders.document import build_bid_docx

            builder = build_bid_docx

        # 组卷器将本次标题来源写回 brief，避免沿用前一次生成的样式判定。
        object.__setattr__(self.brief, "_heading_style_report", {})
        started = perf_counter()
        _, notes = builder(
            self.brief,
            self.path,
            qualification_pdf=qualification_pdf,
            catalog_slots=self.catalog_slots,
            catalog_media=self.catalog_media,
            catalog_facts=self.catalog_facts,
            volume=self.volume,
            defer_layout=True,
        )
        self.preserve_headings = self.brief._heading_style_report.get("source") == "original"
        logger.info("perf stage=组卷 volume=%s seconds=%.3f", self.volume, perf_counter() - started)
        self.warnings.extend(notes)

    def _normalize_fields(self, doc: WordDocument) -> None:
        from api.services.tenders.document import (
            clean_visible_prompts,
            normalize_auth_role_paragraphs,
            normalize_signoff_block,
        )
        from api.services.tenders.pdf_format import _fill_bid_bond_paragraph

        if self.brief.bidBondYuan is not None:
            for element in doc.element.body.iter(qn("w:p")):
                _fill_bid_bond_paragraph(element, self.brief)
        count = normalize_auth_role_paragraphs(doc, self.brief)
        clean_visible_prompts(doc)
        normalize_signoff_block(doc.paragraphs)
        # 保留原有落盘条件。仅清理提示或落款时，由后续资料写入决定是否保存。
        if count or self.brief.bidBondYuan is not None:
            doc.save(self.path)
        if count:
            self.warnings.append(f"授权委托书角色槽位按法人/代理人字段重写 {count} 段")

    def fill_word_materials(self, bindings: list[dict] | None, sources: dict | None) -> list[dict]:
        """只填本卷适用的资料。清理占位框时仍需完整绑定表，以免移除其他卷的缺件提示。"""
        from api.services.tender_shared.word_materials import prune_placeholder_boxes

        doc = Document(self.path)
        self._normalize_fields(doc)
        outcomes = []
        if bindings:
            from api.services.tender_shared.word_materials import apply
            from api.services.tenders.native_format import _import_form_xml

            selected = [
                binding
                for binding in bindings
                if self.volume == "full" or binding.get("volume") in {self.volume, "full", ""}
            ]
            outcomes = apply(
                doc,
                selected,
                sources or {},
                import_xml=_import_form_xml,
                section_titles=[item.rawTitle or item.title for item in self.brief.outlineItems],
            )
            for row in outcomes:
                if row["status"] in {"copied", "filled"}:
                    self.warnings.append(
                        "已复用 Word 资料：" + row["targetTitle"] + "；测试模板及待填字段须人工确认"
                    )
                elif row["status"] == "needs_review":
                    reason = row.get("reason", "未找到可填字段")
                    self.warnings.append("Word 资料待核对：" + row["targetTitle"] + "；" + reason)
            doc.save(self.path)
        if prune_placeholder_boxes(doc, outcomes, bindings or []):
            doc.save(self.path)
        return outcomes

    def fill_forms_and_invitation(self) -> list[dict]:
        """外部写入器各自保存文件。必须重读最后的版本，才能按导入回执清理占位。"""
        from api.services.tender_shared.form_pagination import normalize_duplicate_page_breaks
        from api.services.tender_shared.form_reconcile import reconcile_form_placeholders
        from api.services.tenders.directory_guard import directory_blocks
        from api.services.tenders.invitation_attachment import insert_required_invitation

        receipts = []
        if self.brief.bidTableImportId:
            from api.services.bid_table_import import fill_document

            self.warnings.extend(
                fill_document(
                    self.path,
                    self.brief.bidTableImportId,
                    self.brief.invitationId,
                    self.volume,
                    outcomes=receipts,
                )
            )
        self.warnings.extend(insert_required_invitation(self.path, self.brief.invitationId))

        doc = Document(self.path)
        # 目录中的同名标题不是表单。移除占位框也不能代替证据或可投标校验。
        cleanup = reconcile_form_placeholders(doc, receipts, excluded=directory_blocks(doc))
        pagination = normalize_duplicate_page_breaks(doc)
        if cleanup or pagination:
            doc.save(self.path)
        return cleanup

    def _toc_format(self) -> DocumentFormat:
        fmt = self.brief.documentFormat
        if self.volume != "technical":
            return fmt
        spec = fmt.technicalFormat
        return DocumentFormat(pageNumberStart=spec.pageNumberStart if spec.pageStartSet else "body")

    def _rebuild_toc(self) -> None:
        doc = Document(self.path)
        regions = len(technical_toc._regions(doc))
        logger.warning("TOC_FIX_REGIONS vol=%s regions=%s", self.volume, regions)
        self.warnings.extend(
            technical_toc.finalize(
                doc,
                self.brief,
                self._toc_format(),
                facts=self.catalog_facts,
                slots=self.catalog_slots,
                media=self.catalog_media,
                layout=False,
                preserve_headings=self.preserve_headings,
            )
        )
        rebuilt = bool(getattr(doc.element, "_toc_audit", {}).get("body_count"))
        logger.warning("TOC_FIX_SYNC vol=%s ok=%s", self.volume, rebuilt)
        if rebuilt:
            doc.save(self.path)
            logger.warning("TOC_FIX_SAVED vol=%s", self.volume)
            self.warnings.append("目录：校验前已按正文标题统一重建")
        elif regions:
            self.warnings.append("目录：未识别到可重建的目录条目，保留原状")
        else:
            self.warnings.append("目录：文档内未找到目录域及可收录标题，保留原状")

    def _validate_native_toc(self) -> None:
        from api.services.tenders.native_format import reconcile_toc_references, validate_native_toc

        # 表单清理可能删除书签。先修复孤立的目录项，再校验实际交付文件。
        doc = Document(self.path)
        changes = reconcile_toc_references(doc)
        if changes["rebound"] or changes["dropped"]:
            doc.save(self.path)
            self.warnings.append(
                f"目录条目校正：重绑 {changes['rebound']} 条，删除 {changes['dropped']} 条"
            )
        validate_native_toc(Document(self.path))

    def recover_toc(self, *, native: bool) -> None:
        """目录重建允许降级。原版格式的强校验必须在异常处理范围外执行。"""
        logger.warning("TOC_FIX_ENTER vol=%s native=%s", self.volume, native)
        started = perf_counter()
        try:
            self._rebuild_toc()
        except Exception as exc:
            logger.warning("TOC_FIX_ERROR vol=%s err=%r", self.volume, exc)
            self.warnings.append("目录重建跳过：" + str(exc))
            logger.info(
                "perf stage=TOC_FIX volume=%s seconds=%.3f error=1",
                self.volume,
                perf_counter() - started,
            )
        else:
            logger.info(
                "perf stage=TOC_FIX volume=%s seconds=%.3f", self.volume, perf_counter() - started
            )

        if native:
            self._validate_native_toc()

    def _audit_toc(self, doc: WordDocument) -> dict:
        report = technical_toc.audit(doc, brief=self.brief)
        for issue in report["missing"]:
            note = f"TOC_MISSING level={issue['level']} title={issue['title']}"
            if note not in self.warnings:
                self.warnings.append(note)
        return report

    def finalize_layout(self) -> dict:
        """保留原有路径约定。正式目录通过 Word 分页，临时目录只做本地排版。"""
        from api.services.tenders.company_identity import guard_document_subjects
        from api.services.tenders.document import finalize_body_layout

        production_dir = (Path(__file__).resolve().parents[4] / "storage" / "tenders").resolve()
        use_word = self.path.parent.resolve() == production_dir
        doc = Document(self.path)
        if not use_word:
            finalize_body_layout(
                doc, self.brief.documentFormat, preserve_headings=self.preserve_headings
            )
            self.warnings.extend(getattr(doc.element, "_layout_notes", []))
            doc.save(self.path)
        report = self._audit_toc(doc)
        guard_document_subjects(Document(self.path), self.brief)

        # Word 会改写页码和目录域，交付结果取第二次审计，保留两次发现的缺项。
        if use_word:
            from api.services.tenders.assemble import finalize_word_layout

            self.warnings.extend(
                finalize_word_layout(
                    self.path,
                    self.volume,
                    self.brief.documentFormat,
                    preserve_headings=self.preserve_headings,
                )
            )
            report = self._audit_toc(Document(self.path))
        return report
