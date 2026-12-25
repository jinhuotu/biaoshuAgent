"""Internal review copies, never stored in an approval snapshot or official output folder."""
from datetime import UTC, datetime
import hashlib
import json
import re
from uuid import uuid4

from docx import Document
from docx.oxml import parse_xml
from docx.shared import Pt

from . import viewer
from .preview import cached_pdf
from .service import TaskNotFound


def prepare_preview(batch, manifest):
    if not manifest["canDraft"] or not batch.forms:
        reasons = [x["message"] for x in manifest["checks"] if x["severity"] == "block"]
        raise ValueError("\n".join(reasons) or "没有可安全预览的本包原件")
    for form in batch.forms:
        form.preview = True
        for plan in form.plans:
            for field in plan["fields"]:
                if field.get("errors"):
                    field["value"] = ""
        for section in form.sections:
            start = (section.get("bodyBlock") or 0) - form.layout.get("firstBlock", 1) + 1
            if start in form.inactive or section["applicability"] == "excluded" or section["mode"] != "draft":
                continue
            for target in section.get("targets", []):
                key = target["id"]
                if key in manifest["drafts"]:
                    form.responses.setdefault(key, manifest["drafts"][key])


def _mark_headers(doc):
    seen = set()
    for section in doc.sections:
        headers = [section.header]
        if section.different_first_page_header_footer:
            headers.append(section.first_page_header)
        if doc.settings.odd_and_even_pages_header_footer:
            headers.append(section.even_page_header)
        for header in headers:
            # 不同节可能继承同一个页眉，只在原段落附加一次浮动文字框。
            if header.part in seen:
                continue
            seen.add(header.part)
            paragraphs = header.paragraphs
            anchor = paragraphs[0] if paragraphs else header.add_paragraph()
            if not len(anchor._p):
                anchor.paragraph_format.line_spacing = Pt(1)
            anchor.add_run()._r.append(parse_xml(f"""
                <w:pict xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                        xmlns:v="urn:schemas-microsoft-com:vml"
                        xmlns:w10="urn:schemas-microsoft-com:office:word">
                  <v:rect id="DraftNotice{len(seen)}" filled="f" stroked="f"
                    style="position:absolute;margin-top:7pt;width:270pt;height:20pt;
                           z-index:251659264;mso-position-horizontal:center;
                           mso-position-horizontal-relative:page;mso-position-vertical-relative:page">
                    <v:textbox inset="0,0,0,0"><w:txbxContent><w:p>
                      <w:pPr>
                        <w:spacing w:before="0" w:after="0" w:line="360" w:lineRule="exact"/>
                        <w:jc w:val="center"/>
                      </w:pPr>
                      <w:r><w:rPr>
                        <w:rFonts w:eastAsia="宋体"/><w:b/>
                        <w:color w:val="B42318"/><w:sz w:val="24"/>
                      </w:rPr><w:t>内部预览草稿 · 未经确认 · 禁止投标</w:t></w:r>
                    </w:p></w:txbxContent></v:textbox>
                    <w10:wrap type="none" anchorx="page" anchory="page"/>
                  </v:rect>
                </w:pict>"""))


def publish(folder, stage, files, manifest):
    version = uuid4().hex
    directory = folder / "internal-drafts"
    directory.mkdir(exist_ok=True)
    pending = stage / "review"
    pending.mkdir()
    items = []
    for index, item in enumerate(files, 1):
        doc = Document(stage / item["name"])
        _mark_headers(doc)
        name = f"内部草稿-{index}-{version[:10]}.docx"
        file = pending / name
        doc.save(file)
        items.append(dict(name=name, label=item["label"], size=file.stat().st_size,
                          sha256=hashlib.sha256(file.read_bytes()).hexdigest()))
    result = dict(version=version, generatedAt=datetime.now(UTC).isoformat(), files=items,
                  unresolved=len(manifest["issues"]))
    payload = json.dumps(result, ensure_ascii=False)
    locations = {i["name"]: viewer.locations(manifest, i["label"]) for i in items}
    private = json.dumps(dict(result, locations=locations), ensure_ascii=False)
    (pending / "index.json").write_text(private, encoding="utf8")
    pending.rename(directory / version)
    pointer = stage / "latest.json"
    pointer.write_text(payload, encoding="utf8")
    pointer.replace(directory / "latest.json")
    return result


def latest(folder):
    pointer = folder / "internal-drafts" / "latest.json"
    return json.loads(pointer.read_text("utf8")) if pointer.is_file() else None


def _verified_file(folder, version, name):
    if not re.fullmatch("[a-f0-9]{32}", version):
        raise TaskNotFound(version)
    directory = folder / "internal-drafts" / version
    index = directory / "index.json"
    if not index.is_file():
        raise TaskNotFound(version)
    data = json.loads(index.read_text("utf8"))
    item = next((f for f in data["files"] if f["name"] == name), None)
    if not item:
        raise TaskNotFound(name)
    path = directory / name
    if not path.is_file() or path.is_symlink():
        raise TaskNotFound(name)
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != item["sha256"]:
        raise TaskNotFound(name)
    return path, content, item["sha256"], data.get("locations", {}).get(name)


def read_file(folder, version, name):
    return _verified_file(folder, version, name)[0]


def preview_pdf(folder, version, name):
    path, content, digest, _ = _verified_file(folder, version, name)
    return cached_pdf(folder / "internal-drafts" / ".previews", version, path.name, digest, content)


def preview_index(folder, version, name):
    path, content, digest, hints = _verified_file(folder, version, name)
    pdf = cached_pdf(folder / "internal-drafts" / ".previews", version, path.name, digest, content)
    return viewer.index(pdf, hints)
