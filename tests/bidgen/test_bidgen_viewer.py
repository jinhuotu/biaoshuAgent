import json
from types import SimpleNamespace

import fitz
import pytest
from docx import Document
from fastapi import HTTPException, Response
from test_bidgen_draft_preview import NAME, VERSION, draft  # noqa: F401
from test_bidgen_record_preview import GENERATED, record  # noqa: F401
from test_bidgen_record_preview import NAME as RECORD_NAME

from api.routers import bid_gen
from api.services.bidgen import fusion_drafts, viewer
from api.services.tenders import preview_pdf
from common.errors import AppError


def pdf(path, bookmarks):
    with fitz.open() as doc:
        for title in ("第一章 施工计划", "第二章 商务响应", "第三章 项目证明"):
            page = doc.new_page(width=300, height=450)
            page.insert_text((20, 50), title, fontname="china-s")
            page.insert_text((20, 80), "项目名称", fontname="china-s")
        if bookmarks:
            doc.set_toc([[1, "采购", 1], [2, "资料", 3]])
        doc.save(path)


@pytest.fixture
def convert(monkeypatch):
    calls = []

    def run(src, dest, kind):
        pdf(dest, True)
        calls.append(kind)

    monkeypatch.setattr(preview_pdf, "_convert", run)
    return calls


@pytest.mark.asyncio
async def test_draft_pages(draft, convert):  # noqa: F811
    args = ("task", VERSION, NAME, None, None)
    response = Response()
    index = (await bid_gen.draft_index(*args, response))["data"]
    assert response.headers["cache-control"] == "private, no-store"
    assert index == dict(
        pageCount=3,
        issuesAvailable=False,
        issues=[],
        outline=[dict(level=1, title="采购", page=1), dict(level=2, title="资料", page=3)],
    )
    for n in (0, 4):
        with pytest.raises(AppError) as error:
            await bid_gen.draft_page(*args, n)
        assert error.value.status_code == 404
    for n in (1, 3):
        result = await bid_gen.draft_page(*args, n)
        assert result.media_type == "application/pdf"
        assert result.headers["cache-control"] == "private, no-store"
        with fitz.open(stream=result.body, filetype="pdf") as page:
            assert len(page) == 1
            assert ("施工计划" if n == 1 else "项目证明") in page[0].get_text()
    thumb = await bid_gen.draft_page(*args, 3, "thumb")
    assert thumb.media_type == "image/png"
    pix = fitz.Pixmap(thumb.body)
    assert 0 < pix.width < 300 and abs(1.5 * pix.width - pix.height) < 2
    assert len(convert) == 1
    draft.write_bytes(b"changed")
    with pytest.raises(HTTPException) as err:
        await bid_gen.draft_page(*args, 3)
    assert err.value.status_code == 404


@pytest.mark.asyncio
async def test_formal_version(record, convert, tmp_path):  # noqa: F811
    args = ("record", RECORD_NAME, SimpleNamespace(id=1), None, GENERATED, "digest")
    result = await bid_gen.record_index(*args[:-1], Response(), args[-1])
    assert result["data"]["pageCount"] == 3
    assert (await bid_gen.record_page(*args[:-1], 2, args[-1])).media_type == "application/pdf"
    with pytest.raises(HTTPException) as denied:
        await bid_gen.record_page(
            "record", RECORD_NAME, SimpleNamespace(id=2), None, GENERATED, 1, "digest"
        )
    assert denied.value.status_code == 403
    with pytest.raises(AppError) as stale:
        await bid_gen.record_page(*args[:-1], 2, "other")
    assert stale.value.status_code == 409
    (tmp_path / "aaaaaaaaaaaa.docx").write_bytes(b"tampered")
    with pytest.raises(AppError) as changed:
        await bid_gen.record_page(*args[:-1], 2, args[-1], "thumb")
    assert changed.value.status_code == 422


def test_version_scoped_locations(tmp_path, monkeypatch):
    stage = tmp_path / "stage"
    stage.mkdir()
    Document().save(stage / "doc.docx")
    checks = [
        dict(target=k, message="缺失", severity="required")
        for k in ("field:a", "field:b", "proof:c", "projectName", "price", "response:x")
    ]
    checks[-1]["message"] = "请确认「施工计划」的响应"
    manifest = dict(
        issues=["缺失"],
        checks=checks,
        anchors=[dict(key="c", title="项目证明", source="A")],
        forms=[
            dict(source=x, title="原表", key=x, fields=[dict(key=x.lower(), label="商务响应")])
            for x in ("A", "B")
        ],
    )
    public = fusion_drafts.publish(tmp_path, stage, [dict(name="doc.docx", label="A")], manifest)
    assert fusion_drafts.latest(tmp_path) == public
    assert "缺失" not in json.dumps(public, ensure_ascii=False)
    monkeypatch.setattr(preview_pdf, "_convert", lambda src, dest, kind: pdf(dest, False))
    data = fusion_drafts.preview_index(tmp_path, public["version"], public["files"][0]["name"])
    assert data["issuesAvailable"] is True
    assert [(i["target"], i["page"]) for i in data["issues"]] == [
        ("field:a", 2),
        ("proof:c", 3),
        ("projectName", None),
        ("price", None),
        ("response:x", 1),
    ]
    assert data["outline"][1] == dict(level=1, title="第二章 商务响应", page=2)


def test_page_preserves_direct_transparency_group_without_foreign_references(tmp_path):
    path = tmp_path / "transparency.pdf"
    group = "<</Type/Group/S/Transparency/CS/DeviceRGB>>"
    with fitz.open() as source:
        source.xref_set_key(source.new_page().xref, "Group", group)
        ref = source.get_new_xref()
        source.update_object(ref, "/DeviceRGB")
        indirect = f"<</Type/Group/S/Transparency/CS {ref} 0 R>>"
        source.xref_set_key(source.new_page().xref, "Group", indirect)
        source.save(path)
    with fitz.open(stream=viewer.extract(path, 1, "page"), filetype="pdf") as one:
        assert one.xref_get_key(one[0].xref, "Group") == ("dict", group)
    with fitz.open(stream=viewer.extract(path, 2, "page"), filetype="pdf") as two:
        assert two.xref_get_key(two[0].xref, "Group") == ("null", "null")
