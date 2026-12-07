"""示例：使用 model_kit 精简建模工具构建 1F 光学装配车间模型。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from model_kit import Model  # noqa: E402


def build_workshop() -> Model:
    m = Model(
        id="OPT-ASM-2026",
        name="精密光学传感器洁净装配车间（1F）",
        client="某光电科技股份有限公司",
        revision="A",
        industry="精密光电传感器模组洁净制造（ISO 6 / 千级）",
        regulatory_bodies=["GB 50073 洁净厂房设计规范", "GB 50472 电子工业洁净厂房设计规范"],
        key_hazards=["微米级颗粒污染光学镜面", "静电击穿 CMOS 芯片", "空压机震动干扰六轴主动对准台"],
        mep_strategy="装配核心区采用 FFU+干盘管正压保护；空压真空与新风机组设于独立隔振机房 W-MEP",
        scope="1F 光学模组千级洁净装配、原料拆包、成品发运、废耗材独立外运与洁净空调/空压机房预留方案确认",
        out_of_scope=["FFU 水力与冷负荷详算", "防微振基础配筋详图", "施工算量报价"],
    )

    m.source_base(
        file="inputs/workshop_1F_base.dwg",
        floor="1F",
        note="副本实测首层地面荷载 5.0 kN/m²、厂房跨度 18000 mm 与结构图一致",
        sha256="a1b2c3d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef0",
        id="SRC-OPT-BASE",
    )

    m.role("operator", "装配与机房技术员", "person")
    m.role("parts", "光学镜片与电路套件", "item")
    m.role("module", "成品传感器模组", "item")
    m.role("scrap", "废包材与UV胶耗材", "item")

    m.zone("Z-ENTRY", "人员净化与风淋区", "换鞋、防静电更衣与风淋入区")
    m.zone("Z-CLEAN", "千级光学装配核心区", "光学对准贴合与封装测试")
    m.zone("Z-LOG", "物料拆包、发运与机电支撑区", "原料外清、成品打包、废料外运及隔振机房")

    m.exit("EXT-S", "厂区南门（安全出口）")
    m.exit("EXT-E", "东侧装卸月台（外运出口）")

    m.room(
        "W-LOCK", "更衣与风淋缓冲间", zone="Z-ENTRY",
        rect=(0, 0, 6000, 3000), target=18.0, target_note="按每班 12 人测算",
        wall="panel_50", roles=["operator"], function="防静电更衣与风淋", pressure=10,
    )
    m.room(
        "W-MEP", "新风空调与无油空压隔振机房", zone="Z-LOG",
        rect=(6000, 0, 10000, 3000), target=12.0, target_note="按千级车间新风与气源测算预留",
        wall="masonry_200", roles=["operator"], function="MAU新风除湿与真空空压站",
        pressure=0, through=False,
    )
    m.room(
        "W-ASM", "光学对准装配间", zone="Z-CLEAN",
        rect=(0, 3000, 10000, 9000), target=60.0, target_status="confirmed", target_source="SRC-OPT-BASE",
        wall="panel_75", roles=["operator", "parts", "module", "scrap"],
        function="镜片贴合与气密封装", hazard="clean_product", pressure=25, through=False,
        cleanliness={"value": "ISO 6", "status": "tentative", "note": "千级正压保护(+25Pa)"},
    )
    m.room(
        "W-UNPACK", "原料外清拆包间", zone="Z-LOG",
        poly=[[10000, 0], [16000, 0], [16000, 3000], [11000, 3000], [11000, 3800], [10000, 3800]],
        insert=[13000, 1500], target=18.0, target_note="含货架暂存",
        wall="panel_50", roles=["operator", "parts"], function="去除外纸箱并擦拭入窗", pressure=5,
    )
    m.room(
        "W-SHIP", "成品包装出货间", zone="Z-LOG",
        poly=[[10000, 3800], [11000, 3800], [11000, 3000], [16000, 3000], [16000, 6000], [10000, 6000]],
        insert=[13000, 4500], target=18.0, target_note="含出货栈板位",
        wall="panel_50", roles=["operator", "module"], function="防潮真空包装与发运", pressure=5,
    )
    m.room(
        "W-SCRAP", "废料收集独立外运间", zone="Z-LOG",
        rect=(10000, 6000, 16000, 9000), target=18.0, target_note="微负压排味，全程不与原料出货共道",
        wall="panel_50", roles=["operator", "scrap"], function="废胶管与擦拭布独立收集直通月台", pressure=-5,
    )

    m.door("D-W01", ("EXT-S", "W-LOCK"), (3000, 0), rot=0, width=1000, status="confirmed", source="SRC-OPT-BASE")
    m.door("D-W02", ("W-LOCK", "W-ASM"), (3000, 3000), rot=0, width=1600, kind="double_door", note="兼作大型六轴贴合机进场门(1400+150=1550mm)")
    m.door("D-W-MEP", ("EXT-S", "W-MEP"), (8000, 0), rot=0, width=1500, kind="double_door", swing=400, status="confirmed", source="SRC-OPT-BASE")
    m.door("D-W03", ("EXT-E", "W-UNPACK"), (16000, 1500), rot=90, width=1500, kind="double_door", swing=400, status="confirmed", source="SRC-OPT-BASE")
    m.door("PB-W-IN", ("W-UNPACK", "W-ASM"), (10000, 3400), rot=0, width=600, kind="passbox", direction="a_to_b", note="洁净传递窗")
    m.door("PB-W-OUT", ("W-ASM", "W-SHIP"), (10000, 4500), rot=0, width=600, kind="passbox", direction="a_to_b", note="成品传递窗")
    m.door("D-W04", ("W-SHIP", "EXT-E"), (16000, 4500), rot=90, width=1500, kind="double_door", swing=400, status="confirmed", source="SRC-OPT-BASE")
    m.door("PB-W-SCRAP", ("W-ASM", "W-SCRAP"), (10000, 7500), rot=0, width=600, kind="passbox", direction="a_to_b", note="排废单向窗")
    m.door("D-W05", ("W-SCRAP", "EXT-E"), (16000, 7500), rot=90, width=1000, swing=300, status="confirmed", source="SRC-OPT-BASE")

    m.equip(
        "EQ-ALIGN-01", "六轴主动对准贴合机", room="W-ASM", at=(5000, 6500),
        w=1800, d=1400, h=1900, status="confirmed", source="SRC-OPT-BASE", weight=1100,
        ship_size_mm={"w": 1800, "d": 1400, "h": 1900},
        delivery_exception={
            "condition": "须经厂商核实分模块进场尺寸、重量及组装条件，未确认前不可作为可进场结论",
            "issue": "ISS-DELIVERY",
        },
    )

    m.route("RT-OP-01", "staff", ["operator"], ["EXT-S", "W-LOCK", "W-ASM"], ["D-W01", "D-W02"], "装配员风淋入区", arrow=(3000, 2000, 90))
    m.route("RT-PART-01", "material", ["parts"], ["EXT-E", "W-UNPACK", "W-ASM"], ["D-W03", "PB-W-IN"], "光学套件拆包入窗", arrow=(12000, 1500, 180))
    m.route("RT-MOD-01", "product", ["module"], ["W-ASM", "W-SHIP", "EXT-E"], ["PB-W-OUT", "D-W04"], "成品模组独立出货", arrow=(12000, 4500, 0))
    m.route("RT-SCRAP-01", "waste", ["scrap"], ["W-ASM", "W-SCRAP", "EXT-E"], ["PB-W-SCRAP", "D-W05"], "废耗材经专用间直通月台，全程零共享段", arrow=(12000, 7500, 0))
    m.route("RT-EVAC-W", "evacuation", ["operator"], ["W-ASM", "W-LOCK", "EXT-S"], ["D-W02", "D-W01"], "人员紧急疏散", arrow=(2500, 1500, 270))

    m.step("PS-W01", "main", "光学镜片六轴主动对准贴合与气密封装", ["W-ASM"], note="ISO 6 正压防尘防静电")
    m.step("PS-W02", "support", "人员防静电更衣风淋与镜片套件外清拆包", ["W-LOCK", "W-UNPACK"], note="风淋吹淋除表面微粒")
    m.step("PS-W03", "storage", "成品模组防潮真空包装与栈板发运", ["W-SHIP"], note="独立发运间")
    m.step("PS-W04", "waste", "废UV胶管与无尘擦拭布独立收集外运", ["W-SCRAP"], note="全程独立出口直通装卸月台")
    m.step("PS-W05", "mep", "新风除湿空调与无油空压/真空隔振机房", ["W-MEP"], note="与精密对准间物理脱开防微振")

    m.issue(
        "ISS-DELIVERY", "装配设备进场拆分方案待确认", type="design", status="open",
        objects=["EQ-ALIGN-01"], handling="设备商提交运输拆分尺寸和装配顺序",
        close_condition="项目负责人复核运输各段净宽、净高与转角", owner="设备专业",
    )
    m.ledger("INP-W01", "核心装配需求", "client_specified", "1F 60 m² 千级光学传感器对准贴合车间", status="confirmed", source="SRC-OPT-BASE")
    m.ledger("INP-W02", "防微振隔振机房", "engineer_derived", "增设 12 m² 独立空压与新风隔振机房 W-MEP，与精密对准间物理脱开", basis_or_impact="防止无油空压机微振传导影响六轴主动光学对准精度")

    m.sizing_room("W-ASM", equipment=[{"equipment_id": "EQ-ALIGN-01", "name": "六轴主动对准贴合机", "w_mm": 1800, "d_mm": 1400, "ship_w_mm": 1400}])
    return m


def main() -> int:
    ap = argparse.ArgumentParser(description="用 model_kit 生成 workshop_1f 示例模型")
    ap.add_argument("-o", "--out", required=True, help="输出层目录")
    a = ap.parse_args()
    model_p, sizing_p = build_workshop().save(a.out)
    print(f"[build_model] model={model_p} sizing={sizing_p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
