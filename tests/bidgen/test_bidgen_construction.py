"""人工标注的施工前附表、跨页断行和原格式目录。"""
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from api.services.bidgen.construction_formats import parse_original_directory
from api.services.bidgen.construction_scoring import parse_construction_scores
from api.services.bidgen.docx_reader import DocBlock
from api.services.bidgen.integrated_parser import supplement_fusion_facts
from api.services.bidgen.tender_parser import TenderInfo


def paragraph(text, level=0):
    return DocBlock("paragraph", text=text, level=level)


def table(*rows):
    return DocBlock("table", rows=list(rows))


def test_fusion_notice_facts_before_blank_forms():
    info = TenderInfo(purchasers=["示例单位（盖单位章）招标代理机构：示例代理", "示例单位地 址：某路",
                                  "见投标人须知前附表。", "（盖单位章）"], agency="示例代理项目负责人：某人")
    supplement_fusion_facts([
        paragraph("其他：2.本项目招标编号为26-GCZN-0150；"),
        paragraph("投标文件的递交截止时间（投标截止时间，下同）：2026-10-13 10:00:00。"),
        paragraph("标段划分：1；"),
        paragraph("第八章、投标文件格式"),
        paragraph("本项目招标编号为WRONG；"),
        paragraph("投标截止时间：2027-12-12 12:30"),
    ], info)
    assert info.tender_no == "26-GCZN-0150"
    assert info.bid_deadline == "2026-10-13T10:00"
    assert info.purchasers == ["示例单位"]
    assert info.agency == "示例代理"
    assert not info.package_no and not info.lots
    assert any("一个标段" in warning for warning in info.warnings)


def test_fusion_notice_does_not_guess_ambiguous_or_invalid_values():
    for other in ["2026-02-30 08:00", "2026-12-01 08:00:39", "2026-12-02 08:00"]:
        info = TenderInfo()
        supplement_fusion_facts([paragraph("本项目招标编号为A-1；本项目招标编号为B-2；"),
                                 paragraph("投标截止时间：2026-12-01 08:00"),
                                 paragraph("投标截止时间：" + other)], info)
        assert info.tender_no == info.bid_deadline == ""
        assert len(info.warnings) == 2


def test_score_rows_across_pages():
    blocks = [
        paragraph("第三章、评标办法"),
        paragraph("评标办法前附表"),
        table(["2.2.1", "分值构成", "技术标：20分"], ["", "", "商务标：50分"], ["", "", "综合标：30分"]),
        table(["条款号", "评分因素", "评分标准"],
              ["2.2.4(1)", "施工组织设计（总分20分）", "评分因素", "参考评分标准"],
              ["", "", "安全措施", "", "须明确危"]),
        table(["", "", "", "", "险工程清单。"], ["", "", "现场实", "", "监控系"]),
        table(["", "", "施信息化", "", "统满足要求。"],
              ["", "", "技术标可行得满分，不可行不再参与详细评审。"],
              ["2.2.4(2)", "投标报价（总分50分）", "（1）投标报价 满分（30分）", "高于基准价每1%扣2分。"],
              ["2.2.4(3)", "综合标（总分30分）", "项目", "评审标准", "评审计分"],
              ["", "", "考勤", "经理", "按满分计入", "0-4分"],
              ["", "", "", "工人", "按满分计入", "0-4分"],
              ["", "", "服务承诺", "按承诺资源评审", "0-2分"]),
        paragraph("★否决投标的情形"), paragraph("暗标出现投标人名称的；"), paragraph("第四章 合同"),
    ]
    info = TenderInfo()
    parse_construction_scores(blocks, "包1/招标文件.docx", info)
    assert [(g["volume"], g["total"]) for g in info.score_groups] == [
        ("technical", 20), ("business", 50), ("comprehensive", 30)]
    assert info.score_groups[0]["condition"] == "技术标可行得满分，不可行不再参与详细评审。"
    assert [(c.factor, c.min_score, c.max_score, c.details["method"]) for c in info.criteria] == [
        ("安全措施", None, None, "overall"), ("现场实施信息化", None, None, "overall"),
        ("投标报价", None, 30, "individual"), ("考勤 · 经理", 0, 4, "fixed"),
        ("考勤 · 工人", 0, 4, "fixed"), ("服务承诺", 0, 2, "individual")]
    assert info.criteria[0].rule == "须明确危险工程清单。"
    assert info.criteria[1].rule == "监控系统满足要求。"
    assert info.criteria[2].rule == "高于基准价每1%扣2分。"
    assert info.criteria[3].details["fixedScore"] == 4
    assert info.criteria[0].source_path == "包1/招标文件.docx"
    assert [(s["table"], s["row"]) for s in info.criteria[0].details["sources"]] == [(2, 3), (3, 1)]
    assert [v["rule"] for v in info.veto_conditions] == ["暗标出现投标人名称的；"]


def test_repeated_header_and_merged_volume_with_score_before_rule(tmp_path):
    from api.services.bidgen.docx_reader import read_docx_blocks
    doc = Document()
    doc.add_paragraph("评标办法前附表")
    headers = ["类别", "评分因素", "分值", "评分标准"]
    grid = doc.add_table(rows=3, cols=4)
    for row, values in zip(grid.rows, [headers, ["技术标（15分）", "安全", "5", "核验安全记录"],
                                       ["", "质量", "4分", "核验记录"]]):
        for cell, value in zip(row.cells, values):
            cell.text = value
    grid.cell(1, 0).merge(grid.cell(2, 0))
    doc.add_page_break()
    doc.add_paragraph("续表")
    more = doc.add_table(rows=3, cols=4)
    for row, values in zip(more.rows, [headers, ["", "工期", "0-6分", "按工期评分"],
                                       ["否决条件", "超期否决", "", ""]]):
        for cell, value in zip(row.cells, values):
            cell.text = value
    path = tmp_path / "工程.docx"
    doc.save(path)
    info = TenderInfo()
    parse_construction_scores(read_docx_blocks(path), path.name, info)
    assert [(c.factor, c.min_score, c.max_score, c.rule) for c in info.criteria] == [
        ("安全", None, 5, "核验安全记录"), ("质量", None, 4, "核验记录"), ("工期", 0, 6, "按工期评分")]
    assert info.score_groups[0]["total"] == 15
    assert info.veto_conditions[0]["source"]["row"] == 3
    assert "超期否决" in info.veto_conditions[0]["rule"]


def test_original_directory_with_three_numbering_styles():
    doc = Document()
    doc.add_heading("第八章、投标文件格式", 1)
    doc.add_paragraph("目 录")
    for _ in range(2):
        p = doc.add_paragraph("投标保证金")
        num = OxmlElement("w:numPr")
        ident = OxmlElement("w:numId")
        ident.set(qn("w:val"), "5")
        num.append(ident)
        p._p.get_or_add_pPr().append(num)
        doc.add_paragraph("二、授权委托书（如有）")
        doc.add_paragraph("施工组织格式" if not _ else "施工组织设计")
    doc.add_paragraph("格式自拟")
    doc.add_heading("第九章 合同", 1)
    from io import BytesIO
    stream = BytesIO()
    doc.save(stream)
    blocks = [table(["3.4.1", "投标保证金", "☑不要求 □要求"]),
              paragraph("3.1.1 投标文件应包括下列内容："), paragraph("施工组织设计。")]
    rows = parse_original_directory(stream, "施工招标.docx", blocks, TenderInfo())
    assert [r.title for r in rows] == ["投标保证金", "授权委托书（如有）", "施工组织格式"]
    assert [r.details["applicability"] for r in rows] == ["excluded", "conditional", "required"]
    assert rows[0].details["originalNumber"] == "1."
    assert rows[0].details["bodyBlock"] == 6
    assert rows[1].details["originalNumber"] == "二、"
    assert rows[2].details["bodyTitle"] == "施工组织设计"
    assert rows[2].details["mode"] == "draft"
    assert rows[2].details["notice"] == {"text": "施工组织设计。", "block": 3}
    assert rows[2].details["preview"] == ["格式自拟"]


def test_body_only_titles_match_shared_chapter_rules_and_disallow_drafts(tmp_path):
    from api.services.bidgen.docx_reader import read_docx_blocks
    from api.services.bidgen.integrated_parser import format_chapter_bodies
    from api.services.tenders.native_format import word_format_section
    doc = Document()
    doc.add_paragraph("投标文件应包括以下内容：")
    doc.add_paragraph("（一）施工组织设计；")
    doc.add_paragraph("（二）投标函；")
    doc.add_paragraph("（三）廉洁承诺书。")
    doc.add_paragraph("响应文件格式")
    doc.add_paragraph("一、施工组织设计")
    doc.add_paragraph("不得自行编制，按原格式填报。")
    doc.add_paragraph("投标函")
    doc.add_table(rows=2, cols=2)
    path = tmp_path / "施工.docx"
    doc.save(path)
    blocks = read_docx_blocks(path)
    info = TenderInfo()
    items = parse_original_directory(path, path.name, blocks, info)
    assert word_format_section(path)[0] == items[0].details["chapter"] == "响应文件格式"
    assert next(format_chapter_bodies(blocks))[0].text == "一、施工组织设计"
    assert [i.title for i in items] == ["施工组织设计", "投标函"]
    assert items[0].details["mode"] == "original"
    assert items[1].details["hasTable"]
    assert info.format_gaps == [dict(title="廉洁承诺书", source=path.name, block=4)]
