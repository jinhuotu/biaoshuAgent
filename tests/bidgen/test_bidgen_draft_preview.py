import hashlib
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from api.routers import bid_gen
from api.services.tenders import preview_pdf
from common.config import get_settings
from common.errors import AppError, ErrorCode

VERSION = "a" * 32
NAME = "内部草稿-1-aaaaaaaaaa.docx"
PDF = b"%PDF-1.7\n" + b"p" * 64 + b"%%EOF"


@pytest.fixture
def draft(tmp_path, monkeypatch):
    folder = tmp_path / "internal-drafts" / VERSION
    folder.mkdir(parents=True)
    doc = folder / NAME
    doc.write_bytes(b"original")
    item = {"name": NAME, "sha256": hashlib.sha256(b"original").hexdigest()}
    (folder / "index.json").write_text(json.dumps({"files": [item]}), "utf8")
    service = SimpleNamespace(_load=lambda _: {"mode": "fusion"}, _folder=lambda _: tmp_path)
    monkeypatch.setattr(bid_gen, "_service", lambda _: service)
    monkeypatch.setattr(bid_gen, "user_is_admin", lambda _: True)
    monkeypatch.setattr(get_settings(), "tender_preview_converter", "word")
    return doc


@pytest.mark.asyncio
async def test_pdf_uses_verified_copy_and_private_cache(draft, monkeypatch):
    calls = []

    def convert(doc, dest, kind):
        assert doc != draft and doc.read_bytes() == b"original"
        calls.append(kind)
        dest.write_bytes(PDF)

    monkeypatch.setattr(preview_pdf, "_convert", convert)
    preview = bid_gen.fusion_draft_preview
    args = ("task", VERSION, NAME, None, None)
    first = await preview(*args)
    assert first.media_type == "application/pdf"
    assert first.headers["content-disposition"].startswith("inline")
    assert first.headers["cache-control"] == "private, no-store"
    assert first.path.read_bytes() == PDF
    assert (await preview(*args)).path == first.path
    monkeypatch.setattr(get_settings(), "tender_preview_converter", "wps")
    assert (await preview(*args)).path != first.path
    assert calls == ["word", "wps"]
    assert draft.read_bytes() == b"original"
    assert sorted(p.name for p in draft.parent.iterdir()) == ["index.json", NAME]
    for version, name in [("invalid", NAME), (VERSION, "index.json"), (VERSION, first.path.name)]:
        with pytest.raises(HTTPException) as exc:
            await preview("task", version, name, None, None)
        assert exc.value.status_code == 404
    draft.write_bytes(b"changed")
    with pytest.raises(HTTPException) as exc:
        await preview(*args)
    assert exc.value.status_code == 404
    assert calls == ["word", "wps"]


@pytest.mark.asyncio
async def test_pdf_denied_before_conversion(draft, monkeypatch):
    async def deny(db, user):
        raise HTTPException(403, "无权访问")

    monkeypatch.setattr(bid_gen, "user_is_admin", lambda _: False)
    monkeypatch.setattr(bid_gen, "require_tender_lib_read", deny)
    monkeypatch.setattr(preview_pdf, "_convert", lambda *_: pytest.fail("不得调用转换器"))
    with pytest.raises(HTTPException) as exc:
        await bid_gen.fusion_draft_preview("task", VERSION, NAME, None, None)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["off", "auto"])
async def test_pdf_unavailable_is_sanitized(draft, monkeypatch, kind):
    def fail(*args):
        raise AppError(ErrorCode.INTERNAL, "secret-path", status_code=500)

    monkeypatch.setattr(get_settings(), "tender_preview_converter", kind)
    monkeypatch.setattr(preview_pdf, "_convert", fail)
    with pytest.raises(AppError) as exc:
        await bid_gen.fusion_draft_preview("task", VERSION, NAME, None, None)
    assert exc.value.status_code == 503
    assert "secret-path" not in str(exc.value)
    assert draft.read_bytes() == b"original"
