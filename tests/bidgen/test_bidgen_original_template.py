from io import BytesIO

import pytest
from docx import Document
from docx.oxml.ns import qn

from api.services.bidgen.original_template.manifest import discover


@pytest.mark.parametrize("title", ["第五章 投标文件格式", "第六部分、投标文件编制格式", "第三卷 响应文件格式",
                                   "附件一：投标文件格式", "投标文件组成及格式", "投标文件编制示范文本"])
def test_chapter_evidence_and_bounds(title):
    doc = Document()
    doc.add_paragraph("请按第八章投标文件格式编制。")
    doc.add_paragraph("第八章投标文件格式")
    doc.add_paragraph("第九章合同")
    doc.add_heading(title, 1)
    doc.add_heading("一、投标函", 2)
    doc.add_paragraph("投标人：____")
    doc.add_heading("其他材料", 1)
    assert [(c.start, c.end) for c in discover(doc)] == [(3, 6)]


def test_distinct_volumes_and_duplicates():
    doc = Document()
    for title in ("商务标格式", "技术投标文件格式", "报价文件格式", "报价标格式"):
        doc.add_heading(title, 1)
        doc.add_paragraph("签章：____")
    assert [c.group for c in discover(doc)] == ["商务标格式", "技术标格式", "报价标格式", "报价标格式"]


def blob(doc):
    stream = BytesIO()
    doc.save(stream)
    return stream.getvalue()


def test_section_inheritance_at_both_edges():
    from docx.shared import Mm
    from api.services.bidgen.original_template.sections import slice_original

    doc = Document()
    doc.sections[0].footer.paragraphs[0].text = "页脚编号-703"
    doc.add_paragraph("前文")
    doc.add_section().page_width = Mm(230)
    doc.add_heading("第五章 投标文件格式", 1)
    doc.add_paragraph("投标人：____")
    doc.add_section().page_width = Mm(280)
    doc.add_paragraph("投标函")
    doc.add_heading("第六章 合同", 1)
    doc.add_section().page_width = Mm(190)
    raw = slice_original(blob(doc), discover(doc)[0])
    out = Document(BytesIO(raw))
    assert [round(s.page_width.mm) for s in out.sections] == [230, 280]
    assert out.sections[0].footer.paragraphs[0].text == "页脚编号-703"
    assert all(p.text not in ("前文", "第六章 合同") for p in out.paragraphs)


def box(doc, table):
    from copy import deepcopy
    from lxml import etree as ET
    from api.services.bidgen.original_template.tables import MC
    alt = ET.SubElement(doc.add_paragraph()._p, MC+"AlternateContent")
    for name in ("Choice", "Fallback"):
        node = ET.SubElement(ET.SubElement(alt, MC+name), qn("w:txbxContent"))
        node.append(deepcopy(table._tbl))
    table._tbl.getparent().remove(table._tbl)
    return alt


def test_merged_grid_and_alternate_branches():
    from api.services.bidgen.original_template.tables import tables
    doc = Document()
    t = doc.add_table(rows=3, cols=3)
    t.cell(0, 0).merge(t.cell(1, 0)).text = "姓名"
    t.cell(0, 1).merge(t.cell(0, 2)).text = "证书"
    alt = box(doc, t)
    grid, = tables(doc.element.body)
    assert grid.boxed and len(grid.copies) == 2
    assert grid.rows[1][0].merge == "continue"
    assert grid.rows[0][1].width == 2
    assert grid.rows[2][2].col == 3
    next(alt[1].iter(qn("w:t"))).text = "姓名不符"
    with pytest.raises(ValueError, match="兼容分支"):
        tables(doc.element.body)


def test_company_person_and_performance_do_not_cross_fill():
    from api.services.bidgen.original_template.fields import plan_grid, bind
    from api.services.bidgen.original_template.tables import tables
    from api.services.tenders.confirmed_form import LABELS
    doc = Document()
    for rows in [[["投标人名称", ""], ["注册地址", ""], ["技术负责人", "姓名", ""]],
                 [["项目名称", ""], ["发包人名称", ""]]]:
        t = doc.add_table(rows=0, cols=3)
        for vals in rows:
            cells = t.add_row().cells
            if len(vals) == 2:
                cells[1].merge(cells[2])
            for c, v in zip(cells, vals):
                c.text = v
    profile = {"company": {"address": "东路8号"}, "techLead": {"name": "甲乙"},
               "performances": [{"project": "历史合同", "buyer": "采购方"}]}
    org, history = [plan_grid(g, str(i), profile, LABELS) for i, g in enumerate(tables(doc.element.body))]
    assert bind(org, {}, {"bidderName": "公司甲"}) == []
    assert [x["value"] for x in org["fields"]] == ["公司甲", "东路8号", "甲乙"]
    assert bind(history, {}, {"projectName": "本次投标"})
    assert history["fields"][0]["value"] == ""
    assert history["options"][0]["values"] == {"项目名称": "历史合同", "发包人名称": "采购方"}


def test_form_values_written_to_both_copies_and_preserve_signoff(tmp_path):
    from api.services.bidgen.original_template.fields import bind
    from api.services.tenders.confirmed_form import OriginalForm
    from api.services.tenders.schema import BidBrief
    doc = Document()
    t = doc.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "投标人名称"
    t.cell(1, 0).text = "签章"
    box(doc, t)
    doc.add_paragraph("投标人：\t（盖单位章）")
    form = OriginalForm("测试.docx", blob(doc))
    form.inspect()
    assert not form.issues
    brief = BidBrief(bidderName="甲方公司")
    for plan in form.plans:
        assert not bind(plan, {}, brief.model_dump())
    dest = tmp_path / "out.docx"
    form.render(brief, "", "", {}, dest)
    result = Document(dest)
    assert result.paragraphs[-1].text == "投标人：甲方公司\t（盖单位章）"
    assert [n.text for n in result.element.body.iter(qn("w:t"))].count("甲方公司") == 2
    assert len(list(result.element.body.iter(qn("w:tbl")))) == 2


def test_split_evidence_note_and_separate_bindings():
    from api.services.tenders.confirmed_form import OriginalForm
    doc = Document()
    doc.add_paragraph("注：本表后应附营业执照、投标人资质证书副本")
    doc.add_paragraph("和安全生产许可等材料的复印件或扫描件。")
    form = OriginalForm("包1.docx", blob(doc))
    form.inspect()
    assert not form.issues
    assert list(form.positions.values()) == [(2, "business_license"), (2, "qualification"), (2, "safety_license")]


def test_technical_drafts_require_permission_and_confirmed_inputs():
    from api.services.bidgen.original_template.technical import drafts
    from api.services.tenders.confirmed_form import OriginalForm
    form = OriginalForm("工程.docx", b"")
    form.sections = [dict(mode="draft", applicability="required", targets=[
        dict(id="C-002", factor="施工资源", rule="机械进场前验收。", anchor="资源；"),
        dict(id="C-003", factor="质量", rule="", anchor="")])]
    form.plans = [dict(title="施工设备表", fields=[dict(label="设备名称", value="复核机具甲")])]
    assert list(drafts([form])) == ["C-002"]
    assert "复核机具甲" in drafts([form])["C-002"]
    assert form.responses == {}
    form.sections[0]["mode"] = "original"
    assert not drafts([form])


def test_blind_split_removes_business_media_and_metadata(tmp_path):
    from PIL import Image
    from zipfile import ZipFile
    from api.services.bidgen.original_template.validation import blind_parts, blind_required
    from api.services.tenders.confirmed_form import OriginalForm
    assert blind_required("施工组织设计采用“暗标”评审")
    assert not blind_required("若采用暗标评审，按附表七装订。")
    doc = Document()
    doc.core_properties.author = "发件企业"
    doc.add_paragraph("发件企业")
    picture = tmp_path / "proof.png"
    Image.new("RGB", (10, 10), "green").save(picture)
    doc.add_picture(str(picture))
    doc.add_section()
    doc.add_heading("施工组织设计", 1)
    doc.add_paragraph("临边安装围挡。")
    form = OriginalForm("工程.docx", blob(doc), blind_title="施工组织设计", identities=["发件企业"])
    path = tmp_path / "input.docx"
    doc.save(path)
    commercial, blind = blind_parts(form, path)
    tech = Document(BytesIO(blind))
    assert not tech.core_properties.author
    assert [p.text for p in tech.paragraphs] == ["施工组织设计", "临边安装围挡。"]
    assert not any(n.startswith("word/media/") for n in ZipFile(BytesIO(blind)).namelist())
    assert Document(BytesIO(commercial)).paragraphs[0].text == "发件企业"
    doc.add_paragraph("发件企业")
    doc.save(path)
    with pytest.raises(ValueError, match="身份信息"):
        blind_parts(form, path)


def test_upper_and_lower_amount_on_the_same_line():
    from api.services.bidgen.original_template.writer import _write_cell
    doc = Document()
    c = doc.add_table(rows=1, cols=1).cell(0, 0)
    c.text = "大写：小写："
    _write_cell(c._tc, dict(kind="money", value="102.50"))
    assert c.text == "大写：壹佰零贰元伍角  小写：102.50"


def test_cross_run_placeholder_keeps_text_and_styles():
    from api.services.bidgen.original_template.writer import replace_tokens
    p = Document().add_paragraph("受托：")
    p.add_run("（项目").bold = True
    p.add_run("名称）标段").italic = True
    replace_tokens(p._p, {"（项目名称）": "工程甲"})
    assert p.text == "受托：工程甲标段"
    assert p.runs[1].bold and p.runs[2].italic


def test_inconsistent_manager_and_duration_are_blocked():
    from api.services.bidgen.original_template.validation import consistency
    def plan(title, **values):
        return dict(title=title, fields=[dict(label=k, value=v, kind="blank", row=1) for k,v in values.items()])
    assert not consistency([plan("投标函附录", 姓名="甲", 投标工期="30日历天"),
                            plan("正文填报栏", 项目经理姓名="甲", 工期="30"),
                            plan("类似项目情况表", 姓名="乙")])
    assert len(consistency([plan("投标函附录", 姓名="甲", 投标工期="30"),
                            plan("正文填报栏", 项目经理姓名="乙", 工期="40")])) == 2
