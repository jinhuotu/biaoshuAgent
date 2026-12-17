"""验证原版组卷复用现有章节规则，避免回到商务起草入口。"""

import pytest
from scripts.maintenance.backend_dependencies import cycles, scan

from api.services.tenders import categories, tech_text, volume_rules
from api.services.tenders.assembly_plan import is_business_response
from api.services.tenders.business_draft_policy import chapter_role
from api.services.tenders.schema import BidBrief, OutlineItem


def test_assembly_dependencies_do_not_lead_back_to_business_generation():
    graph = scan()

    def names(*modules):
        return {"api.services.tenders." + module for module in modules}

    upstream = names("categories", "gen_biz_resp")
    writers = names(
        "business_draft_policy",
        "business_render",
        "full_bid_sections",
        "modules",
        "native_format",
        "pdf_format",
    )
    for group in cycles(graph):
        assert not set(group) & (writers | upstream)

    pending = list(writers | names("assembly_plan", "original_content"))
    seen = set()
    while pending:
        module = pending.pop()
        if module not in seen:
            seen.add(module)
            pending.extend(graph[module])
    assert not seen & upstream


def test_chapter_text_preserves_manual_content_and_limits_fallback():
    assert categories.chapter_draft_text is tech_text.chapter_draft_text
    main = OutlineItem(title="实施方案", kind="tech_plan")
    other = OutlineItem(title="进度计划", kind="tech_chapter")
    brief = BidBrief(techPlanNote="分区施工", outlineItems=[main, other])
    assert tech_text.chapter_draft_text(main, brief) == "分区施工"
    assert tech_text.chapter_draft_text(other, brief) == (
        "【待响应】请按招标文件补充本章响应，缺事实处勿编造。"
    )
    main.skipped = True
    assert tech_text.chapter_draft_text(other, brief) == "分区施工"
    other.draftBody = "  按周验收  "
    assert tech_text.chapter_draft_text(other, brief) == "按周验收"


@pytest.mark.parametrize(
    ("title", "expected"),
    [("投标文件 商务标", True), ("响应文件 技术部分", True), ("技术标编制说明", False)],
)
def test_volume_labels(title, expected):
    assert categories.is_volume_label is volume_rules.is_volume_label
    assert volume_rules.is_volume_label(title) is expected


@pytest.mark.parametrize(
    ("title", "kind", "body", "role", "response"),
    [
        ("特殊承诺", "unknown", "", "offer", True),
        ("合同条款响应", "unknown", "", "commitment", True),
        ("已有声明", "commitment_copy", "人工保留", "commitment", True),
        ("已有声明", "commitment_copy", "", "", False),
        ("商务偏离表", "biz_dev", "", "deviation", False),
    ],
)
def test_business_roles(title, kind, body, role, response):
    item = OutlineItem(title=title, kind=kind, draftBody=body)
    assert chapter_role(item) == role
    assert is_business_response(item) is response
