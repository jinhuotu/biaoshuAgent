import hashlib
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from api.routers import bid_gen
from api.services.bidgen import task_snapshot
from api.services.tenders import preview_pdf
from common.config import get_settings
from common.errors import AppError

GENERATED = "2026-12-17T10:00:00+00:00"
NAME = "商务原表 #1.docx"
PDF = b"%PDF-1.7\n" + b"p" * 64


@pytest.fixture
def record(tmp_path, monkeypatch):
    monkeypatch.setattr(task_snapshot, "tenders_output_dir", lambda: tmp_path)
    monkeypatch.setattr(get_settings(), "tender_preview_converter", "word")
    source = dict(
        taskId="task",
        snapshot="a" * 32 + ".bidgen.json",
        generatedAt=GENERATED,
        contentDigest="digest",
    )
    files = []
    for name, stored in [(NAME, "aaaaaaaaaaaa.docx"), ("交付.zip", "bbbbbbbbbbbb.zip")]:
        (tmp_path / stored).write_bytes(name.encode())
        files.append(
            dict(name=name, stored=stored, sha256=hashlib.sha256(name.encode()).hexdigest())
        )
    result = dict(files=files, generatedAt=GENERATED, contentDigest="digest")
    task = dict(id="task", mode="fusion", result=result)
    (tmp_path / source["snapshot"]).write_text(json.dumps(dict(task=task, files=files)), "utf8")
    row = SimpleNamespace(user_id=1, brief_json={"bidgen": source})

    async def find(db, record_id):
        assert record_id == "record"
        return row

    monkeypatch.setattr(bid_gen.task_bridge, "find_record", find)
    monkeypatch.setattr(bid_gen, "user_is_admin", lambda _: False)
    monkeypatch.setattr(bid_gen, "can_access_menu", lambda _, menu: menu == "/tenders")
    return source


@pytest.mark.asyncio
async def test_preview_uses_verified_copy_and_purges_only_version(record, tmp_path, monkeypatch):
    doc = tmp_path / "aaaaaaaaaaaa.docx"
    calls = []

    def convert(path, dest, kind):
        assert path != doc and path.read_bytes() == NAME.encode()
        calls.append(kind)
        dest.write_bytes(PDF)

    monkeypatch.setattr(preview_pdf, "_convert", convert)
    args = ("record", NAME, SimpleNamespace(id=1), None, GENERATED, "digest")
    response = await bid_gen.record_preview_pdf(*args)
    assert response.media_type == "application/pdf"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-disposition"].startswith("inline")
    assert response.path.read_bytes() == PDF
    assert (await bid_gen.record_preview_pdf(*args)).path == response.path
    assert calls == ["word"]
    assert (await bid_gen.record_review_file(*args)).path == doc
    assert doc.read_bytes() == NAME.encode()
    doc.write_bytes(b"modified")
    for endpoint in (bid_gen.record_review_file, bid_gen.record_preview_pdf):
        with pytest.raises(AppError) as err:
            await endpoint(*args)
        assert err.value.status_code == 422
    task_snapshot.discard_snapshot(record)
    assert not response.path.exists()


@pytest.mark.asyncio
async def test_preview_version_and_access(record, monkeypatch):
    monkeypatch.setattr(preview_pdf, "_convert", lambda *_: pytest.fail("不得调用转换器"))
    owner = SimpleNamespace(id=1)
    for endpoint in (bid_gen.record_review_file, bid_gen.record_preview_pdf):
        with pytest.raises(HTTPException) as denied:
            await endpoint("record", NAME, SimpleNamespace(id=2), None, GENERATED, "digest")
        assert denied.value.status_code == 403
        for time, digest in [(GENERATED, "stale"), ("stale", "digest")]:
            with pytest.raises(AppError) as err:
                await endpoint("record", NAME, owner, None, time, digest)
            assert err.value.status_code == 409
    for name in ("missing.docx", "交付.zip"):
        with pytest.raises(AppError) as err:
            await bid_gen.record_preview_pdf("record", name, owner, None, GENERATED, "digest")
        assert err.value.status_code == 404
    args = ("record", "交付.zip", owner, None)
    assert (await bid_gen.record_review_file(*args)).path == (
        await bid_gen.record_review_file(*args, GENERATED, "digest")
    ).path


@pytest.mark.asyncio
async def test_preview_disabled_and_nonfusion(record, tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "tender_preview_converter", "off")
    args = ("record", NAME, SimpleNamespace(id=1), None, GENERATED, "digest")
    with pytest.raises(AppError) as err:
        await bid_gen.record_preview_pdf(*args)
    assert err.value.status_code == 503
    manifest = tmp_path / record["snapshot"]
    data = json.loads(manifest.read_bytes())
    data["task"]["mode"] = "ordinary"
    manifest.write_text(json.dumps(data), "utf8")
    with pytest.raises(AppError) as err:
        await bid_gen.record_preview_pdf(*args)
    assert err.value.status_code == 404
