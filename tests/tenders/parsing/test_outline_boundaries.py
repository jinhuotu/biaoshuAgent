"""分流与大纲恢复。预期的原件顺序、人工修改和卷别由用例独立指定。"""

from unittest.mock import Mock

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from scripts.maintenance.backend_dependencies import cycles, scan

from api.services.tenders import (
    assets,
    format_source,
    native_outline,
    requirement_bid,
    volume_rules,
)
from api.services.tenders.schema import BidBrief, OutlineItem

EXPECTED_GROUPS = [
    "第一部分 资格证明",
    "第二部分 商务与技术文件",
    "第三部分 承诺函",
    "第四部分 报价文件",
]


def test_outline_readers_cannot_reach_renderers():
    graph = scan()
    prefix = "api.services.tenders."

    def names(*modules):
        return {prefix + m for m in modules}

    readers = names(
        "volume_rules", "classifier", "outline", "invitation_attachment", "invitation_format"
    )
    branches = names("native_outline", "requirement_outline")
    routing = names("requirement_bid")
    builders = names(
        "assemble",
        "generate",
        "document",
        "native_format",
        "pdf_format",
        "categories",
        "gen_tech_plan",
        "gen_biz_resp",
        "body_render",
        "chapter_render",
    )
    assert readers | branches | routing | builders <= graph.keys()
    for group in cycles(graph):
        assert not (readers | branches | routing).intersection(group), group

    # 检查全部可达模块，防止新增中间层或局部导入绕过边界。
    for roots, forbidden in (
        (readers, branches | routing | builders),
        (branches, routing | builders),
        (routing, builders),
    ):
        pending = [[node] for node in roots]
        seen = set()
        while pending:
            path = pending.pop()
            node = path[-1]
            if node in seen:
                continue
            assert node not in forbidden, " -> ".join(path)
            seen.add(node)
            pending.extend([*path, child] for child in graph[node] if child not in seen)

    for entry in names("generate", "document"):
        assert prefix + "native_format" not in graph[entry]


def test_native_chapter_restores_order_edits_and_required_forms(tmp_path, monkeypatch):
    invite = "abcde12345"
    monkeypatch.setattr(assets, "tender_invitations_dir", lambda: tmp_path)
    # 隔离原件的文本提取，不再用截取件二次恢复样式。
    monkeypatch.setattr(format_source, "word_format_file", lambda _: None)
    source = tmp_path / f"{invite}.docx"
    doc = Document()
    for line in ("第六章 投标文件格式", "一、投标函", "二、授权委托书", "三、报价表"):
        doc.add_paragraph(line)
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "四、业绩证明"
    doc.save(source)
    original = source.read_bytes()
    (tmp_path / f"{invite}.txt").write_text(
        "应当提交《中小企业声明函》\n必须提供材料承诺书", encoding="utf-8"
    )
    brief = BidBrief(
        invitationId=invite,
        requirementsDriven=True,
        layoutMode="requirements",
        outlineItems=[
            OutlineItem(id="req-group-quote", title="第四部分 报价文件"),
            OutlineItem(
                id="auth", title="授权委托书", kind="auth", skipped=True, draftBody="手填内容"
            ),
            OutlineItem(id="extra", title="保留说明"),
        ],
    )
    assert requirement_bid.prepare_requirements_bid(brief) == []
    assert (brief.outlineChapter, brief.layoutMode, brief.requirementsDriven) == (
        "第六章 投标文件格式",
        "outline",
        False,
    )
    assert [item.title for item in brief.outlineItems] == [
        "一、投标函",
        "授权委托书",
        "三、报价表",
        "保留说明",
        "中小企业声明函",
        "技术方案",
        "技术偏离表",
    ]
    edited = brief.outlineItems[1]
    assert (edited.id, edited.skipped, edited.draftBody) == ("auth", True, "手填内容")
    saved = brief.model_dump()
    assert native_outline.prefer_native_format(brief)
    assert brief.model_dump() == saved
    assert source.read_bytes() == original


def test_styles_keep_existing_parent_and_respect_direct_body_level(tmp_path):
    doc = Document()
    doc.add_heading("技术方案", 1)
    doc.add_heading("质量保证方案", 3)
    doc.add_heading("安装实施方案", 4)
    paragraph = doc.add_heading("调试方案", 2)
    level = OxmlElement("w:outlineLvl")
    level.set(qn("w:val"), "9")
    paragraph._p.get_or_add_pPr().append(level)
    path = tmp_path / "format.docx"
    doc.save(path)

    brief = BidBrief(
        outlineChapter="第六章 投标文件格式",
        outlineItems=[OutlineItem(id="draft", title="技术方案", kind="tech_plan")],
    )
    assert native_outline.prefer_native_format(brief, resolve_format=lambda _: path)
    assert [(i.title, i.level, i.tocEligible) for i in brief.outlineItems] == [
        ("技术方案", 1, None),
        ("技术偏离表", 1, None),
        ("质量保证方案", 2, True),
        ("安装实施方案", 3, True),
    ]


def test_without_format_or_requirements_keep_existing_layout(monkeypatch):
    lookup = Mock(side_effect=AssertionError("不应读取格式章缓存"))
    monkeypatch.setattr(format_source, "word_format_file", lookup)
    monkeypatch.setattr(assets, "tender_invitations_dir", lookup)
    for invitation_id, text in (("", "营业执照"), ("../invalid", "采购单位介绍")):
        brief = BidBrief(invitationId=invitation_id, layoutMode="chapter5")
        saved = brief.model_dump()
        assert requirement_bid.prepare_requirements_bid(brief, text=text) == []
        assert brief.model_dump() == saved
        assert format_source.invitation_text(brief) == ""
    lookup.assert_not_called()


def test_explicit_requirements_skip_completeness_and_omit_empty_groups(monkeypatch):
    monkeypatch.setattr(format_source, "word_format_file", Mock(side_effect=AssertionError))
    brief = BidBrief(requirementsDriven=True)
    notes = requirement_bid.prepare_requirements_bid(brief, text="投标人须提交《保密承诺书》")
    assert notes and "缺少" not in notes[0]
    assert brief.layoutMode == "requirements"
    assert [i.title for i in brief.outlineItems if i.level == 1] == EXPECTED_GROUPS
    technical = requirement_bid.volume_items(brief, "technical")
    assert [i.title for i in technical if i.level == 1] == ["第二部分 商务与技术文件"]
    (form,) = [
        i for i in requirement_bid.volume_items(brief, "business") if i.title == "保密承诺书"
    ]
    assert (form.level, form.rawTitle, form.inviteExcerpt, form.draftBody) == (
        2,
        "保密承诺书",
        "投标人须提交《保密承诺书》",
        "",
    )


@pytest.mark.parametrize(
    "kind,title,key,expected",
    [
        ("unknown", "质量保证金", "", "business"),
        ("tech_dev", "商务偏离", "", "technical"),
        ("letter", "施工方案", "", "business"),
        ("scan", "产品图册", "product", "technical"),
    ],
)
def test_volume_rules_keep_kind_and_title_priority(kind, title, key, expected):
    assert volume_rules.item_volume(kind=kind, title=title, key=key) == expected


def test_requirement_docx_preserves_group_titles_in_toc_and_body(tmp_path):
    from api.services.tenders.document import build_bid_docx

    brief = BidBrief(requirementsDriven=True, projectName="设备采购")
    requirement_bid.prepare_requirements_bid(brief, text="投标人须提交《保密承诺书》及营业执照。")
    path, _ = build_bid_docx(
        brief,
        tmp_path / "full.docx",
        volume="full",
        catalog_slots=[],
        catalog_media={},
        catalog_facts=[],
        defer_layout=True,
    )
    lines = [p.text for p in Document(path).paragraphs]
    toc = [line.split("\t")[0] for line in lines if "\t" in line]
    assert [title for title in toc if title in EXPECTED_GROUPS] == EXPECTED_GROUPS
    assert [line for line in lines if line in EXPECTED_GROUPS] == EXPECTED_GROUPS
