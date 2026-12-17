"""定位原版格式文件，必要时由邀请书重新截取。只更新格式章缓存，不改原件。"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn

from api.services.tenders import assets
from api.services.tenders.schema import BidBrief

FormatPath = Callable[[str], Path | None]

logger = logging.getLogger("api.tenders.pdf_format")


def invitation_text(brief: BidBrief) -> str:
    """分流、补章和封面共用未裁剪的邀请书全文，读取异常仍由调用方处理。"""
    invitation_id = brief.invitationId or ""
    if not re.fullmatch(r"[a-f0-9]{10,16}", invitation_id):
        return ""
    path = assets.tender_invitations_dir() / f"{invitation_id}.txt"
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def format_docx_path(
    invitation_id: str, *, directory: Callable[[], Path] | None = None
) -> Path | None:
    invite_id = (invitation_id or "").strip()
    if not re.fullmatch(r"[a-f0-9]{10,16}", invite_id):
        return None
    return (directory or assets.tender_invitations_dir)() / f"{invite_id}.format.docx"


def _format_source_mark(dest: Path) -> Path:
    return dest.with_name(dest.name + ".source")


def _slice_word_format(src: Path, dest: Path) -> None:
    from api.services.tenders.slice_rules import cut_format_docx

    cut_format_docx(src, dest)


def prepare_word_format_docx(
    src: Path, invitation_id: str, *, path_for: FormatPath = format_docx_path
) -> str:
    """从上传的 Word 里把投标文件格式章原样切出来，供预览和按本标生成。"""
    dest = path_for(invitation_id)
    if dest is None or not src.is_file() or src.suffix.lower() != ".docx":
        return ""
    from api.services.tenders.slice_rules import SLICE_MARK

    mark = _format_source_mark(dest)
    if (
        dest.is_file()
        and dest.stat().st_size > 1000
        and mark.is_file()
        and mark.read_text(encoding="utf-8").strip() == SLICE_MARK
    ):
        return "已从 Word 原样截出投标文件格式章"
    try:
        _slice_word_format(src, dest)
    except Exception as exc:  # noqa: BLE001
        logger.warning("slice word format failed: %s", exc)
        dest.unlink(missing_ok=True)
        mark.unlink(missing_ok=True)
        return f"Word 格式章提取失败：{exc}"
    if not dest.is_file() or dest.stat().st_size < 1000:
        dest.unlink(missing_ok=True)
        mark.unlink(missing_ok=True)
        return "Word 里没有抽到投标文件格式章"
    mark.write_text(SLICE_MARK, encoding="utf-8")
    return "已从 Word 原样截出投标文件格式章，预览和按本标生成都用这份原版"


def _format_file_kind(dest: Path) -> str:
    mark = _format_source_mark(dest)
    try:
        return mark.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _usable_format(dest: Path) -> bool:
    try:
        return dest.is_file() and dest.stat().st_size > 1000
    except OSError:
        return False


def word_format_file(invitation_id: str, *, path_for: FormatPath = format_docx_path) -> Path | None:
    dest = path_for(invitation_id)
    if dest is None:
        return None
    from api.services.tenders.slice_rules import SLICE_MARK

    kind = _format_file_kind(dest) if dest.is_file() else ""
    if kind == SLICE_MARK and _usable_format(dest):
        return dest
    word = dest.parent / f"{(invitation_id or '').strip()}.docx"
    if word.is_file():
        note = prepare_word_format_docx(word, invitation_id, path_for=path_for)
        if note and "失败" not in note and "没有抽到" not in note and _usable_format(dest):
            return dest
    return None


def format_paste_source(invitation_id: str, *, resolve: FormatPath = word_format_file) -> str:
    src = resolve(invitation_id or "")
    if src is None:
        return ""
    try:
        doc = Document(str(src))
    except Exception:
        logger.warning("read format paste cues failed", exc_info=True)
        return ""
    lines = []
    for el in doc.element.body.iter(qn("w:p")):
        text = "".join(node.text or "" for node in el.iter(qn("w:t"))).strip()
        if "此处粘贴" in text or "在此粘贴" in text:
            lines.append(text)
    return "\n".join(lines)
