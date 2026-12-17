"""复制函件和签字栏的排版。普通正文交给 body_render。"""

from __future__ import annotations

import re

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt

from api.services.tenders.body_render import (
    _ATTACH_LINE,
    _DATE_YMD,
    _collect_table_rows,
    _header_cells,
    _is_invite_attach_label,
    _paragraphs_from_body,
    _split_unit_caption,
    _try_write_pipe_table,
    _try_write_req_table,
    _write_simple_table,
    _write_unit_caption,
)
from api.services.tenders.chapter_render import _chapter_break, _run
from api.services.tenders.outline import (
    _ITEM_PREFIX,
    compact_title,
    letter_role,
    split_zhi_company_body,
)
from api.services.tenders.schema import BidBrief, DocumentFormat
from api.services.tenders.word_fields import (
    _LETTER_SIGN_RIGHT_KW,
    _insert_bottom_sign_spacer_before,
    _insert_min_sign_gap,
    _rewrite_date_line,
    _rewrite_labeled_underline,
    _underline_value,
    _ymd,
)

_SONG = "宋体"


_SIGN_LABEL = re.compile(
    r"^(投标人名称|供应商名称|投标人|供应商|承诺单位|投标单位|"
    r"法定代表人或授权代表|"
    r"法定代表人或其委托代理人|法定代表人或委托代理人|法定代表人|"
    r"委托代理人|授权代表|联系电话|联系人|项目联系人电话|项目联系人|"
    r"电话|传真|地址|住址|网址|邮箱|电子信箱|电子邮箱|邮政编码)"
    r"(?:[（(]([^)）]*)[)）])?[：:]*(.*)$"
)


_SIGN_TOKEN = re.compile(
    r"(投标人|供应商|法定代表人|授权代表|委托代理人|联系人|联系电话|电话|传真|"
    r"地址|网址|邮箱|电子信箱|邮政编码|日期|"
    r"（章）|\(章\)|签字|签名|盖章|公章)"
)


_SIGN_KW = dict(
    align=WD_ALIGN_PARAGRAPH.LEFT,
    left_indent_cm=0,
    right_indent_cm=0.4,
    line_spacing=1.5,
    space_before=8,
    space_after=4,
    nowrap=True,
    line_em=16,
)


_FIELD_FILL_KW = dict(
    align=WD_ALIGN_PARAGRAPH.LEFT,
    left_indent_cm=0,
    right_indent_cm=0.4,
    line_spacing=1.15,
    space_before=2,
    space_after=1,
    nowrap=True,
    line_em=10,
)


_SIGN_SUF = re.compile(r"^[（(](签字或盖章|签字|签名|盖章|盖单位公章|盖单位章|盖公章)[)）]\s*$")


_LETTER_CONTACT_FILL = re.compile(
    r"^(地址|住址|网址|电话|传真|邮政编码|邮编|项目联系人|电子信箱|电子邮箱|邮箱)"
)


_FORM_TITLE = re.compile(
    r"^[（(][一二三四五六七八九十0-9]+[)）]\s*.{0,20}"
    r"(?:投标函附录|响应函附录|投标函|响应函|承诺函|承诺书|响应书)$"
)


_RESP_TITLE = re.compile(r"^(?:[一二三四五六七八九十]+、\s*)?(?:合同条款)?响应书$")


_FIELD_HEADS = (
    "法定代表人或其委托代理人",
    "法定代表人或委托代理人",
    "措施项目费用合计",
    "\u4e13\u4e1a\u5de5\u7a0b\u6682\u4f30\u4ef7",
    "\u5b89\u5168\u751f\u4ea7\u63aa\u65bd\u8d39",
    "项目联系人电话",
    "缺陷责任期",
    "履约担保金额",
    "投标有效期",
    "项目经理",
    "注册证号",
    "专业等级",
    "投标总报价",
    "邮政编码",
    "电子信箱",
    "电子邮箱",
    "项目联系人",
    "投标范围",
    "项目名称",
    "\u6682\u5217\u91d1\u989d",
    "投标工期",
    "备注投标人",
    "工程质量",
    "\u589e\u503c\u7a0e",
    "投标人",
    "传真",
    "网址",
    "邮箱",
    "地址",
    "电话",
    "日期",
)


_FIELD_LINE = re.compile(
    r"^(?P<label>"
    r"项目名称|投标范围|\u5b89\u5168\u751f\u4ea7\u63aa\u65bd\u8d39(?:[（(]元[)）])?(?:大写)?|"
    r"\u6682\u5217\u91d1\u989d|\u4e13\u4e1a\u5de5\u7a0b\u6682\u4f30\u4ef7|"
    r"投标总报价|\u589e\u503c\u7a0e|措施项目费用合计|投标工期|工程质量|缺陷责任期|"
    r"履约担保金额|投标有效期|项目经理|注册证号|专业等级|"
    r"备注投标人|邮政编码|项目联系人电话|项目联系人|电子信箱|电子邮箱|"
    r"网址|传真|邮箱|大写|小写"
    r")\s*(?P<paren>[（(][^)）]*[)）])?[：:；;]?(?P<rest>.*)$"
)


_INLINE_FORMAT_HEAD = re.compile(
    r"第[一二三四五六七八九十0-9]+[章节部分][^。\n]{0,24}(?:投标文件格式|响应文件格式)"
)


def _write_copied_salute(doc: Document, block: str, *, plain: bool = False) -> None:
    n = compact_title(block)
    rest = n[1:].lstrip("：:") if n.startswith("致") else n
    rest = rest.strip("：: ")
    co, body = split_zhi_company_body(rest)
    if not body:
        co = re.sub(r"[＿_—\-－]+", "", rest)
        body = ""
    co = (co or "").strip("：: ")
    if plain:
        # 响应书：致行已填单位，不当填空下划线
        line = f"致：{co}" if co else "致："
        _form_para(doc, line, size=12, align="left", space_after=6, line_spacing=1.15)
        if body:
            _form_para(
                doc,
                body,
                size=12,
                align="justify",
                indent=True,
                space_after=2,
                line_spacing=1.08,
            )
        return
    para = doc.add_paragraph()
    _rewrite_labeled_underline(
        para,
        [("致：", co, "")],
        align=WD_ALIGN_PARAGRAPH.LEFT,
        left_indent_cm=0,
        right_indent_cm=0.4,
        line_spacing=1.08,
        space_before=2,
        space_after=6,
        nowrap=True,
        line_em=max(18, min(len(co) + 2, 28)),
    )
    if body:
        _form_para(
            doc,
            body,
            size=12,
            align="justify",
            indent=True,
            space_after=2,
            line_spacing=1.08,
        )


def _ymd_in(text: str) -> tuple[str, str, str] | None:
    m = _DATE_YMD.search(text or "")
    if not m:
        return None
    return m.group(1), m.group(2), m.group(3)


def _is_date_sign_line(text: str) -> bool:
    n = compact_title(text)
    if "日期" in n or re.fullmatch(r"年\s*月\s*日", (text or "").strip()):
        return True
    return bool(_DATE_YMD.search(text or "")) and len(n) <= 22


_APPENDIX_FIELD_MARKS = (
    "项目名称",
    "投标人",
    "投标范围",
    "投标内容",
    "投标总报价",
    "安全生产",
    "\u6682\u5217\u91d1\u989d",
    "\u4e13\u4e1a\u5de5\u7a0b\u6682\u4f30\u4ef7",
    "项目经理",
    "注册证号",
    "投标有效期",
    "缺陷责任期",
    "履约担保",
    "专业等级",
)


def _copied_sign_kw(label: str, suffix: str = "") -> dict:
    blob = f"{label}{suffix}"
    if any(k in label for k in _APPENDIX_FIELD_MARKS) and not any(
        k in blob for k in ("盖", "章", "签字", "签名")
    ):
        return _FIELD_FILL_KW
    # 落款统一右半页样式，避免「授权代表」等掉进左对齐突出来
    sign_labels = (
        "投标人",
        "供应商",
        "承诺单位",
        "投标单位",
        "法定代表人",
        "授权代表",
        "委托代理人",
        "日期",
        "联系人",
        "联系电话",
    )
    if any(k in label for k in sign_labels) or any(k in blob for k in ("盖", "章", "签字", "签名")):
        space = (
            16
            if any(k in label for k in ("投标人", "供应商", "承诺单位"))
            and any(k in blob for k in ("盖", "章"))
            else 1
        )
        return {**_LETTER_SIGN_RIGHT_KW, "space_before": space}
    return {**_LETTER_SIGN_RIGHT_KW, "space_before": 1}


def _is_letter_contact_filler(line: str) -> bool:
    n = compact_title(line)
    if n.startswith(("联系人", "联系电话")):
        return False
    if _LETTER_CONTACT_FILL.match(n):
        return True
    return n.startswith("项目联系人")


def _absorb_sign_suffix(lines: list[str], i: int, block: str) -> tuple[str, int]:
    if i + 1 >= len(lines):
        return block, 0
    nxt = (lines[i + 1] or "").strip()
    if not _SIGN_SUF.match(nxt):
        return block, 0
    if any(k in compact_title(block) for k in ("签字", "盖章")):
        return block, 1
    return f"{block.rstrip()}{nxt}", 1


def _letter_like_form(title: str) -> bool:
    n = compact_title(title or "")
    return any(k in n for k in ("投标函", "响应函"))


def _resp_like_form(title: str) -> bool:
    n = compact_title(title or "")
    return "响应书" in n or _RESP_TITLE.match(n) is not None


def _form_display_title(text: str) -> str:
    """正文标题去掉「二、」等序号，便于居中排。"""
    raw = (text or "").strip()
    peeled = _ITEM_PREFIX.sub("", raw).strip(" ：:、")
    return peeled or raw


def _keep_sign_line(para, *, date: bool = False) -> None:
    if not date:
        para.paragraph_format.keep_with_next = True


def _write_copied_sign_line(
    doc: Document, block: str, *, bid_date: str = "", keep_contact: bool = False
) -> None:
    raw = (block or "").strip()
    if _is_letter_contact_filler(raw) and not keep_contact:
        return
    n = compact_title(raw)
    # 按标书：地址/电话照原行写，不要拉成落款那种字间距。
    if keep_contact and _is_letter_contact_filler(raw):
        _form_para(doc, raw, size=12, align="left", space_after=2, line_spacing=1.15)
        return
    if _SIGN_SUF.match(n) or n in {"签字或盖章", "（签字或盖章）"}:
        return
    if _is_date_sign_line(raw) and keep_contact and "日期" not in n:
        ymd = _ymd_in(raw)
        if not ymd and (bid_date or "").strip():
            y, m, d = _ymd(bid_date)
            if y and any(ch.isdigit() for ch in y):
                ymd = (y, m, d)
        text = f"{ymd[0]}年{ymd[1]}月{ymd[2]}日" if ymd else raw
        _form_para(
            doc, text, size=12, align="right", space_before=6, space_after=2, line_spacing=1.15
        )
        return
    if _is_date_sign_line(raw):
        para = doc.add_paragraph()
        ymd = _ymd_in(raw)
        if not ymd and (bid_date or "").strip():
            y, m, d = _ymd(bid_date)
            if y and any(ch.isdigit() for ch in y):
                ymd = (y, m, d)
        if ymd:
            _rewrite_date_line(
                para,
                ymd[0],
                ymd[1],
                ymd[2],
                label="日期：" if "日期" in n else "",
                **_copied_sign_kw("日期："),
            )
            return
        _rewrite_labeled_underline(
            para,
            [("日期：", "", "")],
            **_copied_sign_kw("日期："),
        )
        return
    matched = _SIGN_LABEL.match(n)
    if not matched:
        field = _FIELD_LINE.match(n) or _FIELD_LINE.match(raw)
        if not field:
            _form_para(doc, block, size=12, align="left", space_after=2, line_spacing=1.15)
            return
        label = field.group("label")
        paren = field.group("paren") or ""
        rest = (field.group("rest") or "").strip("：: ")
        label = f"{label}{paren}："
        value = re.sub(r"[＿_—\-－]+", "", rest)
        para = doc.add_paragraph()
        _rewrite_labeled_underline(
            para,
            [(label, value, "")],
            **_copied_sign_kw(label),
        )
        _keep_sign_line(para)
        return
    label = matched.group(1) + "："
    rest = (matched.group(3) or "").lstrip("：:")
    suffix = f"（{matched.group(2)}）" if matched.group(2) else ""
    if not suffix:
        lead = re.match(r"^[（(]([^)）]*)[)）][：:]*(.*)$", rest)
        if lead:
            suffix = f"（{lead.group(1)}）"
            rest = lead.group(2) or ""
        else:
            suf_m = re.search(r"([（(][^)）]*[)）])\s*$", rest)
            suffix = suf_m.group(1) if suf_m else ""
            rest = rest[: suf_m.start()] if suf_m else rest
    else:
        suf_m = re.search(r"([（(][^)）]*[)）])\s*$", rest)
        if suf_m:
            rest = rest[: suf_m.start()]
    if "法定代表人" in label and not suffix:
        suffix = "（签字或盖章）"
    blob = f"{label}{suffix}{rest}"
    value = (
        ""
        if any(k in blob for k in ("签字", "签名", "手签"))
        else re.sub(r"[＿_—\-－\s：:]+", "", rest)
    )
    para = doc.add_paragraph()
    _rewrite_labeled_underline(
        para,
        [(label, value, suffix)],
        **_copied_sign_kw(label, suffix),
    )
    _keep_sign_line(para)


def _unglue_form_text(text: str) -> str:
    """把 OCR 粘在一起的标题、致函行、附录填空拆开。带 | 的是已经抽出的表格，别拆。"""
    lines = (text or "").splitlines()
    if not any("|" in ln for ln in lines):
        return _unglue_plain(text or "")
    out: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if not buf:
            return
        piece = _unglue_plain("\n".join(buf))
        if piece:
            out.append(piece)
        buf.clear()

    for ln in lines:
        if "|" in ln:
            flush()
            out.append(ln)
        else:
            buf.append(ln)
    flush()
    return "\n".join(out)


def _unglue_plain(text: str) -> str:
    s = text or ""
    s = re.sub(
        r"((?:[一二三四五六七八九十]+、)?(?:合同条款)?响应书|承诺书|承诺函)(?=致)",
        r"\1\n",
        s,
    )
    s = re.sub(
        r"([）)](?:投标函附录|响应函附录|投标函|响应函|承诺函))"
        r"(?=项目名称|投标人|法定代表人)",
        r"\1\n",
        s,
    )
    s = re.sub(
        r"([）)](?:签字或盖章|签字|盖章))(地址|电话|网址|邮箱|邮政编码)",
        r"\1\n\2",
        s,
    )
    s = re.sub(r"(电话[：:][^\n]{0,24}?)(传真)", r"\1\n\2", s)
    s = re.sub(r"(传真[：:][^\n]{0,24}?)(邮政编码)", r"\1\n\2", s)
    s = re.sub(r"(地址[：:][^\n]{0,80}?)(电话|网址)", r"\1\n\2", s)
    s = re.sub(r"(网址[：:][^\n]{0,80}?)(电话)", r"\1\n\2", s)
    heads = "|".join("(?<!联系)电话" if h == "电话" else h for h in _FIELD_HEADS)
    s = re.sub(
        rf"(?<![。；;\d])({heads})(?={heads}|[：:；;]|[（(]元[)）]|大写|小写|$)",
        r"\n\1",
        s,
    )
    s = re.sub(
        r"(投标范围|\u5b89\u5168\u751f\u4ea7\u63aa\u65bd\u8d39|\u6682\u5217\u91d1\u989d|\u4e13\u4e1a\u5de5\u7a0b\u6682\u4f30\u4ef7|投标总报价|\u589e\u503c\u7a0e|措施项目费用合计)"
        r"([（(]元[)）])?(大写)",
        r"\1\2\n\3",
        s,
    )
    s = re.sub(
        r"(\u5b89\u5168\u751f\u4ea7\u63aa\u65bd\u8d39)\s*\n\s*([（(]元[)）])\s*(大写)", r"\1\2\3", s
    )
    return s


def _absorb_date_follow(lines: list[str], i: int, block: str) -> tuple[str, int]:
    if "日期" not in compact_title(block) or _ymd_in(block):
        return block, 0
    if i + 1 >= len(lines):
        return block, 0
    nxt = lines[i + 1]
    if not _ymd_in(nxt) or "日期" in compact_title(nxt):
        return block, 0
    return f"{block.rstrip('：: ')}：{nxt.strip()}", 1


def _is_appendix_form_title(line: str) -> bool:
    n = compact_title(line or "")
    if not any(k in n for k in ("投标函附录", "响应函附录")):
        return False
    # 排除「投标函及投标函附录」这类条款夹带
    if any(k in n for k in ("及", "包括", "下列", "内容", "组成", "附具")):
        return False
    return len(n) <= 20


def _drop_orphan_sign_suffix(doc: Document, start: int) -> None:
    paras = list(doc.paragraphs[start:])
    i = 0
    while i < len(paras):
        raw = (paras[i].text or "").strip()
        n = compact_title(raw)
        orphan = bool(_SIGN_SUF.match(raw) or n in {"签字或盖章", "（签字或盖章）"})
        if orphan and i:
            prev = paras[i - 1]
            if "法定代表人" in compact_title(prev.text):
                if "签字或盖章" not in (prev.text or ""):
                    _rewrite_labeled_underline(
                        prev,
                        [("法定代表人或其委托代理人：", "", "（签字或盖章）")],
                        **{**_LETTER_SIGN_RIGHT_KW, "line_em": 6},
                    )
                paras[i]._element.getparent().remove(paras[i]._element)
                paras.pop(i)
                continue
        i += 1


def _para_has_bidder_seal(para) -> bool:
    n = compact_title(para.text or "")
    return ("投标人" in n or "供应商" in n) and any(
        k in n for k in ("盖单位", "盖章", "（章）", "(章)", "公章")
    )


def _find_appendix_heading(doc: Document, start: int):
    """只认附录页标题，不认正文里的「投标函及投标函附录」。"""
    for p in doc.paragraphs[start:]:
        raw = (p.text or "").strip()
        if _is_appendix_form_title(raw):
            return p
        n = compact_title(raw)
        # 独立标题行：短、以附录结尾，不是条款里的夹带
        if (
            "附录" in n
            and any(k in n for k in ("投标函", "响应函"))
            and len(n) <= 16
            and not any(k in n for k in ("及", "包括", "下列", "内容", "组成"))
        ):
            return p
    return None


def _ensure_letter_signoff(doc: Document, start: int, brief: BidBrief | None) -> None:
    """投标函页若无盖章落款则补上。邀请书 OCR 常把签字段粘在附录标题之后，切片后函页会空。"""
    if brief is None:
        return
    app = _find_appendix_heading(doc, start)
    letter_paras = []
    for p in doc.paragraphs[start:]:
        if app is not None and p._p is app._p:
            break
        letter_paras.append(p)
    if any(_para_has_bidder_seal(p) for p in letter_paras):
        return
    from api.services.tenders.modules import _letter_sign_block

    before = len(doc.paragraphs)
    _letter_sign_block(doc, brief)
    added = list(doc.paragraphs[before:])
    if app is not None and added:
        for p in added:
            app._p.addprevious(p._p)


def _glue_copied_signoff(doc: Document, start: int) -> None:
    """把落款钉在正文末段后面，避免投标人/法定代表人单独翻页。"""
    _drop_orphan_sign_suffix(doc, start)
    paras = list(doc.paragraphs[start:])
    chunks: list[list] = []
    cur: list = []
    for p in paras:
        n = compact_title(p.text)
        if (_FORM_TITLE.match(n) or _is_appendix_form_title(p.text or "")) and cur:
            chunks.append(cur)
            cur = [p]
        else:
            cur.append(p)
    if cur:
        chunks.append(cur)
    for chunk in chunks:
        idx = None
        for i, p in enumerate(chunk):
            if _para_has_bidder_seal(p):
                idx = i
                break
        if idx is None:
            continue
        first = chunk[idx]
        # 预留末段正文、空白封顶：大空白时不要 keep 正文，否则「有效期+空白+落款」整链翻页
        spacer = _insert_bottom_sign_spacer_before(
            first,
            sign_cm=3.2,
            reserve_cm=2.0,
            max_cm=3.2,
        )
        if spacer is None:
            _insert_min_sign_gap(first, height_cm=1.2)
            for p in chunk[max(0, idx - 2) : idx]:
                p.paragraph_format.keep_with_next = True
        for p in chunk[idx:-1]:
            p.paragraph_format.keep_with_next = True
            p.paragraph_format.keep_together = True


def _is_dup_date_line(block: str, *, wrote_date: bool) -> bool:
    if not wrote_date:
        return False
    raw = (block or "").strip()
    n = compact_title(raw)
    if _is_date_sign_line(raw):
        return True
    if _DATE_YMD.fullmatch(n) or _DATE_YMD.fullmatch(raw.replace(" ", "")):
        return True
    return bool(re.fullmatch(r"日期[：:]?\s*\d{4}年\d{1,2}月\d{1,2}日", n))


def _looks_like_works_appendix(text: str) -> bool:
    n = compact_title(text or "")
    return (
        "项目名称" in n
        and "投标总报价" in n
        and any(
            k in n
            for k in (
                "\u5b89\u5168\u751f\u4ea7\u63aa\u65bd\u8d39",
                "\u6682\u5217\u91d1\u989d",
                "投标工期",
                "缺陷责任期",
            )
        )
    )


_CLOSE_RANK = (
    "投标人",
    "供应商",
    "法定代表人",
    "地址",
    "住址",
    "网址",
    "电话",
    "传真",
    "邮政编码",
    "邮编",
    "项目联系人",
    "电子信箱",
    "电子邮箱",
    "邮箱",
)


def _close_rank(line: str) -> int | None:
    raw = (line or "").strip()
    n = compact_title(raw)
    if not raw or len(n) > 36 or raw.endswith(("。", "；", ";")):
        return None
    if _SIGN_SUF.match(raw) or n in {"签字或盖章", "（签字或盖章）"}:
        return 2
    if "日期" in n or re.fullmatch(r"[_\s＿]*年[_\s＿]*月[_\s＿]*日", raw):
        return 80
    for i, key in enumerate(_CLOSE_RANK):
        if n.startswith(key):
            return i
    return None


def _reorder_letter_close(lines: list[str]) -> list[str]:
    """PDF 抽文本常把电话、落款颠倒。落款按投标函原页顺序排回去。"""
    start = None
    for i, line in enumerate(lines):
        if _close_rank(line) is None:
            continue
        if all(_close_rank(x) is not None for x in lines[i:] if x.strip()):
            start = i
            break
    if start is None:
        return lines
    head = lines[:start]
    merged: list[str] = []
    for ln in lines[start:]:
        if not ln.strip():
            continue
        if _SIGN_SUF.match(ln.strip()) and merged and "法定代表人" in compact_title(merged[-1]):
            if "签字" not in compact_title(merged[-1]):
                merged[-1] = merged[-1].rstrip() + ln.strip()
            continue
        merged.append(ln)
    merged.sort(key=lambda ln: _close_rank(ln) if _close_rank(ln) is not None else 50)
    return head + merged


def _dx_pair(label: str, big: str, small: str) -> str:
    big_s = big or "________"
    small_s = small or "________"
    return f"{label}大写：{big_s}\n小写：{small_s}" if label else f"大写：{big_s}\n小写：{small_s}"


def _write_works_appendix_table(doc: Document, brief: BidBrief, facts=None) -> list[str]:
    """Fill the source appendix in place; create a minimal fallback only if absent."""
    warnings: list[str] = []

    def grams(value: str) -> set[str]:
        value = compact_title(value)
        return {value[i : i + 2] for i in range(max(0, len(value) - 1))}

    def similarity(left: str, right: str) -> float:
        a, b = grams(left), grams(right)
        return len(a & b) / max(1, len(a | b))

    def fact_pairs(value) -> list[tuple[str, str, str]]:
        result: list[tuple[str, str, str]] = []
        if isinstance(value, dict):
            for key, item in value.items():
                if isinstance(item, dict):
                    result.extend((str(key), str(v), str(src)) for v, src in item.items())
                elif item not in (None, ""):
                    result.append((str(key), str(item), "前附表"))
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    label = item.get("name") or item.get("field") or item.get("label")
                    val = item.get("value") or item.get("text")
                    src = item.get("source") or item.get("clause") or "前附表"
                    if label and val:
                        result.append((str(label), str(val), str(src)))
        return result

    candidates = fact_pairs(facts)
    attrs = {
        "projectName": getattr(brief, "projectName", ""),
        "bidderName": getattr(brief, "bidderName", ""),
        "bidContent": getattr(brief, "bidContent", ""),
        "quality": getattr(brief, "quality", ""),
        "deliveryDays": (
            f"{brief.deliveryDays}日历天" if getattr(brief, "deliveryDays", 0) else ""
        ),
        "bidValidityDays": (
            f"自投标截止之日起{brief.bidValidityDays}日历天"
            if getattr(brief, "bidValidityDays", 0)
            else ""
        ),
        "defectPeriod": getattr(brief, "defectPeriod", ""),
        "pmName": getattr(brief, "pmName", ""),
        "pmCertNo": getattr(brief, "pmCertNo", ""),
        "pmGrade": getattr(brief, "pmGrade", ""),
    }
    attr_aliases = {
        "projectName": ("项目",),
        "bidderName": ("投标人",),
        "bidContent": ("范围", "内容"),
        "quality": ("质量",),
        "deliveryDays": ("工期", "交货期"),
        "bidValidityDays": ("有效期",),
        "defectPeriod": ("缺陷责任期",),
        "pmName": ("项目经理", "设计负责人"),
        "pmCertNo": ("注册证号", "证书"),
        "pmGrade": ("专业等级", "级别"),
    }

    def row_label(row) -> str:
        return compact_title(row.cells[0].text if row.cells else "")

    tables = [table for table in doc.tables if any(row_label(row) for row in table.rows)]
    table = next(
        (
            candidate
            for candidate in tables
            if any(
                "附录" in compact_title(cell.text) for row in candidate.rows for cell in row.cells
            )
        ),
        None,
    )
    if table is None and tables:
        table = tables[0]
    if table is None:
        # Last resort: recover labels from the copied appendix text, then
        # create only the missing shell.  No business row list is invented.
        recovered: list[str] = []
        started = False
        for para in doc.paragraphs:
            text = (para.text or "").strip()
            compact = compact_title(text)
            if "附录" in compact:
                started = True
                continue
            if started and text and (text.startswith("第") or compact.startswith("投标函")):
                break
            if started and text and len(compact) <= 80:
                label = re.split(r"[：:]", text, maxsplit=1)[0].strip()
                if label and label not in recovered:
                    recovered.append(label)
        if not recovered:
            return warnings
        from api.services.tenders.word_fields import _write_cell

        table = doc.add_table(rows=len(recovered) + 1, cols=2)
        table.cell(0, 0).text = "行名"
        table.cell(0, 1).text = "约定内容"
        for index, label in enumerate(recovered, start=1):
            _write_cell(table.cell(index, 0), label, underline=False)

    header_text = "".join(cell.text for row in table.rows[:2] for cell in row.cells)
    destination = next(
        (i for i, cell in enumerate(table.rows[0].cells) if "约定内容" in compact_title(cell.text)),
        None,
    )
    if destination is None:
        destination = len(table.rows[0].cells) - 1

    def resolve(label: str) -> tuple[str, str]:
        if "联合体成员" in label:
            return "", ""
        if (
            "\u6743\u5229\u4e49\u52a1" in label
            or "\u5176\u4ed6\u5b9e\u8d28\u6027\u6761\u6b3e" in label
        ):
            chapter = next(
                (
                    re.match(r"(第[一二三四五六七八九十0-9]+章)", p.text.strip()).group(1)
                    for p in doc.paragraphs
                    if re.match(
                        r"第[一二三四五六七八九十0-9]+章\s*合同(?:条款|条件)", p.text.strip()
                    )
                ),
                "",
            )
            suffix = f"{chapter}" if chapter else ""
            return f"完全响应招标文件{suffix}合同条款及格式的约定，无偏离", "合同条款"
        if candidates:
            best = max(candidates, key=lambda item: similarity(label, item[0]))
            if similarity(label, best[0]) >= 0.7:
                return best[1], best[2]
        for attr, value in attrs.items():
            if value and any(alias in label for alias in attr_aliases.get(attr, ())):
                return str(value).strip(), f"brief.{attr}"
        return "", ""

    for row in table.rows[1:] if header_text else table.rows:
        label = row_label(row)
        if not label or destination >= len(row.cells):
            continue
        target = row.cells[destination]
        if target.text.strip():
            continue
        value, source = resolve(label)
        if not value:
            warnings.append(f"{label} 无依据，已留空")
            continue
        target.text = value
    return warnings


def _write_copied_form(
    doc: Document,
    text: str,
    fmt: DocumentFormat,
    *,
    bid_date: str = "",
    title: str = "",
    brief: BidBrief | None = None,
    keep_contact: bool = False,
) -> None:
    """按招标书空白稿的行角色还原标题、缩进和落款，而不是整页同一缩进。"""
    body = fmt.bodySizePt
    font = fmt.fontName
    letter = _letter_like_form(title)
    resp = (not letter) and _resp_like_form(title)
    body_after = 2 if letter else 6
    body_ls = 1.08 if letter else 1.15
    start = len(doc.paragraphs)
    lines = [_strip_inline_format_head(b) for b in _paragraphs_from_body(text)]
    glued = _unglue_form_text("\n".join(ln for ln in lines if ln))
    lines = [_strip_inline_format_head(ln) for ln in glued.splitlines() if ln.strip()]
    if letter and keep_contact and letter_role(title) != "appendix":
        lines = _reorder_letter_close(lines)
    i = 0
    wrote_date = False
    pending_signs: list[str] = []
    while i < len(lines):
        block = lines[i]
        if letter and _is_letter_contact_filler(block) and not keep_contact:
            i += 1
            continue
        if _SIGN_SUF.match((block or "").strip()):
            i += 1
            continue
        if _is_invite_attach_label(block):
            i += 1
            continue
        nxt = _try_write_pipe_table(doc, lines, i, fmt=fmt, title=title)
        if nxt is not None:
            i = nxt
            continue
        cells = _header_cells(block)
        if cells:
            rows, i = _collect_table_rows(lines, i + 1, len(cells))
            _write_simple_table(doc, cells, rows, font=font, title=title)
            continue
        role = _form_line_role(block)
        if role == "skip":
            i += 1
            continue
        nxt = _try_write_req_table(doc, lines, i)
        if nxt is not None:
            i = nxt
            continue
        if role == "attach":
            if _is_invite_attach_label(block):
                i += 1
                continue
            matched = _ATTACH_LINE.match(block.strip())
            label = (matched.group(1) if matched else block).strip()
            rest = (matched.group(2) if matched else "").strip()
            _form_para(doc, label, size=body, bold=False, align="left", space_after=2, font=font)
            if rest:
                _form_para(
                    doc,
                    _spaced_title(rest),
                    size=fmt.headingSizePt,
                    bold=True,
                    align="center",
                    space_before=8,
                    space_after=12,
                    font=font,
                )
            i += 1
            continue
        if role == "title":
            if letter and i > 0 and _is_appendix_form_title(block):
                _chapter_break(doc)
            title_text = _form_display_title(block) if resp else _spaced_title(block)
            _form_para(
                doc,
                title_text,
                size=fmt.headingSizePt,
                bold=True,
                align="center",
                space_before=6 if letter else 10,
                space_after=8 if letter else 14,
                font=font,
            )
            i += 1
            continue
        if role == "salute":
            _write_copied_salute(doc, block, plain=resp)
            i += 1
            continue
        if role == "sign_row":
            cols = _split_sign_columns(block) or [block]
            if resp:
                pending_signs.extend(cols)
            else:
                for col in cols:
                    if _is_dup_date_line(col, wrote_date=wrote_date):
                        continue
                    _write_copied_sign_line(doc, col, bid_date=bid_date, keep_contact=keep_contact)
                    if _is_date_sign_line(col):
                        wrote_date = True
            i += 1
            continue
        if role == "sign":
            merged, extra = _absorb_date_follow(lines, i, block)
            merged, skip_suf = _absorb_sign_suffix(lines, i + extra, merged)
            extra += skip_suf
            if resp:
                if not _is_dup_date_line(merged, wrote_date=wrote_date):
                    pending_signs.append(merged)
                    if _is_date_sign_line(merged):
                        wrote_date = True
            else:
                if _is_dup_date_line(merged, wrote_date=wrote_date):
                    i += 1 + extra
                    continue
                _write_copied_sign_line(doc, merged, bid_date=bid_date, keep_contact=keep_contact)
                if _is_date_sign_line(merged):
                    wrote_date = True
            i += 1 + extra
            continue
        # 已写过「日期：YYYY年…」后，裸日期当正文也会再叠一行
        if _is_dup_date_line(block, wrote_date=wrote_date):
            i += 1
            continue
        cap = _split_unit_caption(block)
        if cap:
            _write_unit_caption(doc, cap[0], cap[1], fmt)
            i += 1
            continue
        indent = block.startswith(("我方确认", "兹向", "兹")) or (
            resp and bool(re.match(r"^(根据贵方|供应商已|供应商应|若存在)", block))
        )
        if resp and any(k in block for k in ("全面", "无任何偏离", "标段编号")):
            _write_resp_body_para(
                doc,
                block,
                size=body,
                indent=indent,
                space_after=body_after,
                line_spacing=body_ls,
                font=font,
            )
        else:
            _form_para(
                doc,
                block,
                size=body,
                align="justify" if indent else "left",
                indent=indent,
                space_after=body_after,
                line_spacing=body_ls,
                font=font,
            )
        i += 1
    # 响应书：落款挪到正文后，再按投标函同款靠右下
    if resp and pending_signs:
        saw_date = False
        for block in pending_signs:
            if _is_date_sign_line(block):
                if saw_date:
                    continue
                saw_date = True
            _write_copied_sign_line(doc, block, bid_date=bid_date, keep_contact=keep_contact)
    if letter and letter_role(title) != "appendix":
        # 已有盖章行就不再套固定落款；原文没抽到落款时仍补一行。
        _ensure_letter_signoff(doc, start, brief)
    if letter or resp:
        _glue_copied_signoff(doc, start)


def _strip_inline_format_head(text: str) -> str:
    raw = (text or "").strip()
    if not raw:
        return ""
    stripped, n = _INLINE_FORMAT_HEAD.subn("", raw, count=1)
    if n == 0:
        return raw
    return stripped.strip(" ：:、;；") or raw


def _visible_text_len(doc: Document) -> int:
    n = sum(len((p.text or "").strip()) for p in doc.paragraphs)
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                n += len((cell.text or "").strip())
    return n


def _form_line_role(line: str) -> str:
    raw = (line or "").strip()
    if not raw or re.fullmatch(r"[-—–_＿]{6,}", raw):
        return "skip"
    n = compact_title(raw)
    if len(n) <= 40 and (n.endswith("投标文件") or "投标文件格式" in n or "响应文件格式" in n):
        return "skip"
    attach = _ATTACH_LINE.match(raw)
    if attach and len(n) <= 48:
        return "attach"
    compact = compact_title(raw)
    if _FORM_TITLE.match(compact) or _FORM_TITLE.match(raw.replace(" ", "")):
        return "title"
    if _RESP_TITLE.match(compact) or _RESP_TITLE.match(raw.replace(" ", "")):
        return "title"
    if re.match(
        r"^[一二三四五六七八九十]+、\s*.{0,20}(?:响应书|承诺书|承诺函)$",
        compact,
    ):
        return "title"
    if (
        "：" not in raw
        and ":" not in raw
        and 2 <= len(compact) <= 8
        and re.fullmatch(r"[\u4e00-\u9fff]+", compact)
        and (compact.endswith(("函", "书")) or compact in {"竞标书"})
    ):
        return "title"
    if _split_sign_columns(raw):
        return "sign_row"
    if compact.startswith("致") or (
        (raw.endswith("：") or raw.endswith(":"))
        and ("有限公司" in compact or compact.startswith("致"))
        and len(compact) <= 40
        and not compact.startswith(("投标承诺书", "承诺函", "投标函"))
    ):
        return "salute"
    # 落款后的格式须知（「供应商：参见第三章…」）是说明，不是填空
    if (
        compact.startswith(("供应商", "投标人")) or "供应商" in compact or "投标人" in compact
    ) and any(
        k in compact
        for k in (
            "参见",
            "第三章",
            "第四章",
            "格式",
            "提供",
            "询价采购",
            "招标文件",
            "采购文件",
            "有关格式",
        )
    ):
        return "body"
    sign_hit = _SIGN_TOKEN.search(compact) or _SIGN_TOKEN.search(raw)
    if sign_hit and (
        len(compact) <= 48
        or compact.startswith(("投标人", "供应商", "法定代表人", "日期", "委托代理人"))
    ):
        return "sign"
    if _FIELD_LINE.match(compact) or _FIELD_LINE.match(raw):
        return "sign"
    if _SIGN_LABEL.match(compact):
        return "sign"
    if re.search(r"年\S{0,6}月\S{0,6}日", compact) and len(compact) <= 28:
        return "sign"
    return "body"


def _spaced_title(text: str) -> str:
    compact = compact_title(text)
    if re.fullmatch(r"(?:\S\s)+\S", (text or "").strip()):
        return (text or "").strip()
    if (
        2 <= len(compact) <= 4
        and re.fullmatch(r"[\u4e00-\u9fff]+", compact)
        and compact.endswith(("函", "书"))
    ):
        return " ".join(compact)
    return (text or "").strip()


def _split_sign_columns(line: str) -> list[str] | None:
    parts = [p.strip() for p in re.split(r"\s{2,}", line or "") if p.strip()]
    if len(parts) < 2:
        return None
    hits = sum(1 for p in parts if _SIGN_TOKEN.search(p) or re.search(r"年\S{0,4}月", p))
    if hits < 2:
        return None
    if len(parts) == 2:
        return parts
    return ["  ".join(parts[:-1]), parts[-1]]


def _write_sign_columns(doc: Document, cols: list[str], fmt: DocumentFormat) -> None:
    table = doc.add_table(rows=1, cols=max(2, len(cols)))
    table.autofit = True
    _set_table_no_borders(table)
    row = table.rows[0]
    for i, text in enumerate(cols[: len(row.cells)]):
        cell = row.cells[i]
        cell.text = ""
        para = cell.paragraphs[0]
        para.alignment = WD_ALIGN_PARAGRAPH.LEFT
        pf = para.paragraph_format
        pf.space_before = Pt(0)
        pf.space_after = Pt(2)
        pf.line_spacing = 1.15
        _run(para, text, size=fmt.bodySizePt, bold=False, font=fmt.fontName)


def _set_table_no_borders(table) -> None:
    tbl = table._tbl
    tbl_pr = tbl.tblPr
    if tbl_pr is None:
        tbl_pr = OxmlElement("w:tblPr")
        tbl.insert(0, tbl_pr)
    for old in list(tbl_pr.findall(qn("w:tblBorders"))):
        tbl_pr.remove(old)
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), "nil")
        el.set(qn("w:sz"), "0")
        el.set(qn("w:space"), "0")
        el.set(qn("w:color"), "auto")
        borders.append(el)
    tbl_pr.append(borders)


def _form_para(
    doc: Document,
    text: str,
    *,
    size: float = 12,
    bold: bool = False,
    align: str = "left",
    indent: bool = False,
    space_before: float = 0,
    space_after: float = 6,
    line_spacing: float = 1.5,
    font: str = _SONG,
):
    para = doc.add_paragraph()
    if align == "center":
        para.alignment = WD_ALIGN_PARAGRAPH.CENTER
    elif align == "justify":
        para.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    elif align == "right":
        para.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    else:
        para.alignment = WD_ALIGN_PARAGRAPH.LEFT
    pf = para.paragraph_format
    pf.space_before = Pt(space_before)
    pf.space_after = Pt(space_after)
    pf.line_spacing = line_spacing
    if indent:
        pf.first_line_indent = Cm(0.74)
    _run(para, text, size=size, bold=bold, font=font)
    return para


_RESP_BOLD = ("无任何偏离",)


_LOT_BLANK = re.compile(r"标段编号[：:为]?\s*[＿_—\-－\u3000\s]*")


_CHOICE_BLANK = re.compile(r"承诺\s*[＿_—\-－\u3000\s]*([（(]全面/部分[)）])")


def _norm_resp_body(text: str) -> str:
    """去掉标段编号/承诺选项处的空隙，留给下划线占位。"""
    raw = text or ""
    raw = _LOT_BLANK.sub("标段编号为〓LOT〓", raw)
    raw = _CHOICE_BLANK.sub(r"承诺〓CHOICE〓\1", raw)
    # 两端对齐时普通空格会被拉开
    raw = re.sub(r"承诺\s+（全面/部分）", "承诺〓CHOICE〓（全面/部分）", raw)
    raw = re.sub(r"承诺\s+\(全面/部分\)", "承诺〓CHOICE〓(全面/部分)", raw)
    return raw


def _write_resp_body_para(
    doc: Document,
    text: str,
    *,
    size: float = 12,
    indent: bool = False,
    space_after: float = 6,
    line_spacing: float = 1.15,
    font: str = _SONG,
) -> None:
    """响应书正文：标段编号/选项空位画实线下划线，勿留可被两端对齐拉开的空白。"""
    para = doc.add_paragraph()
    para.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY if indent else WD_ALIGN_PARAGRAPH.LEFT
    pf = para.paragraph_format
    pf.space_before = Pt(0)
    pf.space_after = Pt(space_after)
    pf.line_spacing = line_spacing
    if indent:
        pf.first_line_indent = Cm(0.74)
    raw = _norm_resp_body(text)
    parts: list[tuple[str, bool]] = [(raw, False)]
    for word in _RESP_BOLD:
        nxt: list[tuple[str, bool]] = []
        for chunk, bold in parts:
            if bold or word not in chunk:
                nxt.append((chunk, bold))
                continue
            i = 0
            while True:
                j = chunk.find(word, i)
                if j < 0:
                    nxt.append((chunk[i:], False))
                    break
                if j > i:
                    nxt.append((chunk[i:j], False))
                nxt.append((word, True))
                i = j + len(word)
        parts = [(c, b) for c, b in nxt if c]
    for chunk, bold in parts:
        while chunk:
            m_lot = re.search(r"〓LOT〓", chunk)
            m_ch = re.search(r"〓CHOICE〓", chunk)
            hits = [m for m in (m_lot, m_ch) if m]
            if not hits:
                _run(para, chunk, size=size, bold=bold, font=font)
                break
            m = min(hits, key=lambda x: x.start())
            head = chunk[: m.start()]
            if head:
                _run(para, head, size=size, bold=bold, font=font)
            if m.group(0) == "〓LOT〓":
                _underline_value(para, "", 10)
            else:
                _underline_value(para, "", 4)
            chunk = chunk[m.end() :]
