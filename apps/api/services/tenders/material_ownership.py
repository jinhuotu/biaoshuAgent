"""按原件章节和资料来源确认附件归属。缓存只记录归属，写入前重新定位物理节点。"""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path

from docx.oxml.ns import qn

from api.services.tenders.match import (
    _kind_hits,
    attachment_requests,
    attachment_requirement_allowed,
    attachment_source_excluded,
    attachment_source_kind,
    find_catalog_item,
    material_match_rejection,
    material_sources,
    normalize_material_title,
)
from api.services.tenders.schema import PlaceholderItem
from api.services.tenders.section_index import (
    _ATTACHMENT_SITE,
    _ITEM,
    _body_block,
    _heading_text,
    _key,
    _sentence_boundary,
    _slot_blank,
    _text,
    attachment_anchors,
    section_type,
)
from api.services.tenders.word_structure import numbering_labels
from common.errors import AppError, ErrorCode

logger = logging.getLogger("api.services.tenders.section_materials")

_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


def _embed_files(slot: PlaceholderItem, media, key: str) -> list[Path]:
    out = []
    for item in (media or {}).get(key) or []:
        path = item if isinstance(item, Path) else Path(str(item))
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        if path.suffix.lower() in _IMAGE_EXT | {".pdf"}:
            from api.services.tenders.match import material_content_check

            evidence = material_content_check(slot, path)
            if not evidence["reason"]:
                out.append(path)

    logger.info(
        "material embed key=%s mapping_present=%s input=%s usable=%s paths=%s",
        key,
        key in (media or {}),
        len((media or {}).get(key) or []),
        len(out),
        [str(p) for p in out],
    )
    return out


def credit_source(text):
    sources = material_sources(text)
    return next(iter(sources)) if len(sources) == 1 else ""


def material_files(slot, media):
    """Use resolved tenderlib01 paths; explicit empty scoped results stay empty."""
    from api.services.tenders.material_identity import unique_material_files

    if media is not None:
        return unique_material_files(_embed_files(slot, media, slot.key))
    from api.services.tenders.slot_files import KEY_RE, list_slot_files

    return list_slot_files(slot.key) if KEY_RE.fullmatch(slot.key or "") else []


def _fresh_material_plan(decision, scopes):
    """Rehydrate cached ownership against this entrypoint's current body blocks."""
    owners = [(h, b) for h, b, _ in scopes if _heading_text(h) == decision["chapter"]]
    index = decision.get("chapter_index", 0)
    head, blocks = owners[index] if index < len(owners) else (None, [])

    def locate(text):
        return next(
            (node for node in [head, *blocks] if node is not None and text and _text(node) == text),
            None,
        )

    return {
        **decision,
        "head": head,
        "blocks": list(blocks),
        "anchor": locate(decision.get("anchor_text")),
        "source": locate(decision.get("source_text")),
    }


def material_name(title):
    """Reject unnamed fragments without an industry-specific admission list."""
    from api.services.tender_shared.word_materials import material_title_valid

    if not material_title_valid(title):
        return ""
    name = re.sub(r"^对应\s*", "", (title or "").strip())
    if not 2 <= len(re.sub(r"\s+", "", name)) <= 120:
        return ""
    if re.fullmatch(
        r"(?:的)?(?:资料|材料|附件|证明)?(?:要求)?(?:待补充|待核对|名称待核对)?",
        name.replace(" ", ""),
    ):
        return ""
    if re.search(
        r"资料要求待核对|名称待核对|原文完整性待核对|第[零一二三四五六七八九十百\d]+条", name
    ):
        return ""
    return name


def _identity_family(slot, context=""):
    """Classify the document subject, never merge legal and delegated people."""

    title = re.sub(r"\s+", "", slot.title or "")
    roles = _kind_hits(title) & {"id_legal", "id_agent"}
    if "身份证" in title:
        if re.search(r"法定代表人|法人代表|法人", title):
            roles.add("id_legal")
        if re.search(r"委托代理人|授权代理人|被授权人|委托人|代理人", title):
            roles.add("id_agent")
    if "身份证" not in title and slot.key not in {"id_legal", "id_agent"}:
        return ""
    if len(roles) > 1:
        # Alternative legal/agent ID wording belongs to the enclosing form,
        # never to a third, generic identity placeholder beside real scans.
        if re.search(r"授权委托|代理人", context):
            roles = {"id_agent"}
        elif re.search(r"法定代表人|法人", context):
            roles = {"id_legal"}
        else:
            return ""
    family = next(iter(roles), slot.key if slot.key in {"id_legal", "id_agent"} else "")
    if not family and "身份证" in title:
        if re.search(r"授权委托|代理人", context):
            family = "id_agent"
        elif re.search(r"法定代表人|法人", context):
            family = "id_legal"
    if family:
        entity = re.match(
            r"(.+?(?:公司|事务所|合作社|合伙企业))(?=法定代表人|法人代表|法人|委托代理人|授权代理人)",
            title,
        )
        if entity:
            family += "_" + hashlib.sha256(entity.group(1).encode()).hexdigest()[:12]
        # Explicitly named different people are different physical materials.
        role = (
            r"(?:委托代理人|授权代理人|被授权人|代理人)"
            if family.startswith("id_agent")
            else r"(?:法定代表人|法人代表|法人)"
        )
        subject = re.search(role + r"[:：]?([^，。；;（）()：:\s]{1,12}?)身份证", title)
        if (
            subject
            and subject.group(1) not in {"的", "本人", "有效"}
            and not re.search(r"法定代表人|法人代表|代理人", subject.group(1))
        ):
            family += "_" + hashlib.sha256(subject.group(1).encode()).hexdigest()[:12]
    return family


def _normalized_material_title(title):
    title = normalize_material_title(title)
    title = re.sub(r"(?:的)?(?:复印件或扫描件|复印件|扫描件)", "", title)
    return re.sub(r"\s+", "", re.sub(r"^(?:附[:：]|此处粘[贴帖]|在此粘[贴帖])\s*", "", title))


def _material_slots(slots, media):
    """Normalize aliases once and retain every resolved original file."""
    from api.services.tenders.material_identity import material_key_aliases, unique_material_files

    slots = [
        s
        for s in slots or []
        if s.key and material_name(s.title) and attachment_requirement_allowed(s.title, s.hint)
    ]
    exact = material_key_aliases(
        [s.model_copy(update={"title": _normalized_material_title(s.title)}) for s in slots]
    )
    families = {}
    aliases = {}
    catalog = {}
    resolved = dict(media or {})
    for slot in slots:
        family = _standard_material_family(slot) or exact[slot.key]
        families.setdefault(family, []).append(slot)
    for family, group in families.items():
        representative = next((s for s in group if s.key == family), group[0])
        key = representative.key
        catalog[key] = representative
        files = []
        for slot in group:
            aliases[slot.key] = key
            if media is not None:
                files.extend(material_files(slot, media))
        if media is not None:
            resolved[key] = unique_material_files(files)
        if _standard_material_family(representative):
            aliases[family] = key

    for slot in slots:
        key = aliases.get(slot.key, slot.key)
        files = resolved.get(key, []) if media is not None else material_files(slot, None)
        logger.info(
            "material assembly key=%s normalized=%s fileCount=%s "
            "method=%s candidates=%s reasons=%s",
            slot.key,
            normalize_material_title(slot.title),
            len(files),
            ("标准 key" if key == slot.key else "标题别名") if files else "未命中",
            [
                member.title
                for member in families.get(_standard_material_family(slot) or exact[slot.key], [])
            ],
            []
            if files
            else ["字面不符或来源/主体校验未通过，详见 material match 和 material scope 日志"],
        )
    return catalog, resolved if media is not None else None, aliases


def _standard_material_family(slot):
    family = _identity_family(slot, slot.attachToSection)
    if family:
        return family
    title = _normalized_material_title(slot.title)
    if re.fullmatch(r"(?:本企业|本公司|本单位|企业)?营业执照(?:正本|副本)?", title):
        return "license"
    from api.services.tenders.material_identity import canonical_material_key

    family = canonical_material_key(slot)
    if family:
        sources = material_sources(slot.title + " " + slot.hint)
        if sources:
            return (
                family + "_" + hashlib.sha256("\n".join(sorted(sources)).encode()).hexdigest()[:20]
            )
        return family
    return ""


def _chapter_scopes(doc, scopes):
    """目录与历史输出不参与匹配。子章节继承父级的资料来源限制。"""
    generated = set()
    for mark in doc.element.body.iter(qn("w:bookmarkStart")):
        if mark.get(qn("w:name"), "").startswith("result_"):
            generated.add(_body_block(mark))
    scopes = [(h, [b for b in body if b not in generated], rank) for h, body, rank in scopes]
    details = {
        h: (
            section_type(h, b),
            _key(_heading_text(h)),
            _key("".join(_text(el) for el in b)),
            {_key(_text(el).split("：")[0].split(":")[0]) for el in b},
        )
        for h, b, _ in scopes
    }
    source_kinds = {}
    ancestors = []
    blocked_heads = set()
    for head, body, rank in scopes:
        while ancestors and ancestors[-1][0] >= rank:
            ancestors.pop()
        ancestors.append((rank, _heading_text(head)))
        if attachment_source_excluded([title for _, title in ancestors]):
            blocked_heads.add(head)
        fragment = bool(
            attachment_anchors(body)
            or any(_ITEM.match(_text(b)) for b in body)
            or any(
                re.search(r"格式要求|(?:按|依|参照|采用|使用).{0,20}格式|填报|填写", _text(b))
                for b in body
            )
        )
        source_kinds[head] = attachment_source_kind(
            [title for _, title in ancestors], format_fragment=fragment
        )

    return scopes, details, blocked_heads, source_kinds


def _migrate_aliases(doc, catalog, aliases):
    """统一已有书签和缓存中的别名，同一资料的真实图片优先于空框。"""
    # Migrate earlier alias outcomes to the same canonical result namespace.
    families = getattr(doc._element, "_material_family_keys", {})
    for slot in catalog.values():
        family = _standard_material_family(slot)
        if family and family in families:
            aliases[families[family]] = slot.key
        if family:
            families[family] = slot.key
    doc._element._material_family_keys = families
    for mark in doc.element.body.iter(qn("w:bookmarkStart")):
        name = mark.get(qn("w:name"), "")
        for old, new in aliases.items():
            prefix = "result_" + hashlib.sha256(old.encode()).hexdigest()[:20]
            if old != new and name in {prefix + "_img", prefix + "_box"}:
                mark.set(
                    qn("w:name"),
                    "result_" + hashlib.sha256(new.encode()).hexdigest()[:20] + name[-4:],
                )
                break
    # A real image is stronger evidence than any alias's generated empty frame.
    images = {
        m.get(qn("w:name"))[:-4]
        for m in doc.element.body.iter(qn("w:bookmarkStart"))
        if m.get(qn("w:name"), "").endswith("_img") and list(m.getparent().iter(qn("w:drawing")))
    }
    for mark in list(doc.element.body.iter(qn("w:bookmarkStart"))):
        name = mark.get(qn("w:name"), "")
        host = mark.getparent()
        if (
            name.endswith("_box")
            and name[:-4] in images
            and host.find("w:pPr/w:pBdr", host.nsmap) is not None
        ):
            host.getparent().remove(host)
    # Earlier plans are aliases too, rather than another ownership decision.
    old_plans = getattr(doc._element, "_material_plans", {})
    for old, new in aliases.items():
        if old != new and old in old_plans:
            previous = old_plans.pop(old)
            previous["slot"] = previous["slot"].model_copy(update={"key": new})
            old_plans.setdefault(new, previous)


def _requests_from_block(block, body, structure, labels, source_kind):
    """合并跨段说明用于识别，保留首个物理块作为资料来源。"""
    value = _text(block)
    source_label = (
        re.sub(r"^\s*(?:[A-Za-z]|\d+)[.．、）)]\s*", "", value).split("：")[0].split(":")[0]
    )
    if _ITEM.match(value) and not attachment_requirement_allowed(source_label, value):
        return value, []
    info = structure.get(block, (0, None))[1]
    if info and not _ITEM.match(value):
        value = labels.get(block, ("", 0))[0] + value
    # Parse a semantic sentence group together while retaining its first
    # physical block as the source anchor.
    end = _sentence_boundary(block, body)
    if end is not block:
        value = "".join(_text(b) for b in body[body.index(block) : body.index(end) + 1])
    requests = attachment_requests(value, source_kind=source_kind)
    # Explicit paste instructions use the same parser locally; no
    # change to global extraction behavior outside this pipeline.
    if re.search(r"[此这]处粘[贴帖]|在此粘[贴帖]", value):
        cue = re.sub(r"^.*?(?:[此这]处粘[贴帖]|在此粘[贴帖])\s*[:：]?", "附：", value)
        requests.extend(
            attachment_requests(
                cue + "扫描件" if not re.search(r"扫描件|复印件", cue) else cue,
                source_kind=source_kind,
            )
        )
    alpha = re.match(r"^\s*[A-Za-z][.．、）)]\s*(.+)", value, re.S)
    if alpha and len(requests) <= 1:
        title = alpha.group(1).split("：")[0].split(":")[0]
        title = re.sub(r"^(?:应|须|需)?提供", "", title).strip()
        if material_name(title) and attachment_requirement_allowed(title, value):
            requests = [PlaceholderItem(key="", title=title, hint=value)]
    return value, requests


def _bind_request(request, family, value, head, catalog, aliases, named):
    """有明确人员身份时按身份绑定，普通资料还必须满足来源约束。"""
    if family:
        found = catalog.get(aliases.get(family, family))
        # Never fall back to a loose role match for named people.
        request = request.model_copy(update={"key": family})
    else:
        evidence = request.hint or value
        sources = material_sources(request.title + " " + evidence)
        eligible = [
            s
            for s in named
            if not material_match_rejection(request.title, evidence, s)
            and (not sources or material_sources(s.title) <= sources)
        ]
        found = next(
            (
                s
                for s in eligible
                if _normalized_material_title(s.title) == _normalized_material_title(request.title)
            ),
            None,
        )
        found = found or find_catalog_item(
            eligible, key=request.key, title=request.title, hint=evidence
        )
    key = (
        found.key
        if found
        else (
            request.key
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", request.key or "")
            else "request_" + hashlib.sha256(request.title.encode()).hexdigest()[:20]
        )
    )
    if key not in catalog:
        catalog[key] = request.model_copy(
            update={"key": key, "attachToSection": _heading_text(head)}
        )
        named.append(catalog[key].model_copy(update={"hint": ""}))
        if family:
            aliases[family] = key
    return key


def _discover_requests(doc, scopes, details, source_kinds, catalog, aliases, auth_enabled):
    """从原表说明发现资料要求，明确区分委托代理人和法定代表人。"""
    auth_heads = {h for h, _, _ in scopes if "授权委托" in _key(_heading_text(h))}
    required_agent_heads = {
        head
        for head, body, _ in scopes
        if head in auth_heads
        for site in attachment_anchors(body)
        if not re.search(r"如有|如非|若|如果", _text(site))
        and _identity_family(
            PlaceholderItem(key="", title=_text(site)), _heading_text(head)
        ).startswith("id_agent")
    }
    if auth_enabled is None:
        auth_enabled = any(
            _identity_family(s, s.attachToSection).startswith("id_agent") for s in catalog.values()
        ) or any(
            _identity_family(
                PlaceholderItem(key="", title=_text(site)), _heading_text(head)
            ).startswith("id_agent")
            for head, body, _ in scopes
            if head in auth_heads
            for site in attachment_anchors(body)
        )
    # A physical, unconditional attachment site must not remain blank merely
    # because the invitation's inferred authorization flag was left at default.
    auth_enabled = auth_enabled or bool(required_agent_heads)

    def suppressed(slot):
        if _identity_family(slot, slot.attachToSection).startswith("id_agent") and not auth_enabled:
            return True
        return bool(auth_heads and "授权委托书" in slot.title and "身份证" not in slot.title)

    catalog = {k: s for k, s in catalog.items() if not suppressed(s)}
    if (
        auth_enabled
        and auth_heads
        and not any(
            _identity_family(s, s.attachToSection).startswith("id_agent") for s in catalog.values()
        )
    ):
        head = next(h for h, _, _ in scopes if h in auth_heads)
        catalog["id_agent"] = PlaceholderItem(
            key="id_agent", title="委托代理人身份证", attachToSection=_heading_text(head)
        )
        aliases["id_agent"] = "id_agent"
    named = [s.model_copy(update={"hint": ""}) for s in catalog.values()]
    structure = doc._element._material_structure
    hints = {}
    labels = numbering_labels(doc, [el for el, (_, info) in structure.items() if info])
    # Discover original physical submit items before assigning any ownership.
    for head, body, _ in scopes:
        if details[head][0] == "A" or not source_kinds[head]:
            continue
        discovered = False
        for block in body:
            value, requests = _requests_from_block(
                block, body, structure, labels, source_kinds[head]
            )
            for request in requests:
                if not material_name(request.title) or not attachment_requirement_allowed(
                    request.title, value
                ):
                    continue
                family = _identity_family(request, _heading_text(head))
                if suppressed(request.model_copy(update={"attachToSection": _heading_text(head)})):
                    continue
                key = _bind_request(request, family, value, head, catalog, aliases, named)
                hints.setdefault(key, []).append((head, block, value))
                discovered = True
        # A format instruction may require a whole deliverable without using
        # scan/copy vocabulary. The chapter title supplies its explicit name.
        if not discovered and any(
            re.search(
                r"附件|附后|附具|格式要求|(?:按|依|参照|采用|使用).{0,20}格式|填报|填写", _text(b)
            )
            for b in body
        ):
            title = _heading_text(head)
            if (
                material_name(title)
                and attachment_requirement_allowed(title)
                and not suppressed(PlaceholderItem(key="", title=title, attachToSection=title))
                and not any(
                    _key(s.attachToSection) == _key(title) or _key(s.title) == _key(title)
                    for s in catalog.values()
                )
            ):
                key = "request_" + hashlib.sha256(_key(title).encode()).hexdigest()[:20]
                catalog[key] = PlaceholderItem(key=key, title=title, attachToSection=title)
                named.append(catalog[key])

    return catalog, auth_heads, hints


def _best_section(slot, scopes, details, blocked_heads, auth_heads, hits, credit_heads):
    """排除函件和受限来源，再按人员、信用来源、原文提示和章节名择优。同分保留首节。"""
    name, section = _key(slot.title), _key(slot.attachToSection)
    agent_target = None
    if _identity_family(slot, slot.attachToSection) == "id_agent":
        candidates = [h for h, _, _ in scopes if h in auth_heads]
        agent_target = next((h for h in candidates if any(row[0] is h for row in hits)), None)
        if agent_target is None:
            agent_target = next(
                (h for h in candidates if _key(_heading_text(h)) == section),
                next(iter(candidates), None),
            )
    best = None
    score = 0
    for head, body, _ in scopes:
        kind, heading, blob, item_names = details[head]
        if kind == "A" or head in blocked_heads:
            continue
        candidates = [row for row in hits if row[0] is head]
        hit = next(
            (
                row
                for row in candidates
                if _ATTACHMENT_SITE.search(row[2]) and not re.search(r"如有|如非|若|如果", row[2])
            ),
            None,
        )
        hit = (
            hit
            or next((row for row in candidates if _ATTACHMENT_SITE.search(row[2])), None)
            or next(iter(candidates), None)
        )
        if name == heading:
            rank = 200
        elif hit:
            rank = 180
        elif section and section == heading:
            rank = 150
        elif name and (name in heading or heading in name):
            rank = 100
        else:
            rank = 0
        if head is agent_target:
            rank = max(rank, 400)
        if credit_source(slot.title) and credit_source(slot.title) == credit_source(
            _heading_text(head)
        ):
            rank = max(rank, 90)
        if (slot.key == "credit" or "credit" in _kind_hits(slot.title)) and credit_heads:
            wanted = material_sources(slot.title + " " + slot.hint)
            actual = material_sources(_heading_text(head))
            if wanted and actual and wanted.isdisjoint(actual):
                continue
            targets = [h for h in credit_heads if material_sources(_heading_text(h)) == wanted]
            if not wanted and len(credit_heads) == 1:
                targets = credit_heads
            if len(targets) == 1 and (len(wanted) == 1 or not wanted):
                if head is targets[0]:
                    rank = 400
                elif actual:
                    continue
        if section and section in item_names:
            rank = max(rank, 160)
        if section and section != heading and not hit and rank < 160:
            continue
        if not rank and name in blob:
            rank = 30
        if rank > score:
            best, score = (head, body, hit), rank
    return best


def _insertion_boundary(doc, head, body, hit, slot):
    """既有表格与说明必须完整保留，空白区留给写入器复用。"""
    # One immutable block boundary per owned requirement. No note locator,
    # equivalence pass, handled heuristic or further ownership computation.
    endpoint = (
        _body_block(hit[1])
        if hit and _ATTACHMENT_SITE.search(hit[2])
        else body[-1]
        if body
        else head
    )
    tables = [b for b in body if next(b.iter(qn("w:tbl")), None) is not None]
    if tables and endpoint in body and body.index(endpoint) < body.index(tables[-1]):
        endpoint = tables[-1]
    endpoint = _sentence_boundary(endpoint, body)
    # Leave chapter whitespace available to the single writer instead of
    # fixing its insertion boundary after the last empty paragraph.
    while _slot_blank(doc, endpoint) and endpoint.getprevious() is not None:
        previous = endpoint.getprevious()
        if previous is not head and previous not in body:
            break
        endpoint = previous
    if endpoint.getparent() is not doc.element.body:
        raise AppError(ErrorCode.VALIDATION, "无法定位任何块边界：" + slot.title, status_code=422)
    return endpoint


def _assign_owners(
    doc, scopes, details, blocked_heads, protected_directory, catalog, auth_heads, hints, notes
):
    """匹配章节并锁定插入位置。受保护目录存在时禁止降级到卷尾。"""
    # Cache ownership decisions only; physical insertion boundaries are per entrypoint.
    # A changed title/section is a new plan, never a second opinion mid-render.
    cached = getattr(doc._element, "_material_plans", None)
    if cached is None:
        cached = {}
        doc._element._material_plans = cached
    plans = {}
    credit_heads = [h for h, _, _ in scopes if credit_source(_heading_text(h))]
    for key, slot in catalog.items():
        signature = key
        if signature in cached:
            if protected_directory and (
                cached[signature].get("fallback")
                or cached[signature].get("head") in protected_directory
            ):
                notes.append(
                    "警告：" + slot.title + "：原落位属于目录或未指定章节，已跳过，请核对正文位置"
                )
                continue
            fresh = _fresh_material_plan(cached[signature], scopes)
            if protected_directory and fresh["head"] is None:
                notes.append("警告：" + slot.title + "：指定正文章节已失效，未追加到其他位置")
                continue
            plans[key] = fresh
            continue
        name, section = _key(slot.title), _key(slot.attachToSection)
        best = _best_section(
            slot, scopes, details, blocked_heads, auth_heads, hints.get(key, []), credit_heads
        )
        # Preserve complete letters: their composition lists aren't attachments.
        if best is None and any(
            kind == "A" and (section == heading or name in heading or name in blob)
            for kind, heading, blob, _ in details.values()
        ):
            continue
        fallback = False
        if best is None:
            target = _key(section)
            found = next(
                (
                    (h, b, None)
                    for h, b, _ in scopes
                    if h not in blocked_heads
                    and details[h][0] != "A"
                    and target
                    and (
                        target == _key(_heading_text(h))
                        or target in _key(_heading_text(h))
                        or _key(_heading_text(h)) in target
                    )
                ),
                None,
            )
            if found is not None:
                best = found
                logger.debug(
                    "material section attachToSection=%s resolved=%s",
                    section,
                    _heading_text(found[0]),
                )
            else:
                if protected_directory:
                    notes.append(
                        "警告：" + slot.title + "：未找到指定正文章节，未在目录、说明区或文末追加"
                    )
                    continue
                fallback = True
                logger.debug("material section attachToSection=%s fallback", section)
                found = next(
                    (
                        (h, b, None)
                        for h, b, _ in scopes
                        if _heading_text(h) == "其他资料（待核对归属）"
                    ),
                    None,
                )
                if found is None:
                    head = doc.add_paragraph("其他资料（待核对归属）", style="Normal")._p
                    found = (head, [], None)
                    scopes.append((head, [], 1))
                    details[head] = ("C", _key(_heading_text(head)), "", set())
                best = found
                notes.append(
                    "警告："
                    + slot.title
                    + "：所属章节未识别，已降级至「"
                    + _heading_text(best[0])
                    + "」"
                )
        head, body, hit = best
        # Format presence is separate from response completeness. Never ask for
        # a second copy of a table already supplied by this exact section.
        from api.services.tender_shared.form_reconcile import form_at_heading, title_kind

        form_kind = title_kind(slot.title)
        if form_kind and form_at_heading(doc, head, form_kind, excluded=protected_directory):
            continue
        endpoint = _insertion_boundary(doc, head, body, hit, slot)
        label = hit[2] if hit and re.match(r"^\s*[A-Za-z][.．、）)]", hit[2]) else slot.title
        plan = {
            "head": head,
            "chapter": _heading_text(head),
            "anchor": endpoint,
            "slot": slot,
            "label": label,
            "fallback": fallback,
            "source": hit[1] if hit else endpoint,
        }
        plan["blocks"] = list(body)
        plans[key] = plan
        cached[signature] = {name: plan[name] for name in ("chapter", "slot", "label", "fallback")}
        cached[signature].update(
            anchor_text=_text(endpoint),
            source_text=_text(plan["source"]),
            chapter_index=[h for h, _, _ in scopes if _heading_text(h) == plan["chapter"]].index(
                head
            ),
        )

    section_heads = {h: _heading_text(h) for h, _, _ in scopes}
    for plan in plans.values():
        plan["section_heads"] = section_heads
    return plans


def plan_materials(doc, slots, media, scopes, protected, auth_enabled, notes):
    """一次识别原始章节，再按来源、人员身份和目标章节选择归属。"""
    if auth_enabled is not None:
        doc._element._material_auth_enabled = auth_enabled
    auth_enabled = getattr(doc._element, "_material_auth_enabled", None)
    scopes, details, blocked, kinds = _chapter_scopes(doc, scopes)
    catalog, media, aliases = _material_slots(slots, media)
    blocked_titles = {_key(_heading_text(h)) for h in blocked}
    catalog = {k: s for k, s in catalog.items() if _key(s.attachToSection) not in blocked_titles}
    _migrate_aliases(doc, catalog, aliases)
    catalog, auth_heads, hints = _discover_requests(
        doc, scopes, details, kinds, catalog, aliases, auth_enabled
    )
    # 保函和回单均可满足保证金要求，先保留原表已经识别的凭证。
    if "bond" not in catalog and not any(
        _standard_material_family(slot) == "bond" for slot in catalog.values()
    ):
        for head, _, _ in scopes:
            kind, heading, text, _ = details[head]
            if head in blocked or kind != "B" or heading != "投标保证金":
                continue
            if re.search(
                r"免[交缴]|不收取|不要求(?:提交|缴纳)|(?:无需|无须|不用)(?:提供|缴纳|提交)",
                text,
            ):
                continue
            catalog["bond"] = PlaceholderItem(
                key="bond", title="投标保证金凭证", attachToSection=_heading_text(head)
            )
            break
    plans = _assign_owners(
        doc, scopes, details, blocked, protected, catalog, auth_heads, hints, notes
    )
    return plans, media, aliases
