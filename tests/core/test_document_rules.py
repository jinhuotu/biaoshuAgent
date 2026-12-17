"""独立样例验证共享规则、业务调用入口和依赖方向。"""

from decimal import Decimal
from pathlib import Path

import pytest
from docx import Document
from openpyxl import Workbook
from scripts.maintenance.backend_dependencies import cycles, scan

from api.services.document_rules.bidder import named_bidders, same_company
from api.services.document_rules.materials import material_kinds
from api.services.document_rules.quote_sheet import parse_money, sheet_from_rows
from api.services.knowledge.classify import classify_kb_document, should_skip_kb_retrieval
from api.services.knowledge.rerank import query_slot_keys
from api.services.quotes.ingest import doc_parser, quote_parser
from api.services.tenders import company_identity, match, quote, tables


def test_document_dependencies_flow_one_way():
    graph = scan()
    rules = "api.services.document_rules"
    knowledge = "api.services.knowledge"
    quotes = "api.services.quotes"
    tenders = "api.services.tenders"

    def package(name: str) -> str:
        return ".".join(name.split(".")[:3])

    forbidden = {knowledge: {quotes, tenders}, quotes: {tenders}}
    violations = [
        (source, target)
        for source, targets in graph.items()
        for target in targets
        if (package(source) == rules and package(target) != rules)
        or package(target) in forbidden.get(package(source), set())
    ]
    assert not violations
    # 即使经第三方服务间接回调，也不能让三个业务包重新落入同一个环。
    for group in cycles(graph):
        domains = {package(name) for name in group} & {knowledge, quotes, tenders}
        assert len(domains) <= 1, group


def test_bidder_identity_and_qualification_text():
    body = "投标人：必须提供甲方有限公司证明\n响应人：蓝海有限公司\n供应商：蓝海有限公司"
    assert named_bidders(body) == ["蓝海有限公司"]
    assert company_identity.foreign_bidder(body, "青山有限公司")
    assert same_company("蓝海（南京）有限公司", "蓝海 (南京) 有限公司")
    assert not same_company("", "")
    assert same_company("旧名", "新名", left_code=" ab 123", right_code="AB123")
    assert not same_company("蓝海", "蓝海", left_code="AB123", right_code="AB124")
    assert classify_kb_document(text=body, bidder_name="青山有限公司").skip_vectorize


@pytest.mark.parametrize(
    ("tags", "content", "skip"),
    [
        (["投标资料"], "", True),
        (["tech_bid"], "投标人：青山有限公司", False),
        (["投标资料", "bidder:青山有限公司"], "产品资质", False),
        (["投标资料", "bidder:青山有限公司"], "供应商：蓝海有限公司", True),
        (["tech_bid", "bidder:蓝海有限公司"], "投标人：青山有限公司", True),
    ],
)
def test_kb_owner_and_body_must_agree(tags, content, skip):
    assert should_skip_kb_retrieval(tags=tags, content=content, bidder_name="青山有限公司") is skip


def test_cached_materials_do_not_leak_between_kb_and_tender():
    title = "法定代表人身份证正反面"
    material_kinds(title).clear()
    assert match._kind_hits(title) == {"id_legal"}
    assert query_slot_keys("法定代表人的身份证正反面") == {"id_legal"}
    assert material_kinds("委托代理人身份证复印件") == {"id_agent"}
    assert not material_kinds("法定代表人身份证明")
    assert material_kinds("【营业执照】不得用信用报告替代") == {"license"}
    assert match.normalize_material_title("（二）营业执照（副本）") == "营业执照"


def test_quote_uses_original_column_positions_and_first_price():
    sheet = sheet_from_rows(
        [
            ["项目名称：园区改造"],
            ["", "设备名称", "数量", "单价", "参考单价", "合价"],
            ["", "交换机", "2.5", "￥12.345", 900, ""],
            ["", "税率", "", "", "", "13%"],
        ]
    )
    assert sheet is not None
    assert sheet.source_projects == ("园区改造",)
    assert sheet.roles == ("name", "qty", "price", "price", "amount")
    assert sheet.tax_rate == Decimal("0.13")
    assert sheet.total_ex_tax == Decimal("30.88")
    assert sheet.total_inc_tax == Decimal("34.89")
    (line,) = sheet.lines
    assert (line.name, line.qty, line.unit_price, line.amount) == (
        "交换机",
        Decimal("2.5"),
        Decimal("12.35"),
        Decimal("30.88"),
    )
    assert parse_money("¥1,200.555元") == Decimal("1200.56")
    assert parse_money("=A2*B2") == 0
    assert tables.quote_role("成本单价") == "cost_price"
    assert tables.quote_role("投标单价") == "sell_price"


@pytest.mark.parametrize("suffix", [".csv", ".xlsx", ".docx"])
def test_uploaded_sheet_and_price_candidate_keep_source(tmp_path: Path, suffix: str):
    path = tmp_path / ("样表" + suffix)
    rows = [["序号", "名称", "数量", "单价"], ["3", "配线架", "2", "58"]]
    if suffix == ".csv":
        path.write_text("\n".join(",".join(row) for row in rows), encoding="utf-8-sig")
    elif suffix == ".xlsx":
        workbook = Workbook()
        for row in rows:
            workbook.active.append(row)
        workbook.save(path)
        workbook.close()
    else:
        doc = Document()
        table = doc.add_table(rows=2, cols=4)
        for i, row in enumerate(rows):
            for j, value in enumerate(row):
                table.cell(i, j).text = value
        doc.save(path)

    sheet = quote.parse_quote_path(path)
    assert isinstance(sheet, quote.QuoteSheet)
    assert sheet.total_inc_tax == Decimal("116")
    (candidate,) = quote_parser.parse(path)
    assert (candidate.name, candidate.qty, candidate.amount) == ("配线架", 2, 116)
    assert (candidate.source, candidate.status) == ("quote", "price-only")
    assert candidate.evidence == {"file": path.name, "loc": "row:3", "raw": "配线架"}


def test_merged_spec_keeps_both_lines_and_line_breaks(tmp_path: Path):
    path = tmp_path / "合并规格.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["名称", "规格", "数量", "单价"])
    sheet.append(["配线架", "24口\n机架式", 2, 58])
    sheet.append(["理线架", None, 1, 22])
    sheet.merge_cells("B2:B3")
    workbook.save(path)
    workbook.close()

    result = quote.load_quote_sheet(path)
    assert [(line.name, line.spec, line.amount) for line in result.lines] == [
        ("配线架", "24口\n机架式", 116),
        ("理线架", "24口\n机架式", 22),
    ]


def test_document_evidence_keeps_body_line_number(tmp_path: Path):
    path = tmp_path / "设备表.docx"
    doc = Document()
    doc.add_paragraph("设备表")
    doc.add_paragraph("调试设备 5 台")
    doc.save(path)

    (line,) = doc_parser.parse(path)
    assert (line.name, line.qty, line.unit, line.group_path) == ("调试设备", 5, "台", ["设备表"])
    assert line.evidence == {"file": "设备表.docx", "loc": "page:2", "raw": "调试设备 5 台"}
