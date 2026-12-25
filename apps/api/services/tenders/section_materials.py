"""兼容原章节入口，协调表单补空、资料写入和重复项检查。"""

import hashlib
import logging
import re

from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from api.services.tenders.section_index import (
    _ITEM as _ITEM,
    _ROOT,
    _FORM as _FORM,
    _ATTACHMENT_SITE,
    attachment_anchors as attachment_anchors,
    section_type as section_type,
    is_form,
    _text,
    _heading_text,
    _key as _key,
    sections as _read_sections,
    _sentence_boundary as _sentence_boundary,
)
from api.services.tenders.material_ownership import (
    credit_source as credit_source,
    material_files,
    _fresh_material_plan as _fresh_material_plan,
    material_name as material_name,
    _identity_family as _identity_family,
    _normalized_material_title as _normalized_material_title,
    _material_slots as _material_slots,
    _standard_material_family as _standard_material_family,
)
from api.services.tenders.material_placement import (
    place_materials,
    resolve_material_anchor as resolve_material_anchor,
)
from api.services.tenders.placeholders import insert_material
from api.services.tenders.format_index import toc_block_ids
from api.services.tenders.word_structure import numbering_info, outline_level
from api.services.tenders.schema import PlaceholderItem


def sections(doc, excluded):
    """入口可指定编号读取方式，计划与后续检查使用同一份章节划分规则。"""
    return _read_sections(doc, excluded, read_numbering=numbering_info)


def fill_form_gaps(doc, brief):
    """只在原表已有空栏内填写有依据的值。签章仍须由签署人完成。"""
    from api.services.tenders.form_blanks import _fill_date_placeholders
    from api.services.tenders.form_values import (
        _fill_mixed_hints,
        _fill_hints,
        _swap_tokens,
        _fill_para_blanks,
        _fill_label_gap,
    )

    for head, body, _ in sections(doc, set(toc_block_ids(doc))):
        if not is_form(head, body):
            continue
        for block in body:
            for para in block.iter(qn("w:p")):
                for writer in (
                    _fill_date_placeholders,
                    _fill_mixed_hints,
                    _fill_hints,
                    _swap_tokens,
                    _fill_para_blanks,
                    _fill_label_gap,
                ):
                    writer(para, brief)


def _token(prefix, value):
    return prefix + hashlib.sha256(value.encode()).hexdigest()[:24]


def validate_material_uniqueness(doc):
    """Reject duplicated alphabetic source modules outside their first owner."""
    from common.errors import AppError, ErrorCode
    seen = {}
    excluded = set(toc_block_ids(doc))
    for head, body, rank in sections(doc, excluded):
        for el in body:
            if el.tag != qn('w:p'):
                continue
            label = re.sub(r'\s+', '', _text(el))
            if re.match(r'^[A-Za-z][.．、）)]', label):
                if label in seen and seen[label] is not head:
                    raise AppError(ErrorCode.VALIDATION, f'检测到重复子条目或孤儿模块：{label[:80]}，已停止输出', status_code=422)
                seen[label] = head


def remove_repeated_child_modules(doc):
    """Remove generated short modules duplicating an earlier full source item."""
    excluded = set(toc_block_ids(doc))
    seen, removing, count = [], False, 0
    for el in list(doc.element.body):
        if el in excluded or el.tag == qn('w:sectPr'):
            continue
        value = re.sub(r'\s+', '', _text(el))
        child = el.tag == qn('w:p') and re.match(r'^[A-Za-z][.．、）)]', value)
        boundary = el.tag == qn('w:p') and (_ROOT.match(value) or (outline_level(doc, el) and not child))
        if boundary:
            removing = False
        if child:
            # Source clauses contain full prose; generated duplicate headings
            # use a shortened prefix. Keep the full first source block intact.
            removing = any(previous.startswith(value.rstrip('。:：')) and len(previous) > len(value) for previous in seen)
            if not removing:
                seen.append(value)
            else:
                count += 1
        if removing:
            el.getparent().remove(el)
    return count


def _recover_conflicting_material_blocks(doc, catalog, media, excluded):
    """Recover only generated blocks whose scoped sources positively conflict."""
    from pathlib import Path
    from api.services.tenders.match import material_content_check, normalize_material_title, _kind_hits, find_catalog_item
    from api.services.tenders.placeholders import _drop_after
    def normalized(value):
        return normalize_material_title(re.sub(r'[“”"《》]', '', value), fold_case=False)
    def bookmark(key):
        return 'result_' + hashlib.sha256(key.encode()).hexdigest()[:20] + '_img'
    headers = [node for node in doc.element.body if node.tag == qn('w:p') and node not in excluded and outline_level(doc, node)]
    rejected = {}
    for slot in catalog:
        paths = [Path(p) for p in (media or {}).get(slot.key, [])]
        checks = [material_content_check(slot, path) for path in paths]
        if not checks or not all(check['reason'] for check in checks):
            continue
        rejected[bookmark(slot.key)] = (slot, checks)
        # Earlier shared recovery wrote source-derived keys. The key protocol,
        # original requests and scoped paths identify those blocks as well.
        for header in headers:
            owner = _heading_text(header)
            for request in catalog:
                title = normalized(request.title)
                if find_catalog_item([slot], title=title, hint=owner) is None:
                    continue
                key = _token('postprocess_', normalized(owner) + title + '\n'.join(map(str, paths)))
                rejected[bookmark(key)] = (PlaceholderItem(key=key, title=title, attachToSection=owner), checks)
    records = []
    owner = ''
    for node in list(doc.element.body):
        if node.getparent() is not doc.element.body or node in excluded:
            continue
        if node.tag == qn('w:p') and outline_level(doc, node):
            owner = _heading_text(node)
        marks = node.xpath('.//w:bookmarkStart/@w:name')
        hit = next((name for name in marks if name in rejected), None)
        if hit is None:
            continue
        slot, checks = rejected[hit]
        actual = {kind for check in checks for kind in check['content_categories']}
        if _kind_hits(owner) & actual:
            continue
        record = {'request': slot.title, 'normalized': normalized(slot.title), 'evidence': owner,
                  'categories': sorted({kind for check in checks for kind in check['expected_categories']}),
                  'content_rejections': checks, 'candidates': [], 'removed_images': 0,
                  'reason': 'content_conflict_block_removed'}
        if _text(node).strip() or any(name != hit for name in marks):
            record['reason'] = 'mixed_content_requires_review'
            records.append(record)
            continue
        anchor = node
        if node.tag == qn('w:tbl'):
            anchor = OxmlElement('w:p')
            node.addprevious(anchor)
        removed_ids = set()
        cursor = node
        while cursor is not None and cursor.tag in {qn('w:p'), qn('w:tbl')}:
            following = cursor.getnext()
            if cursor is not node and ((cursor.tag == qn('w:p') and outline_level(doc, cursor)) or _text(cursor).strip()
                    or cursor.xpath('.//w:bookmarkStart') or next(cursor.iter(qn('w:sectPr')), None) is not None):
                break
            record['removed_images'] += len(cursor.xpath('.//a:blip')) + len(list(cursor.iter('{urn:schemas-microsoft-com:vml}imagedata')))
            removed_ids.update(cursor.xpath('.//@r:embed | .//@r:id | .//@r:link'))
            if cursor is node:
                if node.tag == qn('w:tbl'):
                    cursor.getparent().remove(cursor)
                else:
                    for child in list(cursor):
                        if child.tag != qn('w:pPr'):
                            cursor.remove(child)
            elif next(cursor.iter(qn('w:sectPr')), None) is None:
                cursor.getparent().remove(cursor)
            else:
                break
            cursor = following
        _drop_after(doc, anchor, slot, [], complete=True, at_marker=True)
        referenced = set(doc.element.xpath('.//@r:embed | .//@r:id | .//@r:link'))
        for ident in removed_ids - referenced:
            if ident in doc.part.rels:
                doc.part.drop_rel(ident)
        records.append(record)
        import json
        logging.getLogger(__name__).info('MATERIAL_BLOCK_REJECT %s', json.dumps(record, ensure_ascii=True, sort_keys=True))
    return records


def reconcile_generated_slots(doc, brief, *, slots=None, media=None):
    """Remove superseded local frames, otherwise resolve their scoped materials."""
    import json
    from docx.text.paragraph import Paragraph
    from api.services.tenders.word_fields import _paragraph_role
    from api.services.tenders.directory_guard import directory_blocks, cover_nodes
    from api.services.tenders.match import (normalize_material_title, material_sources,
        material_match_rejection, material_content_check, find_catalog_item, _kind_hits, _MATERIAL_SOURCES)
    from api.services.tenders.placeholders import _drop_after

    excluded = directory_blocks(doc) | cover_nodes(doc)
    catalog = list(slots if slots is not None else brief.extraPlaceholders)
    result = {'changed': 0, 'removed_generated': 0, 'filled_materials': 0,
              'deduplicated_titles': 0, 'diagnostics': []}
    recovered = _recover_conflicting_material_blocks(doc, catalog, media, excluded)
    result['rejected_embedded_blocks'] = sum(row['reason'] == 'content_conflict_block_removed' for row in recovered)
    result['changed'] += result['rejected_embedded_blocks']
    result['diagnostics'].extend(recovered)
    stack = []
    heading_labels = {normalize_material_title(_heading_text(node), fold_case=False)
                      for node in doc.element.body if node.tag == qn('w:p') and outline_level(doc, node)}
    cue = re.compile(r'^\s*(?:此处|在此)粘[贴帖]\s*(?P<title>.*)', re.S)
    def normalized(value):
        return normalize_material_title(re.sub(r'[“”"《》]', '', value), fold_case=False)
    def remove_frame(node):
        if next(node.iter(qn('w:sectPr')), None) is not None:
            for child in list(node):
                if child.tag != qn('w:pPr'):
                    node.remove(child)
            border = node.find('w:pPr/w:pBdr', node.nsmap)
            if border is not None:
                border.getparent().remove(border)
        elif node.getparent() is not None:
            node.getparent().remove(node)
        result['changed'] += 1
    for node in list(doc.element.body):
        if node in excluded or node.tag == qn('w:sectPr'):
            continue
        text = _text(node).strip()
        marker = cue.fullmatch(text) if node.tag == qn('w:p') else None
        level = outline_level(doc, node) if node.tag == qn('w:p') else 0
        if level and not marker:
            while stack and stack[-1]['level'] >= level:
                stack.pop()
            stack.append({'node': node, 'title': text, 'key': normalized(text),
                          'level': level, 'content': False, 'placed': set()})
            continue
        if not marker:
            role = _paragraph_role(Paragraph(node, doc._body))[0] if node.tag == qn('w:p') else 'table'
            evidence = (node.tag == qn('w:tbl') and bool(text)) or (
                role == 'body' and bool(re.search(r'[。；;！？!?]', text)) and not _ATTACHMENT_SITE.search(text))
            if evidence or next(node.iter(qn('w:drawing')), None) is not None:
                for head in stack:
                    head['content'] = True
            continue
        # 原表提示与紧随其后的已贴扫描件是一处位置，不能再次补图。
        following = node.getnext()
        if following is not None and next(following.iter(qn('w:drawing')), None) is not None:
            present = {mark.get(qn('w:name')) for mark in following.iter(qn('w:bookmarkStart'))}
            if any('result_' + hashlib.sha256(s.key.encode()).hexdigest()[:20] + '_img'
                   in present and find_catalog_item([s], title=marker['title']) is not None
                   for s in catalog):
                continue
        title = normalized(marker['title'])
        labels = {normalized(s.title) for s in catalog} | heading_labels
        for label in sorted(labels - {''}, key=len, reverse=True):
            if title.count(label) > 1:
                first, *remaining = title.split(label)
                title = first + label + ''.join(remaining)
        if title != normalized(marker['title']):
            from api.services.tenders.word_structure import replace_inline_span as _replace_inline_span
            p = Paragraph(node, doc._body)
            _replace_inline_span(p, 0, len(p.text), text[:marker.start('title')] + title)
            result['deduplicated_titles'] += 1
            result['changed'] += 1
        owner = next((head for head in reversed(stack)
                      if head['key'].removesuffix('表') == title.removesuffix('表')), None)
        if owner and owner['content']:
            remove_frame(node)
            result['removed_generated'] += 1
            continue
        owner = stack[-1] if stack else None
        context = owner['title'] if owner else ''
        demands = [d for d in brief.materialDemands if normalized(d.title) == title]
        hint = ' '.join(d.text for d in demands) or context
        source_groups = material_sources(title)
        requests = [title]
        if len(source_groups) > 1:
            positions = sorted((min(m.start() for m in re.finditer(pattern, title)), source)
                               for source, pattern in _MATERIAL_SOURCES if source in source_groups)
            requests = [title[start:positions[i + 1][0] if i + 1 < len(positions) else len(title)].strip('及和与、 ')
                        for i, (start, _) in enumerate(positions)]
        completed = True
        for request in requests:
            wanted = material_sources(request) or material_sources(hint)
            diagnostics = []
            matched = []
            for candidate in catalog:
                reason = material_match_rejection(request, hint, candidate)
                candidate_sources = material_sources(candidate.title)
                if wanted and (not candidate_sources or not candidate_sources <= wanted):
                    reason = 'source_unclassified_or_mismatched'
                if not reason and find_catalog_item([candidate], title=request, hint=hint) is None:
                    reason = 'title_not_equivalent'
                files = material_files(candidate, media) if not reason and media is not None else []
                content_rejections = [check for path in (media or {}).get(candidate.key, [])
                                      if (check := material_content_check(candidate, path))['reason']]
                if not reason and not files:
                    reason = content_rejections[0]['reason'] if content_rejections else 'no_scoped_files'
                diagnostics.append({'candidate': candidate.title, 'categories': sorted(_kind_hits(candidate.title)),
                                    'reason': reason or 'selected', 'content_rejections': content_rejections})
                if files:
                    matched.append((candidate, files))
            record = {'request': request, 'evidence': hint, 'normalized': normalized(request),
                      'categories': sorted(_kind_hits(request + ' ' + hint)), 'candidates': diagnostics}
            if matched and owner is not None:
                from api.services.tenders.material_identity import unique_material_files
                files = unique_material_files([p for _, paths in matched for p in paths])
                identity = tuple(str(p) for p in files)
                if identity not in owner['placed']:
                    key = _token('postprocess_', owner['key'] + request + '\n'.join(identity))
                    slot = PlaceholderItem(key=key, title=request, hint=hint, attachToSection=context)
                    placed = _drop_after(doc, node, slot, files, complete=True, at_marker=True)
                    if not placed:
                        completed = False
                        record['reason'] = 'writer_failed'
                    else:
                        owner['placed'].add(identity)
                        result['filled_materials'] += 1
                record.setdefault('reason', 'filled_in_scope')
            else:
                completed = False
                record['reason'] = 'no_match' if owner is not None else 'no_section_owner'
            result['diagnostics'].append(record)
            logging.getLogger(__name__).info('MATERIAL_SLOT %s', json.dumps(record, ensure_ascii=True, sort_keys=True))
        if completed:
            remove_frame(node)
        elif len(requests) > 1:
            # Separate unresolved source families; never substitute one source
            # for the other or report the combined request as completed.
            from api.services.tenders.word_structure import replace_inline_span as _replace_inline_span
            p = Paragraph(node, doc._body)
            unresolved = [x['request'] for x in result['diagnostics'][-len(requests):] if x['reason'] != 'filled_in_scope']
            expected = [text[:marker.start('title')] + name for name in unresolved]
            cursor = node
            for value in expected[1:]:
                from copy import deepcopy
                clone = deepcopy(node)
                for mark in list(clone.iter(qn('w:bookmarkStart'), qn('w:bookmarkEnd'))):
                    mark.getparent().remove(mark)
                paragraph = Paragraph(clone, doc._body)
                _replace_inline_span(paragraph, 0, len(paragraph.text), value)
                cursor.addnext(clone)
                cursor = clone
            if p.text != expected[0]:
                _replace_inline_span(p, 0, len(p.text), expected[0])
                result['changed'] += 1
    return result


def append_section_materials(
    doc, slots, media, keys, excluded=(), skip_keys=(), *, auth_enabled=None, outcomes=None
):
    """保留旧接口。keys 和 skip_keys 仅是历史提示，不能证明本卷已写入资料。"""
    return place_materials(
        doc,
        slots,
        media,
        excluded,
        auth_enabled=auth_enabled,
        outcomes=outcomes,
        read_sections=sections,
        resolve_anchor=resolve_material_anchor,
        insert_material=insert_material,
    )
