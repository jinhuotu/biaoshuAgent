"""Private PDF rendering for verified draft and snapshot contents."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

from api.services.tenders.preview_pdf import ensure_preview_pdf
from common.config import get_settings
from common.errors import AppError, ErrorCode

_preview_lock = Lock()


def cached_pdf(cache: Path, version: str, name: str, digest: str, content: bytes) -> Path:
    kind = (get_settings().tender_preview_converter or "auto").strip().lower()
    key = hashlib.sha256(json.dumps([version, name, digest, kind]).encode()).hexdigest()
    pdf = cache / f"{key}.pdf"
    try:
        with _preview_lock:
            if pdf.is_file() and not pdf.is_symlink():
                return pdf
            cache.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=cache) as tmp:
                # Office 只接触通过校验的副本，转换成功后再原子发布。
                copy = Path(tmp) / Path(name).name
                copy.write_bytes(content)
                ensure_preview_pdf(copy).replace(pdf)
    except (AppError, OSError) as exc:
        raise AppError(
            ErrorCode.INTERNAL,
            "PDF 预览暂不可用，请使用快速预览或下载 Word 核对",
            status_code=503,
        ) from exc
    return pdf
