"""将 Word 目录、须知清单与同一份原件的物理正文位置对齐。"""
from __future__ import annotations

import hashlib
import re

from docx import Document
from docx.oxml.ns import qn

from api.services.bidgen.integrated_parser import _compact, _TECHNICAL_TITLE
from api.services.bidgen.tender_parser import FormatItem
from api.services.bidgen.original_template.manifest import discover
from api.services.tenders.word_structure import numbering_labels

_PREFIX = re.compile(r"^((?:第?[一二三四五六七八九十百\d]+[、．.]|[（(][一二三四五六七八九十百\d]+[）)]))\s*")
_OPTIONAL = re.compile(r"如有|如需|适用时|若有|若采用|如适用")
_DRAFT = re.compile(r"(?:格式|内容)自拟|自拟格式|自行编制|参考以下要点编制|自行拟定")
_ALIAS = {"施工组织格式": "施工组织设计", "已标价的工程量清单": "已标价工程量清单"}


def key(text):
    text = _PREFIX.sub("", _compact(text)).rstrip("；;。")
    text = re.sub(r"[（(](?:如有|如需|若有|适用时|格式自拟)[）)]", "", text)
    return _ALIAS.get(text, text)


def _instructions(blocks):
    listed = {}
    bond = ""
    active = False
    for index, block in enumerate(blocks, 1):
        for row in block.rows:
            if len(row) >= 3 and _compact(row[1]) == "投标保证金" and re.search(r"[☑√✓]不要求", _compact(row[2])):
                bond = f"须知 {row[0]} · {row[2][:60]}"
        text = _compact(block.text)
        if re.search(r"投标文件应包括(?:下列|以下)内容[:：]?$", text):
            active = True
        elif active and text and len(text) < 60:
            for name in key(text).split("或"):
                listed[name] = dict(text=block.text, block=index)
            active = not text.endswith("。")
        elif active:
            active = False
    return listed, bond


def _title(p, labels):
    text = p.text.strip()
    prefix = _PREFIX.match(text)
    if prefix:
        label = prefix[1]
        return text[prefix.end():], label, 2 if label.startswith(("(", "（")) else 1
    label, level = labels.get(p._p, ("", 1))
    return text, label, level


def _directory(paragraphs, labels, listed):
    toc = next((i for i, p in enumerate(paragraphs[:40]) if _compact(p.text) in {"目录", "投标文件目录"}), None)
    rows = []
    if toc is not None:
        for i in range(toc+1, len(paragraphs)):
            p = paragraphs[i]
            title, label, level = _title(p, labels)
            title = re.sub(r"(?:\t|…{2,}|\.{3,})\s*\d+$", "", title)
            if any(key(title) == key(row[0]) for row in rows) or len(title) > 80 or title.endswith(("。", "：")):
                return rows, i
            rows.append((title, label, level))
        return rows, len(paragraphs)
    # 无目录时核对须知、标题样式和常见原表名，排除普通编号条款。
    for p in paragraphs:
        title, label, level = _title(p, labels)
        if len(title) > 65 or title.endswith(("；", "。", "：")):
            continue
        heading = re.match(r"^(?:heading|标题)\s*(\d+)", p.style.name, re.I)
        form_name = re.fullmatch(r"投标函(?:及投标函附录)?|施工组织设计|授权委托书|投标保证金|法定代表人身份证明|"
                                 r"资格审查资料|项目管理机构|其他资料|.{1,24}(?:表|方案|承诺书)", key(title))
        if key(title) in listed or heading or form_name:
            rows.append((title, label, level))
    return rows, 0


def parse_original_directory(path, source, blocks, info):
    doc = Document(path)
    checksum = hashlib.sha256(path.read_bytes()).hexdigest() if hasattr(path, 'read_bytes') else ''
    chapters = discover(doc)
    listed, bond = _instructions(blocks)
    results = []
    for span in chapters:
        items = _map_chapter(doc, span, source, checksum, listed, bond, info)
        for item in items:
            item.details.update(chapterStart=span.start, chapterEnd=span.end,
                                templateSource=span.source(source, len(chapters)))
        results.extend(items)
    if chapters:
        _check_list(results, listed, blocks, source, info, bond)
    return results


def _map_chapter(doc, span, source, checksum, listed, bond, info):
    nodes = list(doc.element.body)
    chapter = span.title
    region = set(nodes[span.start+1:span.end])
    boundary = nodes[span.end] if span.end < len(nodes) else None
    paragraphs = [p for p in doc.paragraphs if p._p in region and p.text.strip()]
    if not paragraphs:
        return []
    labels = numbering_labels(doc, [p._p for p in paragraphs])
    toc, start = _directory(paragraphs, labels, listed)
    if not toc:
        return []
    positions = {node: i for i, node in enumerate(doc.element.body, 1)}
    locations = []
    cursor = start
    for title, _, _ in toc:
        pos = next((i for i in range(cursor, len(paragraphs))
                    if key(paragraphs[i].text) == key(title)
                    and not paragraphs[i].text.strip().endswith(("；", "。"))), None)
        locations.append(pos)
        if pos is not None:
            cursor = pos + 1
    results = []
    root = child = 0
    parent_notice = None
    nodes = list(doc.element.body)
    for index, (title, number, level) in enumerate(toc):
        if level == 1 or not root:
            root += 1
            child = 0
            parent_notice = listed.get(key(title))
        else:
            child += 1
        notice = listed.get(key(title)) or parent_notice
        pos = locations[index]
        stop = next((i for i in locations[index+1:] if i is not None), len(paragraphs))
        section = paragraphs[pos:stop] if pos is not None else []
        heading = section[0].text.strip() if section else ""
        evidence = next((p.text.strip() for p in section[:6] if _DRAFT.search(_compact(p.text))
                         and not re.search(r"不得|严禁|不允许|禁止|不可", _compact(p.text))), "")
        conditional = bool(_OPTIONAL.search(title + heading) or "拟分包" in title
                           or notice and ("或" in notice["text"] or _OPTIONAL.search(notice["text"])))
        excluded = key(title) == "投标保证金" and bool(bond)
        technical = bool(_TECHNICAL_TITLE.search(title) or "施工组织" in title)
        if level > 1 and results and results[-1].volume == "技术文件":
            technical = True
        mode = "draft" if evidence else "original"
        details = dict(sourcePath=source, sourceHash=checksum, chapter=chapter, originalNumber=number,
                       bodyTitle=heading, bodyBlock=positions[section[0]._p] if section else None,
                       notice=notice, basis=bond if excluded else evidence, mode=mode,
                       applicability="excluded" if excluded else "conditional" if conditional else "required")
        if section:
            start_node = positions[section[0]._p]
            end_node = positions[paragraphs[stop]._p] if stop < len(paragraphs) else positions.get(boundary, len(nodes)+1)
            details["hasTable"] = any(next(el.iter(qn("w:tbl")), None) is not None
                                      for el in nodes[start_node-1:end_node-1])
            details["preview"] = [p.text.strip()[:180] for p in section[1:4]]
            details["attachments"] = [p.text.strip() for p in section if re.match(r"^附表[一二三四五六七八九十\d]+[：:]",p.text.strip())]
        if technical and evidence:
            details["targets"] = _response_targets(section, source, info.criteria, evidence)
        results.append(FormatItem(str(root) if not child else f"{root}.{child}", title,
                                  "技术文件" if technical else "商务文件", level,
                                  not conditional and not excluded, bool(section and not evidence),
                                  not_applicable=excluded, details=details))
    return results


def _check_list(results, listed, blocks, source, info, bond):
    found = {key(x.title) for x in results}
    for name, notice in listed.items():
        if name in found or ("联合体协议" in name and any(
                re.search(r"(?:☑|√|✓|本次招标)不接受联合体投标", _compact(b.text)) for b in blocks)):
            continue
        if "或" in notice["text"] and any(key(n) in found for n in key(notice["text"]).split("或")):
            continue
        info.warnings.append(f"{source}：须知列明「{name}」，格式目录缺少对应条目，请核对原表及适用条件")
        if not _OPTIONAL.search(notice["text"]) and "或" not in notice["text"] and not (
                name == "投标保证金" and bond):
            info.format_gaps.append(dict(source=source, title=name, block=notice["block"]))
    return results


def _response_targets(section, source, criteria, evidence):
    targets = []
    for criterion in criteria:
        if criterion.volume != "technical" or criterion.source_path != source:
            continue
        labels = [p.text.strip() for p in section[1:] if key(p.text) == key(criterion.factor)]
        # A free-form instruction can host the whole outline. Listed points have their own anchors.
        free_form = re.search(r"格式自拟|自拟格式|自行编制|自行拟定", _compact(evidence))
        anchor = labels[0] if len(labels) == 1 else ""
        if not labels and free_form:
            anchor = evidence
        targets.append(dict(id=criterion.criterion_id, factor=criterion.factor, rule=criterion.rule,
                            anchor=anchor, addTitle=anchor == evidence))
    return targets
