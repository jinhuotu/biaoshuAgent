"""Map an original grid to explicit slots, never treating a merge continuation as a blank."""
from __future__ import annotations

import re
from docx.oxml.ns import qn

_COMPANY = {
    "注册地址": "address", "地址": "address", "邮政编码": "postcode", "邮编": "postcode",
    "联系人": "contact", "电话": "phone", "联系电话": "phone", "传真": "fax",
    "网址": "website", "邮箱": "email", "组织结构": "orgStructure", "成立时间": "foundedDate",
    "企业资质等级": "qualificationLevel", "营业执照号": "creditCode", "统一社会信用代码": "creditCode",
    "注册资金": "registeredCapital", "开户银行": "bank", "账号": "bankAccount", "经营范围": "businessScope",
}
_STAFF = {"员工总人数": "total", "项目经理": "projectManagers", "高级职称人员": "senior",
          "中级职称人员": "middle", "初级职称人员": "junior", "技工": "technicians"}
_ROLE = {"法定代表人": "legalRep", "技术负责人": "techLead", "委托代理人": "agent"}
_PERSON = {"姓名": "name", "技术职称": "title", "电话": "phone", "身份证号码": "idNumber"}
_SKIP = re.compile(r"签字|签名|盖章|签章|盖单位章|盖公章")
_MONEY = re.compile(r"大写[:：]\s*小写[:：]$")


def lookup(profile, label, role="", company_form=False):
    key = ""
    if role in _ROLE and label in _PERSON:
        key = _ROLE[role] + "." + _PERSON[label]
    elif company_form and label in _STAFF:
        key = "staff." + _STAFF[label]
    elif label in _COMPANY:
        key = "company." + _COMPANY[label]
    if key:
        group, name = key.split(".")
        return key, str(profile.get(group, {}).get(name) or "")
    return "", ""


def _layout(rows):
    first = "".join(c.value for c in rows[0])
    if "拟分包" in first:
        return "拟分包项目情况表", 2, ""
    if "职务" in first and "姓名" in first:
        return "项目管理机构组成表", 2 if "资格证明" in first else 1, ""
    if "主要工作经历" in first:
        return "项目经理主要工作经历", 2, ""
    if "设备名称" in first:
        test = "试验" in first or "仪器" in first
        return ("试验设备表" if test else "施工设备表"), 1, "testEquipment" if test else "equipment"
    if "工种" in first and "劳动力" in first:
        return "劳动力计划表", 1, ""
    if first.startswith("用途") and "面积" in first.replace(" ", ""):
        return "临时用地表", 1, ""
    all_labels = {c.value for r in rows for c in r}
    if "发包人名称" in all_labels:
        return "在建项目情况表" if "计划竣工日期" in all_labels else "类似项目情况表", 0, "performances"
    if "注册地址" in all_labels and "投标人名称" in all_labels:
        return "投标人基本情况表", 0, ""
    if "岗位名称" in first:
        return "主要项目管理人员简历表", 0, ""
    if "建造师专业" in all_labels:
        return "项目经理简历表", 0, ""
    if "投标总报价（元）" in all_labels:
        return "投标函附录", 0, ""
    if len(rows) > 1 and all(c.value for c in rows[0]) and all(not c.value for c in rows[1]):
        return first[:24], 1, ""
    return first[:24] or "原表", 0, ""


def _header(rows, col):
    for row in reversed(rows):
        for cell in row:
            if cell.col <= col < cell.col + cell.width and cell.value:
                return cell.value
    return ""


def _suggestions(items, group, fields):
    mapping = {"设备名称": "name", "仪器设备名称": "name", "数量": "count", "用途": "usage",
               "项目名称": "project", "发包人名称": "buyer"}
    result = []
    for item in items:
        data = {f["label"]: str(item[mapping[f["label"]]]) for f in fields
                if f["label"] in mapping and item.get(mapping[f["label"]]) not in ("", None)}
        if data:
            result.append(dict(name=str(item.get("project") or item.get("name") or group), values=data))
    return result


def plan_grid(grid, prefix, profile, labels):
    rows = grid.rows
    title, header, source = _layout(rows)
    fields = []
    issues = []
    for r, row in enumerate(rows):
        if r < header:
            continue
        if source == "performances" and r == len(rows)-1 and not any(c.value for c in row):
            continue
        role = row[0].value if row else ""
        for i, cell in enumerate(row):
            if cell.merge == "continue":
                continue
            value = cell.value
            left = row[i-1].value.rstrip("：: ") if i else ""
            kind = "blank"
            if _MONEY.fullmatch(value):
                kind = "money"
                if len(cell.node.findall(qn("w:p"))) not in (1, 2):
                    issues.append(f"第{r+1}行金额栏布局不明确，请核对原表")
            elif title == "主要项目管理人员简历表" and value:
                left, kind = value, "inside"
            elif value == "级" and "证书等级" in left:
                kind = "grade"
            elif value == "年毕业于学校专业" and left == "毕业学校":
                kind = "school"
            elif value == "员工总人数：":
                left, kind = "员工总人数", "append"
            elif value and not re.fullmatch(r"[_＿　]{2,}", value):
                if not header and left in labels and value not in labels and source != "performances":
                    issues.append(f"「{left}」已有内容「{value[:40]}」，请核对原件")
                continue
            if header:
                left = _header(rows[:header], cell.col)
            if _SKIP.search(left) or any(next(cell.node.iter(qn(t)), None) is not None
                                         for t in ("w:drawing", "w:pict")):
                continue
            if not left:
                # Empty spacer columns occur between labelled regions in converted grids.
                if title in {"投标人基本情况表", "投标函附录"} and i+1 < len(row):
                    continue
                issues.append(f"第{r+1}行第{cell.col}列无字段名，请核对表头及用途")
                continue
            key = f"{prefix}.{r+1}.{cell.col}"
            ref = "" if header or source == "performances" else labels.get(left, "")
            if left == "投标总报价（元）":
                ref = "price"
            origin, default = ("", "") if source or header else lookup(
                profile, left, role, title == "投标人基本情况表")
            display = f"{role} · {left}" if role in _ROLE and left in _PERSON else left
            fields.append(dict(key=key, label=left, display=display, row=r+1, col=cell.col,
                               index=i, kind=kind, ref=ref, origin=origin, default=default,
                               required=left not in ("备注", "补充说明")))
    return dict(**grid.summary(), key=prefix, title=title, header=header, fields=fields,
                options=_suggestions(profile.get(source, []), source, fields) if source else [],
                issues=issues)


def bind(plan, values, fixed):
    errors = list(plan["issues"])
    active = {f["row"] for f in plan["fields"] if values.get(f["key"], "").strip()}
    if plan["header"] and not any(f["required"] and values.get(f["key"], "").strip() for f in plan["fields"]):
        errors.append("请填写至少一行已确认的数据")
    for f in plan["fields"]:
        value = fixed.get(f["ref"], "") if f["ref"] else values.get(f["key"], f["default"])
        value = str(value or "").strip()
        f["value"] = value
        before = len(errors)
        if not f["ref"] and f["required"] and not value and (not plan["header"] or f["row"] in active):
            errors.append(f"第{f['row']}行「{f['display']}」待确认")
        if value and (len(value) > 2000 or value in {"待填", "待确认", "待补"}):
            errors.append(f"第{f['row']}行「{f['display']}」内容无效，请核对")
        if f["kind"] == "school" and value and not re.fullmatch(r"\d{4}\|[^|]+\|[^|]+", value):
            errors.append("毕业学校请按 年份|学校|专业 填写")
        if f["kind"] == "money" and value and not re.fullmatch(r"\d{1,12}(?:\.\d{1,2})?", value):
            errors.append(f"「{f['display']}」请填写已确认的金额（元）")
        f["errors"] = errors[before:]
    return errors


def controls(form, doc, start, enabled):
    """Resolve applicability only against matching original body intervals."""
    sections = {s["bodyBlock"] - start: s for s in form.sections if s.get("bodyBlock")}
    inactive = False
    for block, node in enumerate(doc.element.body, 1):
        section = sections.get(block)
        title = section["bodyTitle"] if section else ""
        condition = section["applicability"] if section else ""
        if node.tag == qn("w:p") and not section:
            value = "".join(n.text or "" for n in node.iter(qn("w:t"))).strip()
            if re.fullmatch(r".{1,24}声明函[（(]如有[）)]", value):
                title, condition = value, "conditional"
        if condition:
            inactive = condition == "excluded"
            if condition == "conditional":
                key = f"{form.prefix}.s{block}"
                answer = enabled.get(key)
                form.conditions.append(dict(key=key, source=form.source, title=title, block=block))
                if answer not in ("yes", "no"):
                    form.pending.append((key, f"「{title}」请确认适用条件"))
                inactive = answer != "yes"
        if inactive:
            form.inactive.add(block)
    alternatives = [c for c in form.conditions if re.search("法定代表人身份证明|授权委托书", c["title"])]
    if len(alternatives) == 2 and any("或" in (s.get("notice") or {}).get("text", "")
                                     for s in form.sections if "授权委托书" in s.get("bodyTitle", "")):
        if not any(enabled.get(c["key"]) == "yes" for c in alternatives):
            form.pending.append((alternatives[0]["key"], "请根据签署人选择法定代表人身份证明或授权委托书"))
