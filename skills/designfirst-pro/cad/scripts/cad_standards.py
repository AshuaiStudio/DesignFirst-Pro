"""工程方案 CAD 制图标准字典与辅助算法。

包含：
1. 中文分类图层标准字典（2字大类-具体构造/材质/功能），默认细线不加粗；
2. 墙体构造厚度与材质纹理定义（彩钢板/保温库板/轻钢龙骨/砌体防火墙/玻璃隔断/防爆墙）；
3. 天正门窗代号格式化；
4. 7 类参数化设备原型识别；
5. A3 横版比例自动选型与动态图例过滤工具。
"""
from __future__ import annotations

import math

# (aci_color, pdf_rgb_0_1, linetype, plot_flag, default_on, description)
# 遵循：全图默认细线不加粗（lineweight=-3/Default，多段线宽=0）；白底彩色 PDF 清晰主次分明。
LAYER_CATALOG: dict[str, dict] = {
    "原建-建筑底图": {
        "aci": 252, "pdf_rgb": (0.68, 0.70, 0.72), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "原建筑外墙、柱网、电梯管井（置灰退底）",
    },
    "原建-轴网": {
        "aci": 251, "pdf_rgb": (0.76, 0.78, 0.80), "linetype": "CENTER",
        "plot": 1, "on": True, "desc": "原建筑定位轴网与轴号",
    },
    "隔墙-彩钢板50": {
        "aci": 7, "pdf_rgb": (0.10, 0.12, 0.15), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "50mm 厚机制洁净彩钢板隔墙（双细线）",
    },
    "隔墙-彩钢板75": {
        "aci": 7, "pdf_rgb": (0.10, 0.12, 0.15), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "75mm 厚高隔声洁净彩钢板隔墙（双细线）",
    },
    "隔墙-彩钢板100": {
        "aci": 7, "pdf_rgb": (0.10, 0.12, 0.15), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "100mm 厚高大空间洁净彩钢板隔墙（双细线）",
    },
    "隔墙-保温库板100": {
        "aci": 7, "pdf_rgb": (0.10, 0.12, 0.15), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "100mm 聚氨酯保温库板（低露点/气候室，双线+45°保温斜纹）",
    },
    "隔墙-保温库板150": {
        "aci": 7, "pdf_rgb": (0.10, 0.12, 0.15), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "150mm 深冷/极端温湿保温库板（双线+45°保温斜纹）",
    },
    "隔墙-轻钢龙骨墙": {
        "aci": 7, "pdf_rgb": (0.20, 0.22, 0.25), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "100mm 轻钢龙骨石膏/硅酸钙板隔墙（普通办公辅房）",
    },
    "隔墙-砌体防火墙": {
        "aci": 7, "pdf_rgb": (0.10, 0.12, 0.15), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "200mm 砌体耐火隔墙（机房/配电/气瓶间，双线+双斜砖纹）",
    },
    "隔墙-玻璃隔断": {
        "aci": 4, "pdf_rgb": (0.00, 0.48, 0.58), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "双层洁净安全玻璃隔断/参观视窗（三细线构造）",
    },
    "隔墙-防爆泄压墙": {
        "aci": 1, "pdf_rgb": (0.72, 0.16, 0.16), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "200mm 防爆抗爆泄压隔墙（危化/防爆工艺区）",
    },
    "隔墙-构造纹理": {
        "aci": 9, "pdf_rgb": (0.58, 0.62, 0.66), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "保温库板/砌体墙内部构造斜线填充",
    },
    "门窗-洁净平开门": {
        "aci": 4, "pdf_rgb": (0.00, 0.45, 0.58), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "钢制洁净平开门（单扇/子母/双扇，含90°开启弧及天正代号）",
    },
    "门窗-气密推拉门": {
        "aci": 4, "pdf_rgb": (0.00, 0.45, 0.58), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "电动/手动气密平移门",
    },
    "门窗-快速卷帘门": {
        "aci": 4, "pdf_rgb": (0.00, 0.45, 0.58), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "高速洁净/物流快速卷帘门",
    },
    "门窗-防火门": {
        "aci": 30, "pdf_rgb": (0.78, 0.34, 0.08), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "甲/乙/丙级防火门（FM代号）",
    },
    "门窗-普通门窗": {
        "aci": 4, "pdf_rgb": (0.12, 0.46, 0.58), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "普通建筑门、洞口与观察窗",
    },
    "门窗-传递窗": {
        "aci": 4, "pdf_rgb": (0.00, 0.45, 0.58), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "互锁/自净/VHP 传递窗（骑跨双线墙）",
    },
    "门窗-风淋货淋": {
        "aci": 4, "pdf_rgb": (0.00, 0.45, 0.58), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "人员风淋室与物料货淋室",
    },
    "设备-工艺核心": {
        "aci": 40, "pdf_rgb": (0.82, 0.42, 0.02), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "核心工艺机台、生物安全柜、生产装备",
    },
    "设备-实验台柜": {
        "aci": 140, "pdf_rgb": (0.14, 0.38, 0.64), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "实验边台、中央台、通风柜、更衣柜与洁净家具",
    },
    "设备-机电主机": {
        "aci": 150, "pdf_rgb": (0.12, 0.32, 0.58), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "空调箱、转轮除湿机、纯水主机、灭菌器等撬块设备",
    },
    "设备-操作检修区": {
        "aci": 9, "pdf_rgb": (0.62, 0.66, 0.70), "linetype": "DASHED",
        "plot": 1, "on": True, "desc": "设备前操作站位及后侧检修通道细虚线包络",
    },
    "标注-房间信息": {
        "aci": 7, "pdf_rgb": (0.10, 0.12, 0.15), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "房号、房名、净面积及按需有效环境参数",
    },
    "标注-压差梯度": {
        "aci": 82, "pdf_rgb": (0.08, 0.52, 0.28), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "正负压差梯度胶囊牌（正压翠绿 / 负压珊瑚红）",
    },
    "标注-洁净分区": {
        "aci": 254, "pdf_rgb": (0.88, 0.94, 0.96), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "洁净等级与功能分区标识",
    },
    "标注-尺寸": {
        "aci": 8, "pdf_rgb": (0.42, 0.46, 0.50), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "建筑45°短斜线尺寸标注（外围双道+走廊净宽）",
    },
    "流线-人员": {
        "aci": 140, "pdf_rgb": (0.10, 0.45, 0.82), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "操作人员、访客、维保流线（实线+燕尾箭头）",
    },
    "流线-物料": {
        "aci": 80, "pdf_rgb": (0.06, 0.56, 0.28), "linetype": "DASHED",
        "plot": 1, "on": True, "desc": "原辅料、样本、成品、设备搬运流线（虚线+箭头）",
    },
    "流线-污物": {
        "aci": 30, "pdf_rgb": (0.86, 0.26, 0.10), "linetype": "DASHDOT",
        "plot": 1, "on": True, "desc": "生物灭活废物、危废外运流线（点划线+箭头）",
    },
    "流线-疏散": {
        "aci": 92, "pdf_rgb": (0.04, 0.58, 0.48), "linetype": "DASHED",
        "plot": 1, "on": True, "desc": "紧急安全疏散路径",
    },
    "预留-二期空间": {
        "aci": 253, "pdf_rgb": (0.55, 0.58, 0.62), "linetype": "DASHED",
        "plot": 1, "on": True, "desc": "二期预留房间斜向虚线标识与预留设备位",
    },
    "图框-图签图例": {
        "aci": 7, "pdf_rgb": (0.12, 0.14, 0.18), "linetype": "Continuous",
        "plot": 1, "on": True, "desc": "A3横版标准图框、右侧动态表格图例与设计院图签",
    },
    "校验-净面积边界": {
        "aci": 6, "pdf_rgb": (0.75, 0.25, 0.75), "linetype": "Continuous",
        "plot": 0, "on": False, "desc": "隐藏不打印层，专供 readback_dxf.py 精确回读净面积",
    },
}

# 旧英文层名 -> 新中文层名兼容映射（供 readback_dxf 兼容历史 model.json）
LEGACY_LAYER_MAP: dict[str, set[str]] = {
    "A-ROOM-BNDY": {"校验-净面积边界", "A-ROOM-BNDY"},
    "A-ROOM-TAG": {"标注-房间信息", "A-ROOM-TAG"},
    "A-DOOR": {"门窗-洁净平开门", "门窗-气密推拉门", "门窗-快速卷帘门", "门窗-防火门", "门窗-普通门窗", "A-DOOR"},
    "A-PASSBOX": {"门窗-传递窗", "A-PASSBOX"},
    "A-EQPM": {"设备-工艺核心", "设备-实验台柜", "设备-机电主机", "A-EQPM"},
    "A-FLOW-STAFF": {"流线-人员", "A-FLOW-STAFF"},
    "A-FLOW-VISITOR": {"流线-人员", "A-FLOW-VISITOR"},
    "A-FLOW-MAINTENANCE": {"流线-人员", "A-FLOW-MAINTENANCE"},
    "A-FLOW-MATERIAL": {"流线-物料", "A-FLOW-MATERIAL"},
    "A-FLOW-SAMPLE": {"流线-物料", "A-FLOW-SAMPLE"},
    "A-FLOW-PRODUCT": {"流线-物料", "A-FLOW-PRODUCT"},
    "A-FLOW-EQUIPMENT": {"流线-物料", "A-FLOW-EQUIPMENT"},
    "A-FLOW-WASTE": {"流线-污物", "A-FLOW-WASTE"},
    "A-FLOW-EVAC": {"流线-疏散", "A-FLOW-EVAC"},
    "A-FLOW": {"流线-人员", "流线-物料", "流线-污物", "流线-疏散", "A-FLOW"},
    "A-TITLE": {"图框-图签图例", "A-TITLE"},
}

WALL_TYPES: dict[str, dict] = {
    "panel_50": {"layer": "隔墙-彩钢板50", "thickness": 50.0, "pattern": "solid", "label": "50mm 机制洁净彩钢板隔墙", "priority": 2},
    "panel_75": {"layer": "隔墙-彩钢板75", "thickness": 75.0, "pattern": "solid", "label": "75mm 机制洁净彩钢板隔墙", "priority": 3},
    "panel_100": {"layer": "隔墙-彩钢板100", "thickness": 100.0, "pattern": "solid", "label": "100mm 加厚洁净彩钢板隔墙", "priority": 4},
    "insulated_100": {"layer": "隔墙-保温库板100", "thickness": 100.0, "pattern": "insulation", "label": "100mm 聚氨酯保温库板隔墙", "priority": 6},
    "insulated_150": {"layer": "隔墙-保温库板150", "thickness": 150.0, "pattern": "insulation", "label": "150mm 深冷/低露点保温库板", "priority": 7},
    "stud_100": {"layer": "隔墙-轻钢龙骨墙", "thickness": 100.0, "pattern": "solid", "label": "100mm 轻钢龙骨石膏板隔墙", "priority": 1},
    "masonry_200": {"layer": "隔墙-砌体防火墙", "thickness": 200.0, "pattern": "masonry", "label": "200mm 砌体耐火隔墙", "priority": 8},
    "glass_partition": {"layer": "隔墙-玻璃隔断", "thickness": 50.0, "pattern": "glass", "label": "双层安全洁净玻璃隔断", "priority": 5},
    "blast_wall": {"layer": "隔墙-防爆泄压墙", "thickness": 200.0, "pattern": "blast", "label": "200mm 防爆泄压墙", "priority": 9},
}


def infer_room_wall_type(room: dict) -> str:
    """根据房间显式 wall_type 或行业工艺特征推断隔墙构造材质。"""
    wt = room.get("wall_type")
    if wt in WALL_TYPES:
        return wt
    rid = str(room.get("id", "")).upper()
    name = str(room.get("name", ""))
    cl = str((room.get("cleanliness") or {}).get("value") or "")
    dp = str((room.get("dew_point") or {}).get("value") or "")
    trh = str((room.get("temp_rh") or {}).get("value") or "")

    if any(k in name for k in ("防爆", "危化", "甲类")):
        return "blast_wall"
    if "气候" in name or "冷库" in name or "超低露点" in name or ("-" in dp and "℃" in dp) or ("-20" in trh or "-40" in trh):
        return "insulated_150" if ("-40" in dp or "-50" in dp or "-60" in dp or "-40" in trh) else "insulated_100"
    if any(k in name for k in ("机房", "配电", "气瓶", "空调机房", "空压")) or rid.startswith("M") or "MEP" in rid:
        return "masonry_200"
    if room.get("kind") == "room" and any(k in name for k in ("办公", "接待", "会议", "更鞋", "茶水")):
        return "stud_100"
    return "panel_50"


def resolve_room_tag_layer(room: dict | None = None) -> str:
    return "标注-房间信息"


def resolve_opening_layer(opening: dict) -> str:
    otype = opening.get("type", "door")
    sub = str(opening.get("subtype") or "").lower()
    name = str(opening.get("name") or "")
    if otype == "passbox":
        return "门窗-传递窗"
    if otype == "window":
        return "门窗-普通门窗"
    if opening.get("fire_rating") or "fm" in sub or "防火" in name:
        return "门窗-防火门"
    if "sliding" in sub or "推拉" in name or "平移" in name:
        return "门窗-气密推拉门"
    if otype == "roller_door" or "快速" in name or "卷帘" in name:
        return "门窗-快速卷帘门"
    if "风淋" in name or "货淋" in name:
        return "门窗-风淋货淋"
    return "门窗-洁净平开门"


def resolve_equip_layer(equip: dict) -> str:
    cat = str(equip.get("category") or "").lower()
    if cat in ("core", "process", "工艺核心"):
        return "设备-工艺核心"
    if cat in ("bench", "furniture", "台柜", "实验台柜"):
        return "设备-实验台柜"
    if cat in ("mep", "utility", "hvac", "机电主机"):
        return "设备-机电主机"
    name = str(equip.get("name") or "")
    if any(k in name for k in ("空调", "AHU", "MAU", "除湿", "冷机", "纯水", "空压", "真空泵", "灭菌器", "灭菌柜", "气瓶", "配电")):
        return "设备-机电主机"
    if any(k in name for k in ("边台", "中央台", "实验台", "天平台", "通风柜", "更衣柜", "货架", "洗手", "洁净柜", "工作台")):
        return "设备-实验台柜"
    return "设备-工艺核心"


def resolve_route_layer(category: str) -> str:
    c = (category or "").lower()
    if c in ("staff", "visitor", "maintenance"):
        return "流线-人员"
    if c in ("waste",):
        return "流线-污物"
    if c in ("evacuation",):
        return "流线-疏散"
    return "流线-物料"


def is_compatible_layer(expected_layer: str, actual_layer: str) -> bool:
    """检查实际 DXF 图层是否与 model.json 中预期图层兼容（支持旧英文层名映射到标准中文层）。"""
    if not expected_layer or not actual_layer:
        return True
    eu = expected_layer.upper()
    au = actual_layer.upper()
    if eu == au:
        return True
    mapped = LEGACY_LAYER_MAP.get(eu)
    if mapped and actual_layer in mapped:
        return True
    for old_k, new_set in LEGACY_LAYER_MAP.items():
        if expected_layer in new_set and (actual_layer in new_set or au == old_k):
            return True
    return False


def format_tangent_door_code(opening: dict) -> str:
    """生成天正标准门窗代号（如 M0921 / M1521 / FM1521乙 / QM1521 / KM2025 / PB0606）。"""
    if opening.get("door_code"):
        return str(opening["door_code"])
    w = int(round((opening.get("clear_width_target") or {}).get("value") or 900))
    h = int(round((opening.get("clear_height_mm") or (600 if opening.get("type") == "passbox" else 2100))))
    w_dm = max(1, int(round(w / 100.0)))
    h_dm = max(1, int(round(h / 100.0)))
    otype = opening.get("type", "door")
    sub = str(opening.get("subtype") or "").lower()
    name = str(opening.get("name") or "")

    if otype == "passbox":
        return f"PB{w_dm:02d}{h_dm:02d}"
    if otype == "window":
        return f"GC{w_dm:02d}12"
    if otype == "opening":
        return f"DK{w_dm:02d}{h_dm:02d}"
    fire = opening.get("fire_rating")
    if fire:
        return f"FM{w_dm:02d}{h_dm:02d}{fire}"
    if "sliding" in sub or "推拉" in name or "平移" in name:
        return f"QM{w_dm:02d}{h_dm:02d}"
    if otype == "roller_door" or "快速" in name or "卷帘" in name:
        return f"KM{w_dm:02d}{max(h_dm, 24):02d}"
    return f"M{w_dm:02d}{h_dm:02d}"


def detect_equip_archetype(equip: dict) -> str:
    """识别 7 类工业参数化设备绘图原型。"""
    arch = str(equip.get("archetype") or "").strip()
    valid = {
        "cabinet_front_op", "bench_storage", "chamber_pass",
        "rotary_cylindrical", "hvac_skid_unit", "production_line", "generic_precision",
    }
    if arch in valid:
        return arch
    name = str(equip.get("name") or "")
    if any(k in name for k in ("双扉", "传递", "风淋", "货淋", "冻干机")):
        return "chamber_pass"
    if any(k in name for k in ("安全柜", "超净", "通风柜", "手套箱", "隔离器", "PCR", "扩增仪", "培养箱")):
        return "cabinet_front_op"
    if any(k in name for k in ("发酵罐", "配液罐", "纯水罐", "储罐", "反应釜", "立式", "灭菌器", "灭菌锅", "离心机")):
        return "rotary_cylindrical"
    if any(k in name for k in ("空调", "AHU", "MAU", "除湿", "冷机", "纯水主机", "制水", "空压", "机组")):
        return "hvac_skid_unit"
    if any(k in name for k in ("涂布", "注液", "贴合", "对准", "产线", "湿法", "清洗线", "灌装", "SMT")):
        return "production_line"
    if any(k in name for k in ("边台", "中央台", "实验台", "天平台", "更衣柜", "货架", "桌", "冰箱", "工作台")):
        return "bench_storage"
    return "generic_precision"


STANDARD_SCALES = [25, 50, 75, 100, 125, 150, 200, 250, 300, 500]


def choose_drawing_scale(bbox_w_mm: float, bbox_h_mm: float) -> int:
    """根据含外尺寸链后的平面总包络自动选择 A3 横版最饱满的工程比例分母（1:S）。

    A3 = 420 x 297 mm，左侧主图区净可用幅面约 292 x 255 mm。
    """
    avail_w = 290.0
    avail_h = 252.0
    req = max(max(bbox_w_mm, 3000.0) / avail_w, max(bbox_h_mm, 2000.0) / avail_h)
    for s in STANDARD_SCALES:
        if s >= req:
            return s
    return int(math.ceil(req / 50.0) * 50)
