"""Task drawings and eligible proof candidates. Suggestions require explicit binding."""
import hashlib
from io import BytesIO
from uuid import uuid4

from PIL import Image

from .profile import CERT_CATEGORIES, IMAGE_SUFFIXES

DRAWINGS = ("网络计划图", "施工总平面图")


def store_drawing(folder, kind, data):
    if kind not in DRAWINGS:
        raise ValueError("请选择网络计划图或施工总平面图")
    try:
        with Image.open(BytesIO(data)) as im:
            if im.format not in ("PNG", "JPEG") or im.width * im.height > 40_000_000:
                raise ValueError("请上传不超过 4000 万像素的 PNG 或 JPEG 图纸")
            suffix = ".png" if im.format == "PNG" else ".jpg"
            im.verify()
        with Image.open(BytesIO(data)) as im:
            im.load()
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("图纸无法读取，请重新导出 PNG 或 JPEG") from exc
    directory = folder / "drawings" / kind
    directory.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(data).hexdigest() + suffix
    temp = directory / (uuid4().hex + ".tmp")
    try:
        temp.write_bytes(data)
        temp.replace(directory / name)
    finally:
        temp.unlink(missing_ok=True)
    return "drawing-" + name


def resolve_proofs(service, folder, form, certs, body, dates_valid, batch, anchors, report):
    for title in form.anchors:
        key = form.source + "\n" + title
        target = "proof:" + key
        required = form.positions[title][1]
        # A single instruction may request both drawings. Use the slot label, never the shared sentence.
        slot = title.partition(" · ")[2].partition(" · ")[0]
        drawing = slot if required == "other" and slot in DRAWINGS else ""
        label = drawing or CERT_CATEGORIES.get(required, ("按资料名称匹配",))[0]
        group = "施工图纸" if drawing else "证明材料"
        options = []
        paths = {}
        for cert in certs:
            category = CERT_CATEGORIES.get(cert["category"], ("",))[0]
            if required and cert["category"] != required:
                continue
            if drawing and drawing not in cert["name"] + cert["fileName"]:
                continue
            if not required and not any(n and n in title for n in (cert["name"], category)):
                continue
            path = service.profiles.file_path(cert)
            reason = ""
            if not path or path.suffix.lower() not in IMAGE_SUFFIXES or not path.is_file():
                reason = "缺少可读取的证件图片"
            elif not dates_valid and (cert["validFrom"] or not cert["perpetual"]):
                reason = "请先确认签署日期和截止时间，再核验证件有效期"
            elif not cert["perpetual"] and not cert["validTo"]:
                reason = "有效期未核实"
            elif dates_valid and ((cert["validFrom"] and cert["validFrom"] > body.signDate) or
                                  (not cert["perpetual"] and cert["validTo"] < body.deadline[:10])):
                reason = "有效期未覆盖签署日至截止日"
            options.append(dict(id=cert["id"], name=cert["name"], fileName=cert["fileName"],
                                origin=cert.get("librarySource", ""), reason=reason))
            if not reason:
                paths[cert["id"]] = path
        if drawing:
            directory = folder / "drawings" / drawing
            for path in sorted(directory.glob("*")):
                if path.is_symlink() or path.suffix not in (".png", ".jpg") or not path.is_file():
                    continue
                ident = "drawing-" + path.name
                paths[ident] = path
                options.append(dict(id=ident, name=drawing, fileName=path.name[:10] + path.suffix,
                                    origin="本任务上传", reason=""))
        suggested = next(iter(paths)) if len(paths) == 1 and (required != "other" or drawing) else ""
        anchors.append(dict(key=key, source=form.source, title=title, category=label,
                            drawing=drawing, options=options, suggested=suggested))
        identifiers = [body.bindings.get(key), *body.additionalProofs.get(key, [])]
        if len(identifiers) > 60 or len(set(identifiers)) != len(identifiers):
            report(form.source, f"「{title}」请检查重复或超量附件", group, target, "confirm")
            continue
        for ident in identifiers:
            if ident not in paths:
                reason = next((o["reason"] for o in options if o["id"] == ident), "")
                if not reason:
                    if paths:
                        reason = "已找到候选，请核实后绑定"
                    elif drawing:
                        reason = "请上传本项目图纸并核实，支持 PNG、JPEG"
                    elif options:
                        reason = "已找到资料，请核对图片及有效期后绑定"
                    else:
                        reason = f"请在企业资料中上传「{label}」图片并绑定"
                report(form.source, f"「{title}」{reason}", group, target, "confirm" if paths else "required")
                break
        else:
            batch.evidence.setdefault(form.source, {})[title] = [
                (paths[i], hashlib.sha256(paths[i].read_bytes()).hexdigest()) for i in identifiers
            ]
