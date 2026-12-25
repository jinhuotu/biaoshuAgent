"""Index and extract pages of a previously verified native PDF."""

import re
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from threading import Lock

import fitz

from common.errors import AppError, ErrorCode

_LOCK = Lock()
_HEADING = re.compile(
    r"^(?:第[一二三四五六七八九十百零〇\d]+[章篇部分节卷]|[一二三四五六七八九十]+、)"
)
_BASIC = {
    "price": ("投标总价", "投标报价"),
    "projectName": ("项目名称",),
    "signDate": ("签署日期", "投标日期"),
    "deadline": ("投标截止时间",),
    "tenderNo": ("招标编号",),
    "tenderer": ("招标人",),
    "packageNo": ("包号",),
    "lotCodes": ("分标编号",),
}


def locations(manifest, label):
    if "checks" not in manifest:
        return None
    targets = {}
    for grid in manifest.get("forms", []):
        source = grid["source"]
        targets["grid:" + grid["key"]] = (source, grid["title"])
        for field in grid["fields"]:
            targets["field:" + field["key"]] = (source, field["label"])
    for key, prefix in (("anchors", "proof:"), ("conditions", "condition:")):
        for item in manifest.get(key, []):
            targets[prefix + item["key"]] = (item["source"], item["title"])

    sources = [item["source"] for item in manifest.get("templates", [])]
    result = []
    for check in manifest["checks"]:
        target, message = check["target"], check["message"]
        terms = _BASIC.get(target, ())
        if target in targets:
            source, title = targets[target]
            if source != label:
                continue
            terms = (title,)
        else:
            if any(src != label and f" · {src}：" in message for src in sources):
                continue
            if target.startswith("response:") or target == "profile":
                terms = re.findall("「([^」]+)」", message)
        result.append((target, message, check["severity"], terms))
    return result


@contextmanager
def _locked_pdf():
    # PyMuPDF does not support concurrent use from the request thread pool.
    with _LOCK:
        try:
            yield
        except (OSError, RuntimeError, ValueError, fitz.FileDataError) as exc:
            raise AppError(
                ErrorCode.INTERNAL, "PDF 读取失败，请重试或使用快速预览", status_code=503
            ) from exc


def _key(path: Path):
    stat = path.stat()
    return path, stat.st_mtime_ns, stat.st_size


def index(path, checks):
    hints = None if checks is None else tuple((t, m, s, tuple(terms)) for t, m, s, terms in checks)
    with _locked_pdf():
        return _index(_key(path), hints)


@lru_cache(maxsize=16)
def _index(key, hints):
    with fitz.open(key[0]) as doc:
        outline = [
            dict(level=level, title=title, page=n)
            for level, title, n in doc.get_toc()
            if 1 <= n <= len(doc)
        ]
        terms = {
            re.sub(r"\s+", "", term) for *_, words in hints or () for term in words if term.strip()
        }
        hits = {}
        bookmarks = bool(outline)
        if not bookmarks or terms:
            for n, page in enumerate(doc, 1):
                text = page.get_text()
                compact = re.sub(r"\s+", "", text)
                for term in terms:
                    if term in compact:
                        hits[term] = None if term in hits else n
                if not bookmarks:
                    for line in text.splitlines():
                        title = line.strip()
                        if len(title) <= 72 and _HEADING.match(re.sub(r"\s+", "", title)):
                            level = 2 if "节" in title[:8] else 1
                            outline.append(dict(title=title, level=level, page=n))
        issues = []
        for target, message, severity, words in hints or ():
            matches = {hits[t] for word in words if (t := re.sub(r"\s+", "", word)) in hits}
            issues.append(
                dict(
                    target=target,
                    message=message,
                    severity=severity,
                    page=matches.pop() if len(matches) == 1 else None,
                )
            )
        return dict(
            pageCount=len(doc), outline=outline, issues=issues, issuesAvailable=hints is not None
        )


def extract(path, page, size):
    with _locked_pdf():
        key = _key(path)
        if size == "thumb":
            return _thumbnail(key, page)
        with fitz.open(path) as doc, fitz.open() as single:
            if not 1 <= page <= len(doc):
                raise AppError(ErrorCode.NOT_FOUND, "预览页不存在", status_code=404)
            single.insert_pdf(doc, from_page=page - 1, to_page=page - 1, links=False, annots=True)
            # insert_pdf 不保留 Word 的透明组，不能把原文档的间接引用移到新文件。
            xref = doc[page - 1].xref
            kind, group = doc.xref_get_key(xref, "Group")
            if (
                kind == "dict"
                and doc.xref_get_key(xref, "Group/S") == ("name", "/Transparency")
                and not re.search(r"\d+\s+\d+\s+R\b", group)
            ):
                single.xref_set_key(single[0].xref, "Group", group)
            return single.tobytes(garbage=1)


@lru_cache(maxsize=96)
def _thumbnail(key, page):
    with fitz.open(key[0]) as doc:
        if not 1 <= page <= len(doc):
            raise AppError(ErrorCode.NOT_FOUND, "预览页不存在", status_code=404)
        obj = doc[page - 1]
        scale = 240 / max(obj.rect.width, obj.rect.height)
        return obj.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False).tobytes("png")
