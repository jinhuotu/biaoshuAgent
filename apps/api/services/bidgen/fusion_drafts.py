"""Internal review copies, never stored in an approval snapshot or official output folder."""
from datetime import UTC, datetime
import hashlib
import json
import re
from uuid import uuid4

from docx import Document
from docx.shared import Pt, RGBColor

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


def publish(folder, stage, files, manifest):
    version = uuid4().hex
    directory = folder / "internal-drafts"
    directory.mkdir(exist_ok=True)
    pending = stage / "review"
    pending.mkdir()
    items = []
    for index, item in enumerate(files, 1):
        doc = Document(stage / item["name"])
        banner = doc.add_paragraph()
        run = banner.add_run("内部预览草稿 · 未经确认 · 禁止投标")
        run.bold = True
        run.font.size = Pt(14)
        run.font.color.rgb = RGBColor.from_string("B42318")
        doc.element.body.insert(0, banner._p)
        name = f"内部草稿-{index}-{version[:10]}.docx"
        file = pending / name
        doc.save(file)
        items.append(dict(name=name, label=item["label"], size=file.stat().st_size,
                          sha256=hashlib.sha256(file.read_bytes()).hexdigest()))
    result = dict(version=version, generatedAt=datetime.now(UTC).isoformat(), files=items,
                  unresolved=len(manifest["issues"]))
    payload = json.dumps(result, ensure_ascii=False)
    (pending / "index.json").write_text(payload, encoding="utf8")
    pending.rename(directory / version)
    pointer = stage / "latest.json"
    pointer.write_text(payload, encoding="utf8")
    pointer.replace(directory / "latest.json")
    return result


def latest(folder):
    pointer = folder / "internal-drafts" / "latest.json"
    return json.loads(pointer.read_text("utf8")) if pointer.is_file() else None


def read_file(folder, version, name):
    if not re.fullmatch("[a-f0-9]{32}", version):
        raise TaskNotFound(version)
    directory = folder / "internal-drafts" / version
    index = directory / "index.json"
    if not index.is_file():
        raise TaskNotFound(version)
    item = next((f for f in json.loads(index.read_text("utf8"))["files"] if f["name"] == name), None)
    if not item:
        raise TaskNotFound(name)
    path = directory / name
    if not path.is_file() or path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
        raise TaskNotFound(name)
    return path
