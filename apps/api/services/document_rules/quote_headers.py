"""报价列角色与表头布局。这里只识别原表，默认模板和列宽由业务方决定。"""

from __future__ import annotations

import re
from dataclasses import dataclass

_NORM = re.compile(r"[\s/／（）()【】\[\]:：]")


def compact_header(text: object) -> str:
    return _NORM.sub("", str(text or "")).lower()


@dataclass(frozen=True)
class HeaderLayout:
    titles: tuple[str, ...]
    roles: tuple[str, ...]


def quote_role(cell: object) -> str | None:
    n = compact_header(cell)
    if not n:
        return None
    if n in {"序号", "编号", "no", "num"} or n.startswith("序号"):
        return "seq"
    if any(
        k in n
        for k in (
            "技术参数",
            "技术要求",
            "参数要求",
            "规格型号",
            "规格参数",
            "特征描述",
            "工作内容",
            "设备参数",
            "配置要求",
        )
    ):
        return "spec"
    if n in {"规格", "参数", "明细", "功率"} or n.endswith("明细"):
        return "spec"
    if n.startswith("额定功率"):
        return "spec"
    if "参数" in n and "单价" not in n and "合价" not in n:
        return "spec"
    if any(k in n for k in ("适用场景", "应用场景", "使用场景")):
        return "scene"
    if n in {"单位", "计量单位"} or (n.endswith("单位") and "招标" not in n and "采购" not in n):
        return "unit"
    if any(k in n for k in ("工程量", "数量")):
        return "qty"
    if any(k in n for k in ("成本价", "成本单价", "进货价", "采购价")):
        return "cost_price"
    if any(k in n for k in ("指导售价", "销售单价", "报价单价", "投标单价")):
        return "sell_price"
    if (
        any(k in n for k in ("综合单价", "不含税单价", "参考单价", "市场均价", "均价"))
        and "区间" not in n
    ):
        return "price"
    if "单价" in n and "区间" not in n:
        return "price"
    if "合价" in n or "总价" in n or n in {"金额"} or n.endswith("金额"):
        return "amount"
    if any(k in n for k in ("功能模块", "模块名称")) or n == "模块":
        return "name"
    if "子系统" in n:
        return "group"
    if n in {"系统", "类别", "分类"} or n.endswith("系统名称") or n.endswith("类别"):
        return "group"
    if n.endswith("系统") and "系数" not in n and "配置" not in n:
        return "group"
    if any(
        k in n
        for k in (
            "设备名称",
            "设备型号",
            "产品名称",
            "产品型号",
            "项目名称",
            "项目内容",
            "分项名称",
            "货物名称",
            "物料名称",
            "品名",
            "服务内容",
        )
    ):
        return "name"
    if n in {"设备", "名称", "项目", "货物", "物料"}:
        return "name"
    if n in {"备注", "说明"} or n.endswith("备注"):
        return "extra"
    return None


def classify_quote_headers(cells: list[object]) -> HeaderLayout | None:
    titles = trim_titles(cells)
    if len(titles) < 2:
        return None
    roles = [quote_role(title) or "extra" for title in titles]
    if "name" not in roles:
        for i in range(len(roles) - 1, -1, -1):
            if roles[i] == "group":
                roles[i] = "name"
                break
    if "name" not in roles:
        return None
    if not any(role in {"qty", "price", "amount"} for role in roles):
        return None
    return HeaderLayout(titles=titles, roles=tuple(roles))


def group_indexes(layout: HeaderLayout) -> list[int]:
    name_i = next((i for i, role in enumerate(layout.roles) if role == "name"), None)
    return [i for i, role in enumerate(layout.roles) if role == "group" and i != name_i]


def trim_titles(cells: list[object]) -> tuple[str, ...]:
    titles = [str(cell or "").strip() for cell in cells]
    while titles and not titles[-1]:
        titles.pop()
    while titles and not titles[0]:
        titles.pop(0)
    return tuple(titles)
