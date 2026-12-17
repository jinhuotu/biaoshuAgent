"""Editable, local suggestions for authorised technical response anchors only."""
import re
from api.services.bidgen.generic_writer import scoring_aspects

_STEPS = (
    ("施工方案|主要施工", "按施工图划分作业面，核对工序交接条件。每道工序先核查材料、机具和作业环境，再按交底要求实施，验收合格后移交下道工序。"),
    ("质量", "材料进场时逐批核查合格证明和复验记录。隐蔽工序在覆盖前留存实测记录，由质量负责人组织验收，对不合格项复检销项。"),
    ("安全", "作业前逐项辨识危险源，核实专项方案审批和班前交底记录。发现防护设施缺失时暂停相关作业，整改复查后恢复。"),
    ("文明|扬尘|环境", "划分堆料、运输和清洗区域，检查裸土覆盖、车辆冲洗和道路保洁。对巡查发现的扬尘问题记录责任区域和整改结果。"),
    ("网络计划|进度表", "按开工条件和工序依赖绘制进度网络，标记关键线路及交接节点。按实际完成量更新剩余工期并复核总工期。"),
    ("工期", "将合同工期分解到各作业面，按关键线路核对材料到场、机械进场与人员安排。节点偏差发生时分析影响工序并调整施工顺序。"),
    ("资源|设备|劳动力", "根据工作量和工序衔接编制进退场计划，开工前核对机械完好情况、操作资格与材料供应。按现场消耗和完成量调整后续投入。"),
    ("平面图", "核对施工边界、临时道路及接驳点，在总平面图中标示临时设施、加工区、仓储区和消防通道，分阶段复核运输流线。"),
    ("建造方式", "按施工图筛选适合预制或标准化加工的部位，先对样板进行尺寸和接口复核，通过验收后再确定推广范围。"),
    ("新工艺|BIM|新技术", "对拟采用的工艺进行适用性和施工风险评估，通过样板试验比较质量、工期和材料消耗，保留审批与验证记录。"),
    ("信息化|监控", "根据现场风险划分监测区域，记录采集位置、时间和责任岗位。异常数据经现场复核后派发整改任务，复查结果与原记录关联归档。"),
    ("风险", "按工序建立风险清单，列明触发条件、责任岗位和处置措施。现场条件变化时复核风险等级并更新应急交底。"),
)


def drafts(forms):
    result = {}
    for form in forms:
        for section in form.sections:
            if section["mode"] != "draft" or section["applicability"] == "excluded":
                continue
            for target in section.get("targets", []):
                if not target["anchor"]:
                    continue
                factor = target["factor"]
                lead = next((s for pattern, s in _STEPS if re.search(pattern, factor)), "")
                aspects = scoring_aspects(target["rule"])
                if aspects:
                    lead += "按工序分别核查" + "、".join(aspects[:6]) + "，记录检查结果和整改责任。"
                if not lead:
                    lead = f"针对{factor}，施工前复核图纸与现场条件，明确作业分工和交接标准。实施过程中按工序记录检查结果，对偏差逐项整改并复核。"
                if "资源" in factor or "设备" in factor:
                    for plan in form.plans:
                        if plan["title"] not in ("施工设备表", "试验设备表"):
                            continue
                        names = [f["value"] for f in plan["fields"] if "设备名称" in f["label"] and f.get("value")]
                        if names:
                            lead += f"按{plan['title']}核对" + "、".join(names) + "的进场和验收记录。"
                result[target["id"]] = lead
    return result
