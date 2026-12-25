"""普通与融合任务共用的版本文件。只处理文件，事务提交由 task_bridge 负责。"""

from __future__ import annotations

import json
import logging
import re
import shutil
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from api.services.bidgen import viewer
from api.services.bidgen.archive import flatten_entries
from api.services.bidgen.docx_reader import blocks_to_text, read_docx_blocks
from api.services.bidgen.preview import cached_pdf
from api.services.tenders.assets import tender_invitations_dir, tenders_output_dir
from common.errors import AppError, ErrorCode

logger = logging.getLogger(__name__)
_STORED = re.compile(r"[a-f0-9]{12}\.(docx|zip)")


def file_digest(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot_path(name: str) -> Path:
    if not isinstance(name, str) or not re.fullmatch(r"[a-f0-9]{32}\.bidgen\.json", name or ""):
        raise AppError(ErrorCode.VALIDATION, "新版任务快照路径无效", status_code=422)
    return tenders_output_dir() / name


def same_version(source: dict, result: dict) -> bool:
    """旧任务可以没有内容摘要，同时比较生成时间，避免把新一轮生成当作重复打开。"""
    return source.get("generatedAt") == result.get("generatedAt") and source.get(
        "contentDigest", ""
    ) == result.get("contentDigest", "")


def _valid_manifest(data: dict, source: dict) -> bool:
    """清单必须与登记版本和原始交付清单一致，不能让空列表绕过逐文件核验。"""
    if not isinstance(data, dict) or not isinstance(data.get("task"), dict):
        return False
    task = data["task"]
    result = task.get("result")
    if task.get("id") != source.get("taskId") or not isinstance(result, dict):
        return False
    if not same_version(source, result):
        return False
    expected, files = result.get("files"), data.get("files")
    if not isinstance(files, list) or not files or not isinstance(expected, list):
        return False
    if len(expected) != len(files):
        return False
    stored_names: set[str] = set()
    for item, original in zip(files, expected, strict=True):
        if not isinstance(item, dict) or not isinstance(original, dict):
            return False
        if (
            not item.get("name")
            or item["name"] != original.get("name")
            or item.get("key") != original.get("key")
        ):
            return False
        # 多张融合原表可以有相同卷别，但每份都必须有独立的物理副本。
        stored = item.get("stored")
        if not isinstance(stored, str) or not _STORED.fullmatch(stored) or stored in stored_names:
            return False
        stored_names.add(stored)
        if not re.fullmatch(r"[a-f0-9]{64}", str(item.get("sha256", ""))):
            return False
    return True


def read_manifest(source: dict) -> dict:
    path = _snapshot_path(source.get("snapshot", ""))
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AppError(
            ErrorCode.NOT_FOUND, "新版任务快照缺失，请回到编制页重新生成", status_code=404
        ) from exc
    if not _valid_manifest(data, source):
        raise AppError(
            ErrorCode.VALIDATION, "新版任务快照不匹配或清单不完整，请重新生成", status_code=422
        )
    return data


def stored_file(item: dict) -> Path:
    """仅接收 read_manifest 已校验过的清单项。"""
    path = tenders_output_dir() / item["stored"]
    if not path.is_file():
        raise AppError(ErrorCode.NOT_FOUND, "任务文件已丢失", status_code=404)
    return path


def version_file(source: dict, name: str, generated_at: str | None, digest: str, pdf: bool) -> Path:
    return _version_data(source, name, generated_at, digest, pdf)[0]


def preview_index(source, name, generated_at, digest):
    path, task, label = _version_data(source, name, generated_at, digest, True)
    return viewer.index(path, viewer.locations(task.get("fusionManifest") or {}, label))


def _version_data(source, name, generated_at, digest, pdf):
    if not same_version(source, {"generatedAt": generated_at, "contentDigest": digest}):
        raise AppError(ErrorCode.CONFLICT, "标书版本已更新，请重新打开任务", status_code=409)
    manifest = read_manifest(source)
    item = next((f for f in manifest["files"] if f["name"] == name), None)
    if not item or (pdf and (
        manifest["task"].get("mode") != "fusion"
        or not name.lower().endswith(".docx")
        or not item["stored"].endswith(".docx")
    )):
        raise AppError(ErrorCode.NOT_FOUND, "任务文件不存在", status_code=404)
    path = stored_file(item)
    if path.is_symlink():
        raise AppError(ErrorCode.VALIDATION, "任务文件路径异常", status_code=422)
    content = path.read_bytes() if pdf else None
    actual = sha256(content).hexdigest() if content is not None else file_digest(path)
    if actual != item["sha256"]:
        raise AppError(ErrorCode.VALIDATION, "任务文件已被修改，请重新生成", status_code=422)
    if content is None:
        return path, None, None
    version = source["snapshot"]
    preview = cached_pdf(path.parent / ".previews" / version, version, name, actual, content)
    return preview, manifest["task"], item.get("label")


def is_available(source: dict) -> bool:
    """重新打开任务时检查清单和文件存在性，确认及审批时再逐项计算摘要。"""
    try:
        for item in read_manifest(source)["files"]:
            stored_file(item)
    except AppError:
        return False
    return True


def _invitation_text(service, state) -> str:
    workspace = (service._folder(state["id"]) / "workspace").resolve()
    roles = {f["logicalPath"]: f["role"] for f in state["tender"].get("files", [])}
    entries = [service._entry_from_dict(item) for item in state.get("tree", [])]
    text = []
    for entry in flatten_entries(entries):
        if entry.is_word_lock_file or entry.suffix != ".docx":
            continue
        if roles.get(entry.logical_path) not in {"main", "invitation"}:
            continue
        path = (workspace / entry.storage_path).resolve()
        if not path.is_relative_to(workspace):
            raise ValueError("招标原件路径超出任务目录")
        text.append(blocks_to_text(read_docx_blocks(path)))
    if not text:
        # 兼容历史 PDF 任务：保留实际解析出的需求及评分细则，不补造原文。
        tender = state["tender"]
        text = [tender.get("project_name", "")]
        text += [f"{c.get('factor', '')}：{c.get('rule', '')}" for c in tender.get("criteria", [])]
        text += [json.dumps(tender.get("project_facts", {}), ensure_ascii=False)]
    return "\n\n".join(text)


def _remove(path: Path) -> None:
    """清理失败要保留日志，不能覆盖登记异常或把已提交的版本报告成失败。"""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("任务快照文件清理失败 path=%s", path, exc_info=True)


def _save_source(task_id: str, text: str, pending: ExitStack) -> str:
    """相同原文复用历史路径。原文变化时另存，事务失败也不会改动旧版质检依据。"""
    folder = tender_invitations_dir()
    text = text.strip()
    for identity in (task_id, f"{task_id}\0{text}"):
        stem = sha256(identity.encode()).hexdigest()[:16]
        path = folder / f"{stem}.txt"
        if path.exists():
            if path.read_text(encoding="utf-8") == text:
                return stem
            continue
        with path.open("x", encoding="utf-8") as stream:
            pending.callback(_remove, path)
            stream.write(text)
        return stem
    raise AppError(
        ErrorCode.VALIDATION, "任务质检原文与已存版本不匹配，请核对原件", status_code=422
    )


@dataclass(frozen=True)
class PreparedSnapshot:
    name: str
    files: list[dict]
    invitation_id: str


def prepare_snapshot(
    service, task: dict, staged: Path | None, pending: ExitStack
) -> PreparedSnapshot:
    """先登记新文件的回滚动作再写内容，复制或计算摘要中断也能清走半成品。"""
    folder = tenders_output_dir()
    copied = []
    for item in task["result"]["files"]:
        name = item["name"]
        if staged is None:
            original = service.output_file(task["id"], name)
        else:
            original = (staged / name).resolve()
            if original.parent != staged.resolve():
                raise AppError(ErrorCode.VALIDATION, "融合任务文件路径无效", status_code=422)
        stored = uuid4().hex[:12] + original.suffix.lower()
        if not _STORED.fullmatch(stored):
            raise AppError(ErrorCode.VALIDATION, f"不支持的任务文件：{name}", status_code=422)
        destination = folder / stored
        with original.open("rb") as src, destination.open("xb") as dest:
            pending.callback(_remove, destination)
            shutil.copyfileobj(src, dest, length=1024 * 1024)
        copied.append({**item, "stored": stored, "sha256": file_digest(destination)})

    snapshot_name = uuid4().hex + ".bidgen.json"
    path = _snapshot_path(snapshot_name)
    with path.open("x", encoding="utf-8") as stream:
        pending.callback(_remove, path)
        json.dump({"task": task, "files": copied}, stream, ensure_ascii=False)

    text = _invitation_text(service, service._load(task["id"]))
    return PreparedSnapshot(snapshot_name, copied, _save_source(task["id"], text, pending))


def discard_snapshot(source: dict) -> None:
    """只按对应版本的有效清单删除副本。无法核对归属时保留文件，避免误删其他版本。"""
    try:
        snapshot = read_manifest(source)
    except AppError:
        logger.warning("旧快照缺失或无效，跳过清理 task=%s", source.get("taskId"))
        return
    folder = tenders_output_dir()
    for item in snapshot["files"]:
        _remove(folder / item["stored"])
    cache = folder / ".previews" / source["snapshot"]
    if cache.is_dir() and not cache.is_symlink():
        for preview in cache.glob("*.pdf"):
            _remove(preview)
        try:
            cache.rmdir()
        except OSError:
            logger.warning("任务预览目录清理失败 path=%s", cache, exc_info=True)
    _remove(_snapshot_path(source["snapshot"]))
