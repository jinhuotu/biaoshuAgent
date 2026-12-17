"""用手工标注的原表、项目资料和偏离行验证评分与技术起草的边界。"""

import json

from docx import Document
from scripts.maintenance.backend_dependencies import cycles, scan

from api.services.tenders import technical_sources
from api.services.tenders.categories import technical_soft_issues
from api.services.tenders.evidence import Evidence
from api.services.tenders.history_text import sanitize_text
from api.services.tenders.knowledge_recall import style_guide
from api.services.tenders.schema import BidBrief, BidRequirement, DeviationLine, OutlineItem
from api.services.tenders.scoring_basis import (
    ScoringPoint,
    read_scoring_points,
    source_citation,
    word_scoring_blocks,
)
from api.services.tenders.technical_scoring import separate_scorecard
from api.services.tenders.technical_upload import _docx_source_rows


def test_scoring_and_technical_drafting_do_not_import_each_other():
    graph = scan()

    def names(*modules):
        return {"api.services.tenders." + name for name in modules}

    def reachable(start):
        seen = set()
        pending = list(start)
        while pending:
            node = pending.pop()
            if node not in seen:
                seen.add(node)
                pending.extend(graph[node])
        return seen

    shared = names(
        "scoring_basis",
        "technical_scoring",
        "technical_sources",
        "technical_upload",
        "knowledge_recall",
        "history_text",
    )
    drafting = names("gen_tech_plan", "tech_draft")
    rendering = names("scoring_points", "technical_package")
    upstream = names("generate", "extract", "categories", "bid_archive", "gen_biz_resp")
    assert not reachable(shared) & (drafting | rendering | upstream)
    assert not reachable(drafting) & (rendering | upstream)
    assert not reachable(rendering) & (drafting | upstream)
    assert not reachable(names("scoring_points")) & names("technical_package", "technical_upload")
    for group in cycles(graph):
        assert not set(group) & (
            shared | drafting | rendering | names("material_intents", "extract")
        )


def test_original_table_controls_scores_and_block_numbers():
    doc = Document()
    for title in ("第三章 评标办法", "第四章 合同条款"):
        doc.add_paragraph(title)
        row = doc.add_table(rows=1, cols=4).rows[0]
        values = ["2.2", "施工组织设计评分标准（8分）", "施工进度计划", "里程碑完整0至8分"]
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    notes = []
    prior = {"rows": [{"requirement": "里程碑完整0至8分", "maxScore": 5}]}
    points = read_scoring_points("", prior, blocks=word_scoring_blocks(doc), notes=notes)
    assert points == [
        ScoringPoint("2.2", "施工组织设计", 8, "施工进度计划", 0, 8, "里程碑完整0至8分", 1)
    ]
    assert notes == ["2.2 施工进度计划：原表8分，已有抽取结果5分"]


def test_citation_distinguishes_tender_terms_and_verified_entity_facts():
    term = ScoringPoint("2.2", "计划", 8, "工期", 0, 8, "工期", 1)
    facts = {"clauses": {"1.2": {"name": "工期", "value": "30日历天"}}}
    assert source_citation(term, [], library_facts=facts) == ("30日历天", "【招标原文·前附表 1.2】")
    person = ScoringPoint("2.3", "人员", 4, "项目经理", 0, 4, "项目经理姓名", 2)
    ignored = [
        Evidence("旧表", "项目经理：李乙", page=1, subject_match=False),
        Evidence("承诺书", "项目经理：我方承诺另行指派", page=2, subject_match=True),
    ]
    misleading = {"clauses": {"2.3": {"name": "项目经理", "value": "示例姓名"}}}
    assert source_citation(person, [], ignored, misleading) is None
    library = [{"fileId": "A3", "fields": [{"name": "项目经理", "value": "李丙"}]}]
    assert source_citation(person, [], ignored, library) == ("李丙", "【资料库·A3】")
    verified = Evidence("人员.docx", "项目经理：李甲", page=7, subject_match=True)
    assert source_citation(person, [], [*ignored, verified], library) == (
        "李甲",
        "【上传资料·人员.docx·第7页】",
    )


def test_word_block_iterator_is_preserved_for_citation():
    doc = Document()
    detail = (
        "施工进度计划须逐项列明进场、基础施工、设备安装、联调试运转、验收移交的计划日期，"
        "并明确各阶段的资源投入及工序交接的检查责任与记录方式。"
    )
    doc.add_paragraph("第三章 评标办法")
    doc.add_paragraph(detail)
    doc.add_paragraph("第四章 项目需求")
    doc.add_paragraph(detail)
    point = ScoringPoint("2.2", "施工", 8, "进度计划", 0, 8, detail, 1)
    assert source_citation(point, word_scoring_blocks(doc)) == (detail, "【招标原文·原版块 3】")


def test_zero_weight_is_scoring_and_manual_rows_keep_their_order():
    brief = BidBrief(
        outlineItems=[OutlineItem(title="施工组织", kind="tech_plan")],
        deviationLines=[
            DeviationLine(seq="3", requirement="工期", response="30日历天"),
            DeviationLine(seq="5", requirement="进度 计划", response="见施工组织"),
            DeviationLine(seq="7", requirement="资料移交", response="人工填写"),
        ],
    )
    result = separate_scorecard(
        brief,
        [
            BidRequirement(text="进度计划", scoreWeight=0, category="technical"),
            BidRequirement(text="资料移交", category="technical"),
        ],
    )
    assert [line.seq for line in brief.deviationLines] == ["3", "5", "7"]
    assert [(line.seq, line.response) for line in result.deviationLines] == [
        ("3", "30日历天"),
        ("7", "人工填写"),
    ]
    assert result.techScorecard.splitlines()[2:] == ["加分项｜进度计划｜见施工组织｜施工组织"]


def test_score_gaps_are_reported_against_chapters_instead_of_deviations(monkeypatch):
    monkeypatch.setattr("api.services.tenders.assets.load_invitation_text", lambda _: "")
    brief = BidBrief(
        autoDraftTechPlan=True,
        outlineItems=[OutlineItem(title="施工组织", kind="tech_plan")],
        bidRequirements=[
            BidRequirement(
                text="进度计划", category="technical", scoreWeight=0, targetTitle="施工组织"
            ),
            BidRequirement(text="移交资料", category="technical"),
        ],
        deviationLines=[DeviationLine(requirement="交付工期", response="30天")],
    )
    issues = technical_soft_issues(brief)
    assert "技术标：1 条技术要求未列入偏离表（移交资料）" in issues
    assert "技术标：1 个评分点对应章节正文仍为空（进度计划）" in issues
    brief.outlineItems[0].draftBody = "按批准的进度表实施。"
    brief.deviationLines.append(DeviationLine(requirement="移交资料", response="纸质两份"))
    assert not any("偏离表" in msg or "评分点" in msg for msg in technical_soft_issues(brief))


def test_untagged_sources_need_project_and_chapter_matches(tmp_path, monkeypatch):
    monkeypatch.setattr(technical_sources, "source_dir", lambda: tmp_path)
    brief = BidBrief(projectName="甲医院车辆采购（救护车）项目", bidContent="救护车采购")
    a, b = "a" * 16, "b" * 16
    text = "项目名称：甲医院救护车项目\n救护车设备维护资料"
    (tmp_path / f"{a}.meta.json").write_text('{"filename":"救护车.docx"}', encoding="utf-8")
    (tmp_path / f"{a}.jsonl").write_text(json.dumps({"page": 8, "text": text}), encoding="utf-8")
    (tmp_path / f"{b}.txt").write_text("项目名称：乙医院救护车项目\n其他资料", encoding="utf-8")
    index = technical_sources.build_source_index([a, a, b], brief=brief, notes=[])
    assert index == [Evidence("救护车.docx", text, page=8, subject_match=True, seq=1)]
    match = technical_sources.user_sources_for(
        index,
        chapter_title="设备维护",
        requirements=[BidRequirement(text="救护车设备维护资料")],
        notes=[],
    )
    assert match == "【上传资料·救护车.docx·第8页】 " + text
    missing = technical_sources.user_sources_for(
        index,
        chapter_title="装修施工",
        requirements=[],
        notes=[],
        project_name=brief.projectName,
    )
    assert missing == "【待补充】缺少与本章节要求匹配的上传资料"


def test_docx_position_uses_block_numbers_until_page_breaks_are_available(tmp_path):
    path = tmp_path / "方案.docx"
    doc = Document()
    doc.add_paragraph("进场安排")
    doc.save(path)
    assert _docx_source_rows(path, "", has_ocr=False) == [
        {"page": None, "text": "进场安排", "blockIndex": 1, "blockTotal": 1}
    ]
    doc.add_page_break()
    doc.add_paragraph("验收安排")
    doc.save(path)
    assert _docx_source_rows(path, "", has_ocr=False) == [
        {"page": 1, "text": "进场安排"},
        {"page": 2, "text": "验收安排"},
    ]


def test_historical_style_does_not_carry_project_data():
    sample = "一、滨江改造工程质量验收，报价800万元。"
    assert style_guide([sample]) == "按编号步骤组织；质量检查与验收记录"
    assert sanitize_text(sample, BidBrief(projectName="滨江改造工程")) == (
        "一、质量验收，报价（金额略）。"
    )
