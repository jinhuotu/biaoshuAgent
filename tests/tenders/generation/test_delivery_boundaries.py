"""通用标书生成、交付质检与人工复核的依赖边界。"""

import pytest
from scripts.maintenance.backend_dependencies import cycles, scan

from api.services.tenders import assets, generate, qa, qa_review, qa_text
from api.services.tenders.schema import BidBrief
from common.errors import AppError, ErrorCode


def test_tender_services_have_no_import_cycles():
    graph = scan()
    upper = {generate.__name__, qa.__name__, qa_review.__name__}
    assert generate.__name__ not in graph[qa.__name__]
    for module in (assets, qa_text, qa_review):
        assert not graph[module.__name__] & upper
    assert not [
        group
        for group in cycles(graph)
        if any(name.startswith("api.services.tenders.") for name in group)
    ]


@pytest.mark.parametrize(
    "name", ["ABC123456DEF.format.docx", "abc123456def.pdf", "abcdef123456.docx"]
)
def test_download_uses_output_directory_only(tmp_path, monkeypatch, name):
    monkeypatch.setattr(assets, "tenders_output_dir", lambda: tmp_path)
    path = tmp_path / name
    path.write_bytes(b"bid")
    assert generate.resolve_output_file is assets.resolve_output_file
    assert generate.resolve_output_file(f" folder\\sub/{name} ") == path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, upload, status, code, message",
    [
        ("abc123456def.qa.json", False, 400, ErrorCode.BAD_REQUEST, "invalid tender file name"),
        ("abcdef123456.docx", False, 404, ErrorCode.NOT_FOUND, "tender file not found"),
        ("ignored", True, 422, ErrorCode.VALIDATION, "上传的 Word 无法读取"),
    ],
)
async def test_inspection_rejects_unavailable_inputs(
    tmp_path, monkeypatch, name, upload, status, code, message
):
    monkeypatch.setattr(assets, "tenders_output_dir", lambda: tmp_path)
    with pytest.raises(AppError) as exc:
        await qa.inspect_bid(
            None,
            public_id="abcdef123456",
            brief=BidBrief(),
            docx_file=name,
            source="upload" if upload else "generated",
            bid_path=tmp_path / "missing.docx" if upload else None,
        )
    error = exc.value
    assert (error.status_code, error.code, error.msg) == (status, code, message)


def test_review_matches_normalized_requirement_within_kind_only():
    requirement = "“A-1” /（签章）"
    assert qa.compact_text(requirement) == "a1签章"
    review = {"status": "confirmed", "owner": "复核员"}
    old = {"kind": "signature_seal", "requirement": requirement, "review": review}
    match = {"kind": "signature_seal", "requirement": "a1签章"}
    other = {"kind": "electronic_signature", "requirement": "a1签章"}
    qa_review.preserve_reviews({"attentionItems": [old]}, {"attentionItems": [match, other]})
    assert match["review"] == review and match["review"] is not review
    assert "review" not in other
