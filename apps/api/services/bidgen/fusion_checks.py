"""Structured preflight findings. Unknown template errors default to blocking both paths."""
from __future__ import annotations


from collections import defaultdict, deque


class Checklist:
    def __init__(self, archive):
        self.archive = archive
        self.items = []

    def add(self, field, reason, group="原件与标包", target="", severity="block"):
        location = self.archive if field == self.archive else f"{self.archive} · {field}"
        self.items.append(dict(message=f"{location}：{reason}", group=group, target=target, severity=severity))

    def grid(self, source, plan, errors):
        fields = defaultdict(deque)
        for field in plan["fields"]:
            for message in field.get("errors", []):
                fields[message].append(field)
        for error in errors:
            field = fields[error].popleft() if fields[error] else None
            group = "原表填报"
            if plan["title"] == "投标函附录" or field and field["kind"] == "money":
                group = "报价及商务"
            elif plan["title"] in ("施工设备表", "试验设备表", "劳动力计划表", "临时用地表"):
                group = "施工技术标"
            elif plan["title"] == "正文填报栏":
                group = "项目基本信息"
            target = "field:" + field["key"] if field else "grid:" + plan["key"]
            self.add(source, f"第{plan['block']}块「{plan['title']}」{error}", group, target,
                     "block" if error in plan["issues"] else "required")

    def finish(self, warnings):
        for warning in warnings:
            self.items.append(dict(message=warning, group="提醒事项", target="", severity="warning"))
        items = list({(x["message"], x["target"]): x for x in self.items}.values())
        errors = list(dict.fromkeys(x["message"] for x in items if x["severity"] != "warning"))
        return dict(checks=items, issues=errors, warnings=warnings,
                    canDraft=not any(x["severity"] == "block" for x in items),
                    status="blocked" if errors else "warning" if warnings else "ready")
