"""本地附件与邀请书图纸的文件访问。企业资料库启用时不可回退到公共扫描件。"""

from __future__ import annotations

import re
import shutil
from collections.abc import Callable
from pathlib import Path

from api.services.tenders.assets import tender_assets_dir
from api.services.tenders.library_scope import current_company_base
from api.services.tenders.material_slots import TECH_DRAWING_SLOT
from common.errors import AppError, ErrorCode

KEY_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
DRAWING_ID_RE = re.compile(r"^[a-f0-9]{10,16}$", re.I)
ALLOWED_EXT = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MAX_BYTES = 40 * 1024 * 1024
MAX_FILES_PER_SLOT = 30


def sanitize_slot_key(key: str) -> str:
    raw = (key or "").strip()
    if not KEY_RE.match(raw):
        raise AppError(ErrorCode.VALIDATION, "无效的附件项 key", status_code=422)
    return raw


def slots_root(assets_dir: Callable[[], Path] = tender_assets_dir) -> Path:
    path = assets_dir() / "slots"
    path.mkdir(parents=True, exist_ok=True)
    return path


def slot_dir(key: str, *, root: Callable[[], Path] = slots_root) -> Path:
    safe = sanitize_slot_key(key)
    path = root() / safe
    path.mkdir(parents=True, exist_ok=True)
    return path


def list_slot_files(key: str, *, directory: Callable[[str], Path] = slot_dir) -> list[Path]:
    # 在解析目录之前检查企业范围，避免读取或创建公共目录。
    if current_company_base() is not None:
        return []
    folder = directory(key)
    files = [
        p
        for p in folder.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in ALLOWED_EXT
    ]
    readable = []
    for path in files:
        try:
            if path.stat().st_size > 0:
                with path.open("rb") as stream:
                    stream.read(1)
                readable.append(path)
        except OSError:
            continue
    return sorted(readable, key=lambda p: p.name.lower())


def clear_slot(key: str, *, directory: Callable[[str], Path] = slot_dir) -> int:
    folder = directory(key)
    removed = 0
    for item in list(folder.iterdir()):
        if item.is_file():
            item.unlink(missing_ok=True)
            removed += 1
        elif item.is_dir():
            shutil.rmtree(item, ignore_errors=True)
            removed += 1
    return removed


def list_drawing_files(
    invitation_id: str,
    *,
    assets_dir: Callable[[], Path] = tender_assets_dir,
) -> list[Path]:
    raw = (invitation_id or "").strip()
    if not DRAWING_ID_RE.fullmatch(raw):
        return []
    folder = assets_dir() / "drawings" / raw
    if not folder.is_dir():
        return []
    files = [
        p
        for p in folder.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in ALLOWED_EXT
    ]
    return sorted(files, key=lambda p: p.name.lower())


def drawing_slot_status(invitation_id: str = "") -> dict[str, object]:
    return drawing_file_summary(list_drawing_files(invitation_id))


def drawing_file_summary(files: list[Path]) -> dict[str, object]:
    return {
        "key": TECH_DRAWING_SLOT.key,
        "title": TECH_DRAWING_SLOT.title,
        "hint": TECH_DRAWING_SLOT.hint or "",
        "fileCount": len(files),
        "files": [{"name": p.name, "sizeBytes": p.stat().st_size} for p in files],
    }
