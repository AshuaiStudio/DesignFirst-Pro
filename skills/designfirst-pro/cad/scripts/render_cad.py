"""设计院级参数化 CAD 绘图与多页彩色工程矢量 PDF 引擎。

核心能力：
  1. TrueType 扩展字体族写入（Microsoft YaHei XDATA），彻底杜绝 AutoCAD/天正打开变 ??? 问号；
  2. 房间文字字高严格跟随房间最大净空内接矩形动态自适应 + 智能分行 + 压差冗余去重，100% 不穿墙、不重叠；
  3. 双线构造隔墙自动合并去重、遇门窗传递窗精准打断封口；
  4. 天正标准门窗代号（置于门弧扇区内绝不压墙）+ 7 类工业参数化设备绘图；
  5. 正交走廊脊线分道流线（R=180 圆角过渡，绝不斜穿隔墙）；
  6. 选项 A 极简外围双道建筑尺寸链 + 走廊局部真实横截面净宽标注；
  7. 输出原生 AC1032 .dwg（本机 AutoCAD accoreconsole 自动转换）+ .dxf + 2 页内嵌雅黑字库的 A3 白底彩色矢量 .pdf。
"""
from __future__ import annotations

import argparse
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cad_standards import (  # noqa: E402
    LAYER_CATALOG,
    WALL_TYPES,
    choose_drawing_scale,
    detect_equip_archetype,
    format_tangent_door_code,
    infer_room_wall_type,
    resolve_equip_layer,
    resolve_opening_layer,
    resolve_room_tag_layer,
    resolve_route_layer,
)
from base_scene import import_base
from model_coverage import environment_rows, geometry_model
from edcad_common import TOOL_VERSION, dump_json, file_sha256, load_json, now_iso
from autocad_publish import find_accoreconsole, publish
from pdf_renderer import _page_layer_style, page_font_pack, A3_H_MM, A3_W_MM, VectorScene, write_vector_pdf  # noqa: E402


# ---------- 几何与文本度量工具 ----------

def _poly_area_signed(pts) -> float:
    s = 0.0
    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        s += x1 * y2 - x2 * y1
    return s / 2.0


def _poly_centroid(pts) -> tuple[float, float]:
    a = _poly_area_signed(pts)
    if abs(a) < 1e-6:
        return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)
    cx = cy = 0.0
    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        c = x1 * y2 - x2 * y1
        cx += (x1 + x2) * c
        cy += (y1 + y2) * c
    return cx / (6.0 * a), cy / (6.0 * a)


def _point_in_poly(x: float, y: float, pts) -> bool:
    inside = False
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            xin = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < xin:
                inside = not inside
    return inside


def _dist_point_to_seg(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> tuple[float, float]:
    vx, vy = x2 - x1, y2 - y1
    l2 = vx * vx + vy * vy
    if l2 < 1e-9:
        return math.hypot(px - x1, py - y1), 0.0
    t = ((px - x1) * vx + (py - y1) * vy) / l2
    tc = max(0.0, min(1.0, t))
    proj_x = x1 + tc * vx
    proj_y = y1 + tc * vy
    return math.hypot(px - proj_x, py - proj_y), t * math.sqrt(l2)


def _rot_pt(x: float, y: float, deg: float) -> tuple[float, float]:
    r = math.radians(deg)
    c, s = math.cos(r), math.sin(r)
    return x * c - y * s, x * s + y * c


def _short_label(text: str, max_len: int = 12) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"


def _em_width(text: str, narrow: bool = False) -> float:
    scale = 0.82 if narrow else 1.0
    w = sum(0.55 if ord(ch) < 128 else 0.95 for ch in text)
    return max(w * scale, 0.5)


def _clean_env_cleanliness(raw_cl: str | None, has_pressure: bool) -> str:
    """剔除仅重复描述正负压的冗余文案（如 '微正压(+15Pa档)'），只保留真正的洁净/受控等级。"""
    if not raw_cl:
        return ""
    s = str(raw_cl).split("（")[0].split("(")[0].strip()
    if has_pressure and s in ("微正压", "微负压", "负压", "正压", "受控微负压", "受控微正压", "负压排风", "正压保护"):
        return ""
    return s


# ---------- DXF 样式（含 AutoCAD TrueType XDATA 防问号）与图层初始化 ----------

def _setup_dxf_styles_and_linetypes(doc) -> None:
    doc.header["$LTSCALE"] = 1.0
    if "DASHED" not in doc.linetypes:
        doc.linetypes.add("DASHED", pattern=[300.0, 200.0, -100.0], description="Dashed __ __ __")
    if "CENTER" not in doc.linetypes:
        doc.linetypes.add("CENTER", pattern=[600.0, 400.0, -60.0, 80.0, -60.0], description="Center ____ _ ____")
    if "DASHDOT" not in doc.linetypes:
        doc.linetypes.add("DASHDOT", pattern=[450.0, 260.0, -60.0, 40.0, -60.0], description="Dashdot ___ . ___")

    # 关键修复：同时在 Standard 与 EDC_CN 写入 Microsoft YaHei 扩展字体数据 XDATA，杜绝 AutoCAD 退回 txt.shx 变 ???
    if "Standard" in doc.styles:
        std_st = doc.styles.get("Standard")
        std_st.dxf.font = "msyh.ttc"
        std_st.dxf.width = 0.90
        std_st.set_extended_font_data(family="Microsoft YaHei", italic=False, bold=False)

    if "EDC_CN" not in doc.styles:
        st_cn = doc.styles.add("EDC_CN", font="msyh.ttc")
    else:
        st_cn = doc.styles.get("EDC_CN")
        st_cn.dxf.font = "msyh.ttc"
    st_cn.dxf.width = 0.90
    st_cn.set_extended_font_data(family="Microsoft YaHei", italic=False, bold=False)

    if "EDC_DIM" not in doc.styles:
        st_dim = doc.styles.add("EDC_DIM", font="arial.ttf")
    else:
        st_dim = doc.styles.get("EDC_DIM")
        st_dim.dxf.font = "arial.ttf"
    st_dim.dxf.width = 0.80
    st_dim.set_extended_font_data(family="Arial", italic=False, bold=False)


def _ensure_layer(doc, name: str) -> None:
    if name in doc.layers:
        return
    meta = LAYER_CATALOG.get(name, {"aci": 7, "linetype": "Continuous", "plot": 1, "on": True})
    ltype = meta.get("linetype", "Continuous")
    if ltype not in doc.linetypes:
        ltype = "Continuous"
    lyr = doc.layers.add(name, color=meta.get("aci", 7), linetype=ltype)
    lyr.dxf.plot = int(meta.get("plot", 1))
    if not meta.get("on", True):
        lyr.off()


def _dxf_line(msp, doc, scene: VectorScene, layer: str, x1: float, y1: float, x2: float, y2: float,
              dashed: bool = False, dash: tuple[float, ...] | None = None,
              rgb: tuple[float, float, float] | None = None,
              width_pt: float = 0.40, pages: tuple[int, ...] = (1, 2)) -> None:
    _ensure_layer(doc, layer)
    attrs = {"layer": layer}
    if dashed and not LAYER_CATALOG.get(layer, {}).get("linetype", "").upper().startswith(("DASH", "CENT")):
        attrs["linetype"] = "DASHED"
    msp.add_line((x1, y1), (x2, y2), dxfattribs=attrs)
    scene.add_line(layer, x1, y1, x2, y2, rgb=rgb, dashed=dashed, dash=dash, width_pt=width_pt, pages=pages)


def _dxf_poly(msp, doc, scene: VectorScene, layer: str, pts: list[tuple[float, float]], closed: bool = False,
              dashed: bool = False, dash: tuple[float, ...] | None = None,
              rgb: tuple[float, float, float] | None = None,
              fill_rgb: tuple[float, float, float] | None = None,
              width_pt: float = 0.40, pages: tuple[int, ...] = (1, 2), dxf_only: bool = False) -> None:
    _ensure_layer(doc, layer)
    attrs = {"layer": layer, "const_width": 0.0}
    if dashed and not LAYER_CATALOG.get(layer, {}).get("linetype", "").upper().startswith(("DASH", "CENT")):
        attrs["linetype"] = "DASHED"
    entity = msp.add_lwpolyline([(p[0], p[1]) for p in pts], close=closed, dxfattribs=attrs)
    if not dxf_only:
        scene.add_polyline(layer, pts, closed=closed, rgb=rgb, fill_rgb=fill_rgb,
                           dashed=dashed, dash=dash, width_pt=width_pt, pages=pages)
    return entity


def _dxf_text(msp, doc, scene: VectorScene, layer: str, text: str, x: float, y: float, height: float,
              rotation: float = 0.0, align: str = "center", narrow: bool = False,
              rgb: tuple[float, float, float] | None = None,
              pages: tuple[int, ...] = (1, 2)) -> None:
    if not text:
        return
    _ensure_layer(doc, layer)
    pure_ascii = all(ord(c) < 128 for c in text)
    # 含任何中文字符或特殊符号（m²/℃/±）一律走 EDC_CN（微软雅黑），严禁交给纯英文 Arial 导致变问号
    if pure_ascii and narrow and "EDC_DIM" in doc.styles:
        style = "EDC_DIM"
        w_factor = 0.80
    else:
        style = "EDC_CN" if "EDC_CN" in doc.styles else "Standard"
        w_factor = 0.82 if narrow else 0.90

    from ezdxf.enums import TextEntityAlignment
    al_map = {
        "center": TextEntityAlignment.MIDDLE_CENTER,
        "left": TextEntityAlignment.MIDDLE_LEFT,
        "right": TextEntityAlignment.MIDDLE_RIGHT,
    }
    t = msp.add_text(
        text,
        dxfattribs={"layer": layer, "height": height, "rotation": rotation, "style": style, "width": w_factor},
    )
    t.set_placement((x, y), align=al_map.get(align, TextEntityAlignment.MIDDLE_CENTER))
    scene.add_text(layer, text, x, y, height, rotation_deg=rotation, align=align, rgb=rgb, narrow=narrow, pages=pages)
    return t


def _dxf_arc(msp, doc, scene: VectorScene, layer: str, cx: float, cy: float, r: float,
             start_deg: float, end_deg: float, dashed: bool = True,
             rgb: tuple[float, float, float] | None = None,
             width_pt: float = 0.30, pages: tuple[int, ...] = (1, 2)) -> None:
    _ensure_layer(doc, layer)
    attrs = {"layer": layer}
    if dashed:
        attrs["linetype"] = "DASHED"
    msp.add_arc((cx, cy), radius=r, start_angle=start_deg, end_angle=end_deg, dxfattribs=attrs)
    scene.add_arc(layer, cx, cy, r, start_deg, end_deg, rgb=rgb, dashed=dashed, width_pt=width_pt, pages=pages)


def _dxf_circle(msp, doc, scene: VectorScene, layer: str, cx: float, cy: float, r: float,
                dashed: bool = False, rgb: tuple[float, float, float] | None = None,
                fill_rgb: tuple[float, float, float] | None = None,
                width_pt: float = 0.35, pages: tuple[int, ...] = (1, 2)) -> None:
    _ensure_layer(doc, layer)
    attrs = {"layer": layer}
    if dashed:
        attrs["linetype"] = "DASHED"
    msp.add_circle((cx, cy), radius=r, dxfattribs=attrs)
    scene.add_circle(layer, cx, cy, r, rgb=rgb, fill_rgb=fill_rgb, dashed=dashed, width_pt=width_pt, pages=pages)


# ---------- 墙体提取、共墙合并与洞口打断 ----------

from spatial_geometry import _extract_wall_segments, net_spaces, swing_distances


def _draw_wall_subsegment(msp, doc, scene: VectorScene, x1: float, y1: float, x2: float, y2: float,
                          wt_key: str, cap_start: bool, cap_end: bool) -> None:
    wt = WALL_TYPES[wt_key]
    layer = wt["layer"]
    thick = wt["thickness"]
    pat = wt["pattern"]

    dx, dy = x2 - x1, y2 - y1
    L = math.hypot(dx, dy)
    if L < 5.0:
        return
    ux, uy = dx / L, dy / L
    nx, ny = -uy * (thick / 2.0), ux * (thick / 2.0)

    _dxf_line(msp, doc, scene, layer, x1 + nx, y1 + ny, x2 + nx, y2 + ny, width_pt=0.52)
    _dxf_line(msp, doc, scene, layer, x1 - nx, y1 - ny, x2 - nx, y2 - ny, width_pt=0.52)

    if cap_start:
        _dxf_line(msp, doc, scene, layer, x1 + nx, y1 + ny, x1 - nx, y1 - ny, width_pt=0.45)
    if cap_end:
        _dxf_line(msp, doc, scene, layer, x2 + nx, y2 + ny, x2 - nx, y2 - ny, width_pt=0.45)

    if pat == "glass":
        _dxf_line(msp, doc, scene, layer, x1, y1, x2, y2, width_pt=0.25)
    elif pat == "insulation":
        step = max(140.0, thick * 1.4)
        n_ticks = int(L // step)
        for i in range(1, n_ticks):
            s = i * step
            cx, cy = x1 + ux * s, y1 + uy * s
            _dxf_line(msp, doc, scene, "隔墙-构造纹理",
                      cx - ux * thick * 0.4 + nx * 0.85, cy - uy * thick * 0.4 + ny * 0.85,
                      cx + ux * thick * 0.4 - nx * 0.85, cy + uy * thick * 0.4 - ny * 0.85, width_pt=0.22)
    elif pat in ("masonry", "blast"):
        step = max(240.0, thick * 1.5)
        n_ticks = int(L // step)
        for i in range(1, n_ticks):
            s = i * step
            cx, cy = x1 + ux * s, y1 + uy * s
            for off in (-35.0, 35.0):
                _dxf_line(msp, doc, scene, "隔墙-构造纹理",
                          cx + ux * (off - thick * 0.35) + nx * 0.85, cy + uy * (off - thick * 0.35) + ny * 0.85,
                          cx + ux * (off + thick * 0.35) - nx * 0.85, cy + uy * (off + thick * 0.35) - ny * 0.85,
                          width_pt=0.22)


# ---------- 门窗、传递窗与 7 类参数化设备绘图 ----------

def _ensure_hidden_attrib_block(doc, name: str, attdefs: list[str]):
    if name in doc.blocks:
        return doc.blocks[name]
    blk = doc.blocks.new(name=name)
    for idx, tag in enumerate(attdefs):
        blk.add_attdef(tag=tag, insert=(0, -idx * 80), dxfattribs={"height": 60, "flags": 1})
    return blk


def _add_hidden_insert(msp, doc, block_name: str, layer: str, xy, rotation: float, attribs: dict[str, str]):
    _ensure_layer(doc, layer)
    ins = msp.add_blockref(block_name, (xy[0], xy[1]), dxfattribs={"layer": layer, "rotation": rotation})
    ins.add_auto_attribs(attribs)
    return ins


def _upright_deg(deg: float) -> float:
    d = deg % 180.0
    return d if d <= 90.0 else d - 180.0


def _draw_opening_geometry(
    msp, doc, scene: VectorScene,
    opening: dict, cx: float, cy: float, wall_deg: float, swing_sign: float,
    layer: str, blk, insert_rot: float, wall_thick: float,
    dxf_mut_missing_swing: bool = False,
):
    otype = opening.get("type", "door")
    w = float((opening.get("clear_width_target") or {}).get("value") or (600.0 if otype == "passbox" else 900.0))
    candidate = opening.get("construction_state") == "candidate_tbd"
    code = format_tangent_door_code(opening) + (" 待核" if candidate else "")
    # 门窗代号采用精致天正构件字高（跟随洞口尺寸，绝不喧宾夺主或压墙）
    txt_h = max(95.0, min(122.0, w * 0.13))
    txt_deg = _upright_deg(wall_deg)

    def to_world(lx: float, ly: float) -> tuple[float, float]:
        rx, ry = _rot_pt(lx, ly, wall_deg)
        return cx + rx, cy + ry

    def to_blk(lx: float, ly: float) -> tuple[float, float]:
        return _rot_pt(lx, ly, wall_deg - insert_rot)

    def emit_line(lx1, ly1, lx2, ly2, dashed=False, width_pt=0.38):
        p1, p2 = to_world(lx1, ly1), to_world(lx2, ly2)
        b1, b2 = to_blk(lx1, ly1), to_blk(lx2, ly2)
        dashed = dashed or candidate
        attrs = {"layer": layer}
        if dashed:
            attrs["linetype"] = "DASHED"
        blk.add_line(b1, b2, dxfattribs=attrs)
        scene.add_line(layer, p1[0], p1[1], p2[0], p2[1], dashed=dashed, width_pt=width_pt)

    def emit_poly(lpts, closed=True, dashed=False, width_pt=0.38):
        wpts = [to_world(x, y) for x, y in lpts]
        bpts = [to_blk(x, y) for x, y in lpts]
        dashed = dashed or candidate
        attrs = {"layer": layer, "const_width": 0.0}
        if dashed:
            attrs["linetype"] = "DASHED"
        blk.add_lwpolyline(bpts, close=closed, dxfattribs=attrs)
        scene.add_polyline(layer, wpts, closed=closed, dashed=dashed, width_pt=width_pt)

    def emit_arc(lx, ly, r, a1, a2, dashed=True):
        wc = to_world(lx, ly)
        bc = to_blk(lx, ly)
        wa1, wa2 = (a1 + wall_deg) % 360.0, (a2 + wall_deg) % 360.0
        ba1, ba2 = (a1 + wall_deg - insert_rot) % 360.0, (a2 + wall_deg - insert_rot) % 360.0
        blk.add_arc(bc, radius=r, start_angle=ba1, end_angle=ba2, dxfattribs={"layer": layer, "linetype": "DASHED"})
        scene.add_arc(layer, wc[0], wc[1], r, wa1, wa2, dashed=dashed, width_pt=0.28)

    ht = max(25.0, wall_thick / 2.0)

    if otype == "passbox":
        box_d = max(440.0, wall_thick + 300.0)
        hd = box_d / 2.0
        emit_poly([(-w / 2, -hd), (w / 2, -hd), (w / 2, hd), (-w / 2, hd)], closed=True)
        emit_poly([(-w / 2 + 38, -hd + 38), (w / 2 - 38, -hd + 38), (w / 2 - 38, hd - 38), (-w / 2 + 38, hd - 38)], closed=True)
        emit_line(-w / 2 + 38, -hd + 38, w / 2 - 38, hd - 38, dashed=True, width_pt=0.24)
        emit_line(-w / 2 + 38, hd - 38, w / 2 - 38, -hd + 38, dashed=True, width_pt=0.24)
        tx, ty = to_world(0.0, hd + 115.0)
        _dxf_text(msp, doc, scene, layer, code, tx, ty, 100.0, rotation=txt_deg, narrow=True, pages=(1,))
        return

    if otype == "window":
        emit_line(-w / 2, -ht, w / 2, -ht)
        emit_line(-w / 2, ht, w / 2, ht)
        emit_line(-w / 2, 0, w / 2, 0, width_pt=0.25)
        tx, ty = to_world(0, ht + 110.0)
        _dxf_text(msp, doc, scene, layer, code, tx, ty, 100.0, rotation=txt_deg, narrow=True, pages=(1,))
        return

    if otype == "opening":
        emit_line(-w / 2, -ht, -w / 2, ht)
        emit_line(w / 2, -ht, w / 2, ht)
        emit_line(-w / 2, 0, w / 2, 0, dashed=True, width_pt=0.25)
        return

    sub = str(opening.get("subtype") or "").lower()
    name = str(opening.get("name") or "")
    jamb = 40.0
    emit_poly([(-w / 2 - jamb, -ht - 10), (-w / 2, -ht - 10), (-w / 2, ht + 10), (-w / 2 - jamb, ht + 10)])
    emit_poly([(w / 2, -ht - 10), (w / 2 + jamb, -ht - 10), (w / 2 + jamb, ht + 10), (w / 2, ht + 10)])

    if "sliding" in sub or "推拉" in name or "平移" in name:
        emit_poly([(-w / 2, ht + 15), (w / 2, ht + 15), (w / 2, ht + 55), (-w / 2, ht + 55)])
        emit_line(-w * 0.85, ht + 35, w * 0.55, ht + 35, dashed=True, width_pt=0.25)
        tx, ty = to_world(0, ht + 155.0)
        _dxf_text(msp, doc, scene, layer, code, tx, ty, txt_h, rotation=txt_deg, narrow=True, pages=(1,))
        return

    if otype == "roller_door" or "快速" in name or "卷帘" in name:
        emit_poly([(-w / 2, -ht - 28), (w / 2, -ht - 28), (w / 2, ht + 28), (-w / 2, ht + 28)], dashed=True)
        emit_line(-w / 2, 0, w / 2, 0, width_pt=0.45)
        tx, ty = to_world(0, ht + 145.0)
        _dxf_text(msp, doc, scene, layer, code, tx, ty, txt_h, rotation=txt_deg, narrow=True, pages=(1,))
        return

    leaf_t = 38.0
    sgn = 1.0 if swing_sign >= 0 else -1.0
    if otype == "double_door":
        lw1 = lw2 = w / 2.0
        emit_poly([(-w / 2, 0), (-w / 2 + leaf_t, 0), (-w / 2 + leaf_t, sgn * lw1), (-w / 2, sgn * lw1)])
        emit_poly([(w / 2 - leaf_t, 0), (w / 2, 0), (w / 2, sgn * lw2), (w / 2 - leaf_t, sgn * lw2)])
        if sgn > 0:
            emit_arc(-w / 2, 0, lw1, 0, 90)
            emit_arc(w / 2, 0, lw2, 90, 180)
        else:
            emit_arc(-w / 2, 0, lw1, 270, 360)
            emit_arc(w / 2, 0, lw2, 180, 270)
        lbl_lx, lbl_ly = 0.0, sgn * max(lw1 * 0.42, 240.0)
    elif w > 1050.0 and ("子母" in name or sub == "mother_child" or w <= 1350.0):
        lw1 = w - 300.0
        lw2 = 300.0
        emit_poly([(-w / 2, 0), (-w / 2 + leaf_t, 0), (-w / 2 + leaf_t, sgn * lw1), (-w / 2, sgn * lw1)])
        emit_poly([(w / 2 - leaf_t, 0), (w / 2, 0), (w / 2, sgn * lw2), (w / 2 - leaf_t, sgn * lw2)])
        if sgn > 0:
            emit_arc(-w / 2, 0, lw1, 0, 90)
            emit_arc(w / 2, 0, lw2, 90, 180)
        else:
            emit_arc(-w / 2, 0, lw1, 270, 360)
            emit_arc(w / 2, 0, lw2, 180, 270)
        lbl_lx, lbl_ly = -w * 0.08, sgn * max(lw1 * 0.38, 250.0)
    else:
        emit_poly([(-w / 2, 0), (-w / 2 + leaf_t, 0), (-w / 2 + leaf_t, sgn * w), (-w / 2, sgn * w)])
        if sgn > 0:
            emit_arc(-w / 2, 0, w, 0, 90)
        else:
            emit_arc(-w / 2, 0, w, 270, 360)
        # 门代号稳放在门自身 90° 开启扇形净区内，彻底避开墙体双线！
        lbl_lx, lbl_ly = -w * 0.06, sgn * max(w * 0.38, 260.0)

    tx, ty = to_world(lbl_lx, lbl_ly)
    _dxf_text(msp, doc, scene, layer, code, tx, ty, txt_h, rotation=txt_deg, narrow=True, pages=(1,))

    if opening.get("interlock") and not dxf_mut_missing_swing:
        ix, iy = to_world(w / 2 - 95.0, sgn * 140.0)
        ir = 75.0
        _dxf_circle(msp, doc, scene, layer, ix, iy, ir, fill_rgb=(1.0, 1.0, 1.0), width_pt=0.30)
        _dxf_text(msp, doc, scene, layer, "互", ix, iy, 88.0, rotation=0.0)


def _draw_equipment_item(msp, doc, scene: VectorScene, eq: dict) -> None:
    cad = eq.get("cad") or {}
    ins_xy = cad.get("insert")
    if not ins_xy:
        return
    cx, cy = float(ins_xy[0]), float(ins_xy[1])
    rot = float(cad.get("rotation", 0.0))
    sv = (eq.get("size_target") or {}).get("value") or {}
    w = float(sv.get("w") or 1200.0)
    d = float(sv.get("d") or 800.0)
    hw, hd = w / 2.0, d / 2.0

    layer = resolve_equip_layer(eq)
    arch = detect_equip_archetype(eq)

    blk_name = f"EDC_EQUIP__{eq['id']}"
    blk = _ensure_hidden_attrib_block(doc, blk_name, ["ID"])

    def to_world(lx: float, ly: float) -> tuple[float, float]:
        rx, ry = _rot_pt(lx, ly, rot)
        return cx + rx, cy + ry

    def w_poly(lpts, lyr=layer, closed=True, dashed=False, width_pt=0.40, pages=(1, 2)):
        pts = [to_world(x, y) for x, y in lpts]
        attrs = {"layer": lyr, "const_width": 0.0}
        if dashed:
            attrs["linetype"] = "DASHED"
        blk.add_lwpolyline([(x, y) for x, y in lpts], close=closed, dxfattribs=attrs)
        scene.add_polyline(lyr, pts, closed=closed, dashed=dashed, width_pt=width_pt, pages=pages)

    def w_line(x1, y1, x2, y2, lyr=layer, dashed=False, width_pt=0.32, pages=(1, 2)):
        p1, p2 = to_world(x1, y1), to_world(x2, y2)
        attrs = {"layer": lyr}
        if dashed:
            attrs["linetype"] = "DASHED"
        blk.add_line((x1, y1), (x2, y2), dxfattribs=attrs)
        scene.add_line(lyr, p1[0], p1[1], p2[0], p2[1], dashed=dashed, width_pt=width_pt, pages=pages)

    def w_circle(lx, ly, r, lyr=layer, dashed=False, width_pt=0.35):
        wc = to_world(lx, ly)
        attrs = {"layer": lyr}
        if dashed:
            attrs["linetype"] = "DASHED"
        blk.add_circle((lx, ly), radius=r, dxfattribs=attrs)
        scene.add_circle(lyr, wc[0], wc[1], r, dashed=dashed, width_pt=width_pt)

    outline = eq.get("footprint")
    w_poly(outline if isinstance(outline,list) else [(-hw,-hd),(hw,-hd),(hw,hd),(-hw,hd)],closed=True,width_pt=0.45)

    op_zone = "设备-操作检修区"
    _ensure_layer(doc, op_zone)
    if arch == "cabinet_front_op":
        ins = min(38.0, w * 0.05, d * 0.05)
        w_poly([(-hw + ins, -hd + ins), (hw - ins, -hd + ins), (hw - ins, hd - ins), (-hw + ins, hd - ins)], width_pt=0.25)
        w_line(-hw + ins, -hd + 85.0, hw - ins, -hd + 85.0, width_pt=0.26)
        # 排风口移至右上角，彻底让出中部文字净空
        cr = min(75.0, d * 0.11)
        w_circle(hw - ins - cr * 1.4, hd - ins - cr * 1.3, cr, width_pt=0.26)
        op_d = float(eq.get("op_front_mm") or 850.0)
        _dxf_poly(msp, doc, scene, op_zone,
                  [to_world(-hw, -hd - op_d), to_world(hw, -hd - op_d), to_world(hw, -hd), to_world(-hw, -hd)],
                  closed=True, dashed=True, width_pt=0.24, pages=(1,))
    elif arch == "bench_storage":
        w_line(-hw, hd - min(160.0, d * 0.22), hw, hd - min(160.0, d * 0.22), width_pt=0.25)
        _dxf_poly(msp, doc, scene, op_zone,
                  [to_world(-hw, -hd - 750.0), to_world(hw, -hd - 750.0), to_world(hw, -hd), to_world(-hw, -hd)],
                  closed=True, dashed=True, width_pt=0.24, pages=(1,))
    elif arch == "chamber_pass":
        ins = min(50.0, w * 0.07, d * 0.07)
        w_poly([(-hw + ins, -hd + ins), (hw - ins, -hd + ins), (hw - ins, hd - ins), (-hw + ins, hd - ins)], width_pt=0.25)
        _dxf_poly(msp, doc, scene, op_zone,
                  [to_world(-hw, -hd - 750.0), to_world(hw, -hd - 750.0), to_world(hw, -hd), to_world(-hw, -hd)],
                  closed=True, dashed=True, width_pt=0.24, pages=(1,))
    elif arch == "rotary_cylindrical":
        r = max(110.0, min(hw, hd) - 38.0)
        w_circle(0.0, 0.0, r, width_pt=0.38)
        w_circle(0.0, 0.0, r * 0.78, dashed=True, width_pt=0.22)
        _dxf_poly(msp, doc, scene, op_zone,
                  [to_world(-hw, -hd - 800.0), to_world(hw, -hd - 800.0), to_world(hw, -hd), to_world(-hw, -hd)],
                  closed=True, dashed=True, width_pt=0.24, pages=(1,))
    elif arch == "hvac_skid_unit":
        x_s1 = -hw + w * 0.30
        x_s2 = -hw + w * 0.65
        w_line(x_s1, -hd, x_s1, hd, width_pt=0.26)
        w_line(x_s2, -hd, x_s2, hd, width_pt=0.26)
        fr = min(d * 0.32, w * 0.13)
        w_circle((x_s2 + hw) / 2.0, 0.0, fr, width_pt=0.28)
        _dxf_poly(msp, doc, scene, op_zone,
                  [to_world(-hw, -hd - 600.0), to_world(hw, -hd - 600.0), to_world(hw, -hd), to_world(-hw, -hd)],
                  closed=True, dashed=True, width_pt=0.24, pages=(1,))
    elif arch == "production_line":
        n_seg = max(2, min(6, int(w // 1000)))
        for i in range(1, n_seg):
            sx = -hw + w * i / n_seg
            w_line(sx, -hd, sx, hd, width_pt=0.25)
        _dxf_poly(msp, doc, scene, op_zone,
                  [to_world(-hw, -hd - 800.0), to_world(hw, -hd - 800.0), to_world(hw, -hd), to_world(-hw, -hd)],
                  closed=True, dashed=True, width_pt=0.24, pages=(1,))
    else:
        ins = min(35.0, w * 0.06, d * 0.06)
        w_poly([(-hw + ins, -hd + ins), (hw - ins, -hd + ins), (hw - ins, hd - ins), (-hw + ins, hd - ins)], width_pt=0.25)

    _add_hidden_insert(msp, doc, blk_name, layer, (cx, cy), rot, {"ID": eq["id"]})

    # 设备内自适应字高（严格限制在设备外框 78% 净宽内，绝不溢出）
    long_vertical = d > w * 1.25
    txt_rot = 90.0 if long_vertical else _upright_deg(rot)
    span_len = d if long_vertical else w
    span_cross = w if long_vertical else d
    short_nm = _short_label(eq.get("name", eq["id"]).split("（")[0], 8)
    dim_lbl = f"{int(w)}×{int(d)}"
    max_em = max(_em_width(short_nm), _em_width(dim_lbl, narrow=True))
    txt_h = max(72.0, min(125.0, (span_len * 0.78) / max_em, span_cross * 0.24))

    off_n = txt_h * 0.65
    p_top = to_world(0.0, off_n) if not long_vertical else to_world(-off_n, 0.0)
    p_bot = to_world(0.0, -off_n) if not long_vertical else to_world(off_n, 0.0)
    _dxf_text(msp, doc, scene, layer, short_nm, p_top[0], p_top[1], txt_h, rotation=txt_rot, pages=(1,))
    _dxf_text(msp, doc, scene, layer, dim_lbl, p_bot[0], p_bot[1], txt_h * 0.85, rotation=txt_rot, narrow=True, pages=(1,))


# ---------- 房间最大净空内接矩形搜索与房间自适应字高排版 ----------

def _find_best_clear_rect(
    room: dict,
    eq_boxes: list[tuple[float, float, float, float]],
    door_zones: list[tuple[float, float, float]],
) -> tuple[float, float, float, float]:
    """在任意正交房间/L形走廊内搜索避开设备与门扇扫掠区的最佳净空内接矩形 (cx, cy, clear_w, clear_h)。"""
    bnd = room.get("_net_boundary") or (room.get("cad") or {}).get("boundary") or []
    ins = (room.get("cad") or {}).get("insert") or [0.0, 0.0]
    if len(bnd) < 3:
        return float(ins[0]), float(ins[1]), 2400.0, 2000.0

    # 将落在本房间内部的门扇扫掠圆转为避让盒
    door_boxes: list[tuple[float, float, float, float]] = []
    for dx, dy, dr in door_zones:
        if _point_in_poly(dx, dy, bnd):
            door_boxes.append((dx - dr * 0.75, dy - dr * 0.75, dx + dr * 0.75, dy + dr * 0.75))

    def _search(obs_boxes: list[tuple[float, float, float, float]]):
        xs = sorted({round(float(p[0]), 1) for p in bnd})
        ys = sorted({round(float(p[1]), 1) for p in bnd})
        for ex0, ey0, ex1, ey1 in obs_boxes:
            for vx in (ex0 - 100.0, ex1 + 100.0):
                if xs[0] < vx < xs[-1]:
                    xs.append(round(vx, 1))
            for vy in (ey0 - 100.0, ey1 + 100.0):
                if ys[0] < vy < ys[-1]:
                    ys.append(round(vy, 1))
        xs = sorted(set(xs))
        ys = sorted(set(ys))
        nx, ny = len(xs) - 1, len(ys) - 1
        if nx <= 0 or ny <= 0:
            return None

        valid = [[False] * ny for _ in range(nx)]
        for i in range(nx):
            for j in range(ny):
                mx, my = (xs[i] + xs[i + 1]) / 2.0, (ys[j] + ys[j + 1]) / 2.0
                if not _point_in_poly(mx, my, bnd):
                    continue
                blocked = False
                for ex0, ey0, ex1, ey1 in obs_boxes:
                    if not (xs[i + 1] <= ex0 - 80.0 or xs[i] >= ex1 + 80.0 or ys[j + 1] <= ey0 - 80.0 or ys[j] >= ey1 + 80.0):
                        blocked = True
                        break
                if not blocked:
                    valid[i][j] = True

        b_score = -1e18
        b_rect = None
        for i0 in range(nx):
            for i1 in range(i0, nx):
                for j0 in range(ny):
                    if not valid[i1][j0]:
                        continue
                    for j1 in range(j0, ny):
                        ok = True
                        for ii in range(i0, i1 + 1):
                            if not valid[ii][j1]:
                                ok = False
                                break
                        if not ok:
                            break
                        rw = xs[i1 + 1] - xs[i0]
                        rh = ys[j1 + 1] - ys[j0]
                        if rw < 1200.0 or rh < 1000.0:
                            continue
                        cx = (xs[i0] + xs[i1 + 1]) / 2.0
                        cy = (ys[j0] + ys[j1 + 1]) / 2.0
                        # 房间牌有效排版容量封顶（防超长走廊选出 20m×1m 的门顶窄条导致字变小或蹭门弧）
                        eff_w = min(rw, 3800.0)
                        eff_h = min(rh, 3000.0)
                        short_s = min(eff_w, eff_h)
                        # 轻微向房间几何中心收敛，避免相同净空时贴死一端角落
                        dist_pen = (abs(cx - float(ins[0])) + abs(cy - float(ins[1]))) * 0.015
                        sc = short_s * 2.4 + eff_w * 0.45 + eff_h * 0.45 + min(rw, 6000.0) * 0.04 - dist_pen
                        if sc > b_score:
                            b_score = sc
                            b_rect = (cx, cy, rw, rh)
        return b_rect

    # 优先同时避开设备与门扇扫掠区；若扣门弧后净空不足则收缩门避让半径再试，最后回退仅避设备
    res = _search(eq_boxes + door_boxes)
    if res is not None and res[2] >= 1500.0 and res[3] >= 1300.0:
        return res
    tight_door_boxes = [((x0 + x1) / 2 - (x1 - x0) * 0.32, (y0 + y1) / 2 - (y1 - y0) * 0.32,
                         (x0 + x1) / 2 + (x1 - x0) * 0.32, (y0 + y1) / 2 + (y1 - y0) * 0.32)
                        for x0, y0, x1, y1 in door_boxes]
    res_tight = _search(eq_boxes + tight_door_boxes)
    if res_tight is not None and res_tight[2] >= 1350.0 and res_tight[3] >= 1150.0:
        return res_tight
    res2 = _search(eq_boxes)
    if res2 is not None:
        return res2
    xs0 = sorted({round(float(p[0]), 1) for p in bnd})
    ys0 = sorted({round(float(p[1]), 1) for p in bnd})
    return float(ins[0]), float(ins[1]), xs0[-1] - xs0[0], ys0[-1] - ys0[0]


def _draw_room_info_card(
    msp, doc, scene: VectorScene, room: dict, area_val: float,
    clear_rect: tuple[float, float, float, float],
    leader_to: tuple[float, float] | None,
) -> None:
    """按房间实际净空尺寸动态缩放字高与智能拆行，确保文字 100% 稳居室内不穿墙、不重叠。"""
    layer = resolve_room_tag_layer(room)
    cx, cy, clear_w, clear_h = clear_rect

    p_val = room.get("pressure_regime")
    has_pressure = isinstance(p_val, (int, float)) and p_val != 0

    cl_clean = _clean_env_cleanliness((room.get("cleanliness") or {}).get("value"), has_pressure)
    dp = (room.get("dew_point") or {}).get("value")
    trh = (room.get("temp_rh") or {}).get("value")

    env_parts = []
    if cl_clean:
        env_parts.append(cl_clean)
    if dp:
        env_parts.append(f"Dp{dp}")
    if trh:
        env_parts.append(str(trh))

    clean_name = room.get("name", "").split("（")[0].strip()
    rid = room["id"]

    # 根据房间净宽智能决定拆行：窄房间把编号和房名拆成两行，绝不一字长蛇撞穿墙壁！
    if clear_w < 4300.0 or (len(rid) + len(clean_name) > 9):
        title_lines = [rid, clean_name]
    else:
        title_lines = [f"{rid} {clean_name}"]

    area_line = f"轴线{room.get('_axis_area',0):.1f} / 净{room.get('_net_area',0):.1f}m²" + (f" | {' '.join(env_parts)}" if env_parts else "")
    all_lines = title_lines + [area_line]

    # 严格跟随房间净空尺寸计算字高
    span_min = min(clear_w, clear_h)
    h_ideal = max(105.0, min(225.0, span_min * 0.080))
    avail_w = max(360.0, clear_w - 480.0)
    avail_h = max(320.0, clear_h - 420.0)

    max_em = max(_em_width(ln) for ln in all_lines)
    if has_pressure:
        p_str_tmp = f"+{int(p_val)}Pa" if p_val > 0 else f"{int(p_val)}Pa"
        max_em = max(max_em, _em_width(p_str_tmp, narrow=True) + 1.4)

    n_title = len(title_lines)
    # 留足舒适行距呼吸感：标题行(1.0) + 其余标题行(1.42) + 面积副行(1.36) + 压差胶囊(1.48)
    total_h_factor = 1.0 + (n_title - 1) * 1.42 + 1.36 + (1.48 if has_pressure else 0.0)

    h_name = min(h_ideal, avail_w / max_em, avail_h / total_h_factor)

    tx, ty = cx, cy
    def label(*args, **kwargs):
        ent = _dxf_text(msp, doc, scene, *args, **kwargs)
        if ent is not None:
            ent.set_xdata("EDCAD_ROOM_ID", [(1000,rid)])
    h_sub = h_name * 0.80
    step_title = h_name * 1.42
    step_sub = h_name * 1.36
    step_pill = h_name * 1.48

    # 垂直居中排布各行
    block_total_h = (n_title - 1) * step_title + step_sub + (step_pill if has_pressure else 0.0)
    top_y = ty + block_total_h / 2.0

    cur_y = top_y
    for idx, tln in enumerate(title_lines):
        # 若拆为两行，房号用 0.86 倍稍收紧凑，房名主显
        lh = h_name * (0.86 if (n_title > 1 and idx == 0) else 1.0)
        label(layer, tln, tx, cur_y, lh)
        cur_y -= step_title if idx < n_title - 1 else step_sub

    # 面积与有效环境行
    label(layer, area_line, tx, cur_y, h_sub, rgb=(0.28, 0.32, 0.36))

    if has_pressure:
        py = cur_y - step_pill
        p_txt = f"+{int(p_val)}Pa" if p_val > 0 else f"{int(p_val)}Pa"
        p_rgb = (0.06, 0.52, 0.26) if p_val > 0 else (0.78, 0.22, 0.12)
        p_fill = (0.91, 0.98, 0.93) if p_val > 0 else (0.99, 0.92, 0.90)
        pw = max(h_sub * 3.6, (_em_width(p_txt, narrow=True) + 0.9) * h_sub)
        ph = h_sub * 1.28
        _dxf_poly(
            msp, doc, scene, "标注-压差梯度",
            [(tx - pw / 2, py - ph / 2), (tx + pw / 2, py - ph / 2),
             (tx + pw / 2, py + ph / 2), (tx - pw / 2, py + ph / 2)],
            closed=True, rgb=p_rgb, fill_rgb=p_fill, width_pt=0.38,
        )
        label("标注-压差梯度", p_txt, tx, py, h_sub * 0.88, rgb=p_rgb, narrow=True)


# ---------- 选项 A 建筑尺寸标注与真实走廊横截面净宽测量 ----------

def _draw_arch_dim(msp, doc, scene: VectorScene, p1: tuple[float, float], p2: tuple[float, float],
                   offset_dir: tuple[float, float], offset_dist: float, scale_denom: int,
                   label_override: str | None = None) -> None:
    layer = "标注-尺寸"
    x1, y1 = p1
    x2, y2 = p2
    dx, dy = x2 - x1, y2 - y1
    L = math.hypot(dx, dy)
    if L < 50.0:
        return
    ux, uy = dx / L, dy / L
    ox, oy = offset_dir[0] * offset_dist, offset_dir[1] * offset_dist
    dl1 = (x1 + ox, y1 + oy)
    dl2 = (x2 + ox, y2 + oy)

    gap = 1.1 * scale_denom
    over = 1.3 * scale_denom
    _dxf_line(msp, doc, scene, layer,
              x1 + offset_dir[0] * gap, y1 + offset_dir[1] * gap,
              dl1[0] + offset_dir[0] * over, dl1[1] + offset_dir[1] * over, width_pt=0.22, pages=(1,))
    _dxf_line(msp, doc, scene, layer,
              x2 + offset_dir[0] * gap, y2 + offset_dir[1] * gap,
              dl2[0] + offset_dir[0] * over, dl2[1] + offset_dir[1] * over, width_pt=0.22, pages=(1,))
    _dxf_line(msp, doc, scene, layer, dl1[0] - ux * over, dl1[1] - uy * over,
              dl2[0] + ux * over, dl2[1] + uy * over, width_pt=0.25, pages=(1,))
    tick = 1.05 * scale_denom
    for dpx, dpy in (dl1, dl2):
        _dxf_line(msp, doc, scene, layer, dpx - tick * 0.7, dpy - tick * 0.7,
                  dpx + tick * 0.7, dpy + tick * 0.7, width_pt=0.45, pages=(1,))

    lbl = label_override or f"{int(round(L))}"
    mx, my = (dl1[0] + dl2[0]) / 2.0, (dl1[1] + dl2[1]) / 2.0
    txt_rot = 0.0 if abs(dx) >= abs(dy) else 90.0
    nx, ny = -uy, ux
    if txt_rot == 0.0 and ny < 0:
        nx, ny = -nx, -ny
    if txt_rot == 90.0 and nx > 0:
        nx, ny = -nx, -ny
    th = max(125.0, min(195.0, 1.55 * scale_denom))
    _dxf_text(msp, doc, scene, layer, lbl, mx + nx * th * 0.80, my + ny * th * 0.80,
              th, rotation=txt_rot, narrow=True, pages=(1,))


def _draw_corridor_true_clear_widths(
    msp, doc, scene: VectorScene, room: dict, label_center: tuple[float, float], scale_denom: int
) -> None:
    """沿走廊实际墙段发射正交截面测量线，精确标出走廊局部真实净宽（杜绝 L 形走廊误标总外框长）。"""
    bnd = room.get("_net_boundary") or []
    if len(bnd) < 3:
        return
    n = len(bnd)
    drawn_orientations = set()

    for i in range(n):
        x1, y1 = float(bnd[i][0]), float(bnd[i][1])
        x2, y2 = float(bnd[(i + 1) % n][0]), float(bnd[(i + 1) % n][1])
        seg_len = math.hypot(x2 - x1, y2 - y1)
        if seg_len < 2800.0:
            continue

        # 水平长墙 -> 测竖向净宽
        if abs(y1 - y2) < 1.0 and "V" not in drawn_orientations:
            xa, xb = min(x1, x2), max(x1, x2)
            # 选一个离房间标签 X 较远的截面点
            cands_x = [xa + seg_len * f for f in (0.22, 0.78, 0.50)]
            cands_x.sort(key=lambda px: abs(px - label_center[0]), reverse=True)
            for xm in cands_x:
                # 找同一 xm 处穿过走廊内部的对侧水平边
                opp_ys = []
                for j in range(n):
                    qx1, qy1 = float(bnd[j][0]), float(bnd[j][1])
                    qx2, qy2 = float(bnd[(j + 1) % n][0]), float(bnd[(j + 1) % n][1])
                    if abs(qy1 - qy2) < 1.0 and min(qx1, qx2) - 1.0 <= xm <= max(qx1, qx2) + 1.0:
                        if abs(qy1 - y1) > 50.0:
                            opp_ys.append(qy1)
                for oy in sorted(opp_ys, key=lambda v: abs(v - y1)):
                    mid_y = (y1 + oy) / 2.0
                    span = abs(oy - y1)
                    if 900.0 <= span <= 3600.0 and _point_in_poly(xm, mid_y, bnd):
                        ya_c, yb_c = min(y1, oy), max(y1, oy)
                        _draw_arch_dim(msp, doc, scene, (xm, ya_c), (xm, yb_c), (1.0, 0.0), 0.0,
                                       scale_denom, label_override=f"净宽{int(round(span))}")
                        drawn_orientations.add("V")
                        break
                if "V" in drawn_orientations:
                    break

        # 竖直长墙 -> 测水平净宽
        elif abs(x1 - x2) < 1.0 and "H" not in drawn_orientations:
            ya, yb = min(y1, y2), max(y1, y2)
            cands_y = [ya + seg_len * f for f in (0.75, 0.25, 0.50)]
            cands_y.sort(key=lambda py: abs(py - label_center[1]), reverse=True)
            for ym in cands_y:
                opp_xs = []
                for j in range(n):
                    qx1, qy1 = float(bnd[j][0]), float(bnd[j][1])
                    qx2, qy2 = float(bnd[(j + 1) % n][0]), float(bnd[(j + 1) % n][1])
                    if abs(qx1 - qx2) < 1.0 and min(qy1, qy2) - 1.0 <= ym <= max(qy1, qy2) + 1.0:
                        if abs(qx1 - x1) > 50.0:
                            opp_xs.append(qx1)
                for ox in sorted(opp_xs, key=lambda v: abs(v - x1)):
                    mid_x = (x1 + ox) / 2.0
                    span = abs(ox - x1)
                    if 900.0 <= span <= 3600.0 and _point_in_poly(mid_x, ym, bnd):
                        xa_c, xb_c = min(x1, ox), max(x1, ox)
                        _draw_arch_dim(msp, doc, scene, (xa_c, ym), (xb_c, ym), (0.0, 1.0), 0.0,
                                       scale_denom, label_override=f"净宽{int(round(span))}")
                        drawn_orientations.add("H")
                        break
                if "H" in drawn_orientations:
                    break


# ---------- 正交走廊脊线分道流线（100% 不斜穿墙壁） ----------

def _extract_corridor_spines(room: dict) -> dict:
    """提取走廊的水平脊线与竖直脊线（兼容一字走廊与 L 形走廊）。"""
    bnd = (room.get("cad") or {}).get("boundary") or []
    xs = sorted({round(float(p[0]), 1) for p in bnd})
    ys = sorted({round(float(p[1]), 1) for p in bnd})
    nx, ny = len(xs) - 1, len(ys) - 1
    h_best = None
    v_best = None

    for j in range(ny):
        ym = (ys[j] + ys[j + 1]) / 2.0
        run_x0 = None
        for i in range(nx):
            xm = (xs[i] + xs[i + 1]) / 2.0
            if _point_in_poly(xm, ym, bnd):
                if run_x0 is None:
                    run_x0 = xs[i]
                run_x1 = xs[i + 1]
                if h_best is None or (run_x1 - run_x0) > (h_best[1] - h_best[0]):
                    h_best = (run_x0, run_x1, ym, ys[j + 1] - ys[j])
            else:
                run_x0 = None

    for i in range(nx):
        xm = (xs[i] + xs[i + 1]) / 2.0
        run_y0 = None
        for j in range(ny):
            ym = (ys[j] + ys[j + 1]) / 2.0
            if _point_in_poly(xm, ym, bnd):
                if run_y0 is None:
                    run_y0 = ys[j]
                run_y1 = ys[j + 1]
                if v_best is None or (run_y1 - run_y0) > (v_best[1] - v_best[0]):
                    v_best = (run_y0, run_y1, xm, xs[i + 1] - xs[i])
            else:
                run_y0 = None

    return {"h": h_best, "v": v_best}


def _route_through_space(
    room: dict | None,
    p_in: tuple[float, float] | None,
    p_out: tuple[float, float] | None,
    lane_off: float,
    spines: dict | None,
) -> list[tuple[float, float]]:
    """在单个房间或走廊内生成从入口门 p_in 到出口门 p_out 的正交无穿墙折线。"""
    if room is None:
        return [p for p in (p_in, p_out) if p is not None]
    bnd = (room.get("cad") or {}).get("boundary") or []
    ins = (room.get("cad") or {}).get("insert")
    rcenter = _poly_centroid(bnd) if len(bnd) >= 3 else (float(ins[0]), float(ins[1])) if ins else (0.0, 0.0)

    if p_in is None and p_out is not None:
        p_in = rcenter
    elif p_out is None and p_in is not None:
        p_out = rcenter
    elif p_in is None and p_out is None:
        return [rcenter]

    assert p_in is not None and p_out is not None
    if room.get("kind") == "corridor" and spines:
        h_sp = spines.get("h")  # (x0, x1, y_mid, height)
        v_sp = spines.get("v")  # (y0, y1, x_mid, width)
        has_h = h_sp is not None and (h_sp[1] - h_sp[0]) >= 3500.0
        has_v = v_sp is not None and (v_sp[1] - v_sp[0]) >= 3500.0

        if has_h and has_v:
            # L 形走廊：沿两段脊线正交拐弯
            yh = h_sp[2] + lane_off * 0.65
            xv = v_sp[2] + lane_off * 0.65
            in_on_h = abs(p_in[1] - yh) <= abs(p_in[0] - xv) or (p_in[0] >= v_sp[2] + v_sp[3] * 0.6)
            out_on_h = abs(p_out[1] - yh) <= abs(p_out[0] - xv) or (p_out[0] >= v_sp[2] + v_sp[3] * 0.6)
            if in_on_h and out_on_h:
                return [p_in, (p_in[0], yh), (p_out[0], yh), p_out]
            if (not in_on_h) and (not out_on_h):
                return [p_in, (xv, p_in[1]), (xv, p_out[1]), p_out]
            if in_on_h and (not out_on_h):
                return [p_in, (p_in[0], yh), (xv, yh), (xv, p_out[1]), p_out]
            return [p_in, (xv, p_in[1]), (xv, yh), (p_out[0], yh), p_out]

        if has_h:
            yh = h_sp[2] + lane_off
            return [p_in, (p_in[0], yh), (p_out[0], yh), p_out]
        if has_v:
            xv = v_sp[2] + lane_off
            return [p_in, (xv, p_in[1]), (xv, p_out[1]), p_out]

    # 普通凸矩形房间：走室内中位正交折线，绝不斜切墙角
    ym = (p_in[1] + p_out[1]) / 2.0 + lane_off * 0.3
    xm = (p_in[0] + p_out[0]) / 2.0 + lane_off * 0.3
    if len(bnd) >= 3 and _point_in_poly(p_in[0], ym, bnd) and _point_in_poly(p_out[0], ym, bnd):
        return [p_in, (p_in[0], ym), (p_out[0], ym), p_out]
    if len(bnd) >= 3 and _point_in_poly(xm, p_in[1], bnd) and _point_in_poly(xm, p_out[1], bnd):
        return [p_in, (xm, p_in[1]), (xm, p_out[1]), p_out]
    return [p_in, rcenter, p_out]


def _dedup_collinear(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    clean: list[tuple[float, float]] = []
    for p in pts:
        if not clean or math.hypot(p[0] - clean[-1][0], p[1] - clean[-1][1]) > 8.0:
            clean.append(p)
    if len(clean) < 3:
        return clean
    res = [clean[0]]
    for i in range(1, len(clean) - 1):
        a, b, c = res[-1], clean[i], clean[i + 1]
        cross = abs((b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0]))
        l1 = math.hypot(b[0] - a[0], b[1] - a[1])
        l2 = math.hypot(c[0] - b[0], c[1] - b[1])
        if l1 > 1.0 and l2 > 1.0 and cross / (l1 * l2) < 0.02 and ((b[0] - a[0]) * (c[0] - b[0]) + (b[1] - a[1]) * (c[1] - b[1])) > 0:
            continue
        res.append(b)
    res.append(clean[-1])
    return res


def _fillet_polyline(pts: list[tuple[float, float]], radius: float = 180.0) -> list[tuple[float, float]]:
    pts = _dedup_collinear(pts)
    if len(pts) < 3:
        return pts
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        p0, p1, p2 = pts[i - 1], pts[i], pts[i + 1]
        v1x, v1y = p0[0] - p1[0], p0[1] - p1[1]
        v2x, v2y = p2[0] - p1[0], p2[1] - p1[1]
        l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
        if l1 < 30.0 or l2 < 30.0:
            out.append(p1)
            continue
        u1x, u1y = v1x / l1, v1y / l1
        u2x, u2y = v2x / l2, v2y / l2
        dot = max(-0.999, min(0.999, u1x * u2x + u1y * u2y))
        ang = math.acos(dot)
        if ang > math.radians(172.0) or ang < math.radians(12.0):
            out.append(p1)
            continue
        cut = min(radius / math.tan(ang / 2.0), l1 * 0.35, l2 * 0.35)
        q1 = (p1[0] + u1x * cut, p1[1] + u1y * cut)
        q2 = (p1[0] + u2x * cut, p1[1] + u2y * cut)
        for t_i in range(6):
            t = t_i / 5.0
            mt = 1.0 - t
            out.append((
                mt * mt * q1[0] + 2 * mt * t * p1[0] + t * t * q2[0],
                mt * mt * q1[1] + 2 * mt * t * p1[1] + t * t * q2[1],
            ))
    out.append(pts[-1])
    return out


def _draw_swallowtail_arrow(msp, doc, scene: VectorScene, layer: str, x: float, y: float,
                            deg: float, size: float, pages=(2,)) -> None:
    tip = _rot_pt(size * 0.6, 0.0, deg)
    left = _rot_pt(-size * 0.5, size * 0.32, deg)
    tail = _rot_pt(-size * 0.25, 0.0, deg)
    right = _rot_pt(-size * 0.5, -size * 0.32, deg)
    pts = [(x + tip[0], y + tip[1]), (x + left[0], y + left[1]),
           (x + tail[0], y + tail[1]), (x + right[0], y + right[1])]
    _dxf_poly(msp, doc, scene, layer, pts, closed=True,
              rgb=LAYER_CATALOG.get(layer, {}).get("pdf_rgb"),
              fill_rgb=LAYER_CATALOG.get(layer, {}).get("pdf_rgb"),
              width_pt=0.35, pages=pages)


# ---------- 右侧标准设计院实线网格边栏与 A3 横版图框 ----------

def _draw_a3_sheet_and_sidebar(
    msp, doc, scene: VectorScene, model: dict,
    fx0: float, fy0: float, scale_denom: int,
    page_no: int, sheet_code: str, sheet_title: str,
    used_walls: list[str], used_layers: set[str], door_stats: dict[str, dict],
    company: str, stamp_text: str,
) -> None:
    layer = "图框-图签图例"
    _ensure_layer(doc, layer)
    S = float(scale_denom)
    fw = A3_W_MM * S
    fh = A3_H_MM * S
    mg = 7.0 * S
    mg_l = 16.0 * S
    ix0, iy0 = fx0 + mg_l, fy0 + mg
    ix1, iy1 = fx0 + fw - mg, fy0 + fh - mg

    side_w = 104.0 * S
    sx0 = ix1 - side_w
    pages = (page_no,)
    dxf_frame_too = (page_no == 1)

    def f_line(x1, y1, x2, y2, wpt=0.40, rgb=None):
        if dxf_frame_too:
            _dxf_line(msp, doc, scene, layer, x1, y1, x2, y2, rgb=rgb, width_pt=wpt, pages=pages)
        else:
            scene.add_line(layer, x1, y1, x2, y2, rgb=rgb, width_pt=wpt, pages=pages)

    def f_poly(pts, closed=True, wpt=0.45, dashed=False, rgb=None, fill_rgb=None):
        if dxf_frame_too:
            _dxf_poly(msp, doc, scene, layer, pts, closed=closed, dashed=dashed, rgb=rgb, fill_rgb=fill_rgb, width_pt=wpt, pages=pages)
        else:
            scene.add_polyline(layer, pts, closed=closed, dashed=dashed, rgb=rgb, fill_rgb=fill_rgb, width_pt=wpt, pages=pages)

    def f_text(txt, x, y, h, align="center", narrow=False, rgb=None):
        if dxf_frame_too:
            _dxf_text(msp, doc, scene, layer, txt, x, y, h, align=align, narrow=narrow, rgb=rgb, pages=pages)
        else:
            scene.add_text(layer, txt, x, y, h, align=align, narrow=narrow, rgb=rgb, pages=pages)

    f_poly([(fx0, fy0), (fx0 + fw, fy0), (fx0 + fw, fy0 + fh), (fx0, fy0 + fh)], wpt=0.35)
    f_poly([(ix0, iy0), (ix1, iy0), (ix1, iy1), (ix0, iy1)], wpt=0.65)
    f_line(sx0, iy0, sx0, iy1, wpt=0.55)

    proj = model.get("project") or {}
    f_text(f"{sheet_code} {sheet_title}   |   {stamp_text}", ix0 + 3.0 * S, iy0 + 3.5 * S, 2.5 * S,
           align="left", rgb=(0.76, 0.16, 0.12))

    # 右下角标准图签栏（高 40mm*S）
    tb_top = iy0 + 40.0 * S
    f_line(sx0, tb_top, ix1, tb_top, wpt=0.55)
    row_h = 6.66 * S
    for i in range(1, 6):
        f_line(sx0, iy0 + i * row_h, ix1, iy0 + i * row_h, wpt=0.28)
    col_mid = sx0 + side_w * 0.54
    f_line(col_mid, iy0, col_mid, iy0 + 3 * row_h, wpt=0.28)

    comp_name = company.strip() or "工程方案设计组"
    f_text(comp_name, sx0 + side_w / 2, tb_top - 3.3 * S, 2.5 * S)
    f_text(_short_label(proj.get("name", "洁净工程项目"), 22), sx0 + side_w / 2, tb_top - 10.0 * S, 2.6 * S)
    f_text(sheet_title, sx0 + side_w / 2, tb_top - 16.6 * S, 2.4 * S)

    f_text("阶段: 方案确认(不作施工)", sx0 + 2.2 * S, iy0 + 2.5 * row_h, 1.75 * S, align="left", rgb=(0.72, 0.16, 0.12))
    f_text(f"比例: 1:{scale_denom}", col_mid + 2.2 * S, iy0 + 2.5 * row_h, 1.75 * S, align="left", narrow=True)
    f_text(f"图号: {sheet_code}", sx0 + 2.2 * S, iy0 + 1.5 * row_h, 1.75 * S, align="left")
    f_text(f"版次: Rev.{proj.get('revision', 'A')}", col_mid + 2.2 * S, iy0 + 1.5 * row_h, 1.75 * S, align="left")
    f_text(f"档位: {proj.get('tier', 'L2')}", sx0 + 2.2 * S, iy0 + 0.5 * row_h, 1.75 * S, align="left")
    f_text("单位: mm / m²", col_mid + 2.2 * S, iy0 + 0.5 * row_h, 1.75 * S, align="left")

    cur_y = iy1 - 4.5 * S
    h_hdr = 2.25 * S
    h_txt = 1.65 * S

    if page_no == 1:
        f_text("【本图构造图例（仅列实有项）】", sx0 + 2.5 * S, cur_y, h_hdr, align="left")
        cur_y -= 4.2 * S
        for wt_k in used_walls:
            wt = WALL_TYPES[wt_k]
            f_line(sx0 + 3 * S, cur_y + 0.55 * S, sx0 + 13 * S, cur_y + 0.55 * S, wpt=0.45)
            f_line(sx0 + 3 * S, cur_y - 0.55 * S, sx0 + 13 * S, cur_y - 0.55 * S, wpt=0.45)
            f_text(wt["label"], sx0 + 15.5 * S, cur_y, h_txt, align="left")
            cur_y -= 3.7 * S
        if any(r.get("phase") == "reserved" for r in model.get("rooms") or []):
            f_poly([(sx0 + 3 * S, cur_y - 0.8 * S), (sx0 + 13 * S, cur_y - 0.8 * S),
                    (sx0 + 13 * S, cur_y + 0.8 * S), (sx0 + 3 * S, cur_y + 0.8 * S)], dashed=True, wpt=0.30)
            f_text("二期预留发展空间", sx0 + 15.5 * S, cur_y, h_txt, align="left")
            cur_y -= 3.7 * S
        if "设备-操作检修区" in used_layers:
            f_poly([(sx0 + 3 * S, cur_y - 0.8 * S), (sx0 + 13 * S, cur_y - 0.8 * S),
                    (sx0 + 13 * S, cur_y + 0.8 * S), (sx0 + 3 * S, cur_y + 0.8 * S)],
                   dashed=True, rgb=(0.58, 0.62, 0.66), wpt=0.25)
            f_text("设备操作与检修预留区", sx0 + 15.5 * S, cur_y, h_txt, align="left")
            cur_y -= 3.7 * S

        # 天正门窗代号实线小表格
        cur_y -= 1.8 * S
        f_line(sx0, cur_y + 2.2 * S, ix1, cur_y + 2.2 * S, wpt=0.40)
        f_text("【天正门窗代号表】", sx0 + 2.5 * S, cur_y - 0.3 * S, h_hdr, align="left")
        cur_y -= 3.5 * S
        mc_x = [sx0, sx0 + 24 * S, sx0 + 52 * S, sx0 + 82 * S, ix1]
        mr_h = 3.5 * S
        t_top = cur_y + mr_h * 0.5
        f_line(sx0, t_top, ix1, t_top, wpt=0.30)
        for lbl, ci in (("代号", 0), ("类别", 1), ("净宽(mm)", 2), ("数量", 3)):
            f_text(lbl, (mc_x[ci] + mc_x[ci + 1]) / 2, cur_y, h_txt * 0.92)
        cur_y -= mr_h
        f_line(sx0, cur_y + mr_h * 0.5, ix1, cur_y + mr_h * 0.5, wpt=0.25)
        for code, st in sorted(door_stats.items()):
            if cur_y < tb_top + 65.0 * S:
                break
            f_text(code, (mc_x[0] + mc_x[1]) / 2, cur_y, h_txt * 0.90, narrow=True)
            f_text(st["kind"], (mc_x[1] + mc_x[2]) / 2, cur_y, h_txt * 0.90)
            f_text(str(st["width"]), (mc_x[2] + mc_x[3]) / 2, cur_y, h_txt * 0.90, narrow=True)
            f_text(str(st["count"]), (mc_x[3] + mc_x[4]) / 2, cur_y, h_txt * 0.90, narrow=True)
            cur_y -= mr_h
            f_line(sx0, cur_y + mr_h * 0.5, ix1, cur_y + mr_h * 0.5, wpt=0.20, rgb=(0.75, 0.78, 0.82))
        t_bot = cur_y + mr_h * 0.5
        for cx_v in mc_x[1:-1]:
            f_line(cx_v, t_bot, cx_v, t_top, wpt=0.22, rgb=(0.70, 0.74, 0.78))

        # 动态房间净面积与受控参数网格表（剔除全空列，剔除重复压差文案）
        cur_y -= 2.2 * S
        f_line(sx0, cur_y + 2.2 * S, ix1, cur_y + 2.2 * S, wpt=0.40)
        f_text("【房间净面积与受控参数表】", sx0 + 2.5 * S, cur_y - 0.3 * S, h_hdr, align="left")
        cur_y -= 3.6 * S

        rooms_vis = [r for r in model.get("rooms") or [] if r.get("kind") != "external"]
        groups = []
        for room in rooms_vis:
            area = (room.get("area_target") or {}).get("value")
            area_text = f"轴线{room.get('_axis_area',0):.1f}/净{room.get('_net_area',0):.1f}m²"
            heading = f"{room['id']}  {room.get('name','')}  {area_text}"
            groups.append([heading, *environment_rows(room)])
        for i, group in enumerate(groups):
            if cur_y - (len(group)-1)*3.35*S < tb_top + 3.2*S:
                return groups[i:]
            for line in group:
                h = min(h_txt, side_w*0.92 / max(1, _em_width(line)))
                f_text(line, sx0+2.5*S, cur_y, h, align="left")
                cur_y -= 3.35*S
            f_line(sx0,cur_y+1.65*S,ix1,cur_y+1.65*S,wpt=0.20,rgb=(0.75,0.78,0.82))
        return []
    else:
        f_text("【流线与压差分区图例】", sx0 + 2.5 * S, cur_y, h_hdr, align="left")
        cur_y -= 4.2 * S
        flow_legend = [
            ("流线-人员", "人员动线（实线）", False, None),
            ("流线-物料", "洁净物料 / 样本 / 成品（虚线）", True, None),
            ("流线-污物", "灭活废物 / 危废外运（点划线）", True, (4.0, 1.5, 1.0, 1.5)),
            ("流线-疏散", "紧急安全疏散路径（青绿虚线）", True, None),
        ]
        for lyr_k, lyr_lbl, is_d, dpat in flow_legend:
            if lyr_k in used_layers:
                lrgb = LAYER_CATALOG[lyr_k]["pdf_rgb"]
                scene.add_line(lyr_k, sx0 + 3 * S, cur_y, sx0 + 13 * S, cur_y, rgb=lrgb, dashed=is_d, dash=dpat, width_pt=0.90, pages=(2,))
                f_text(lyr_lbl, sx0 + 15.5 * S, cur_y, h_txt, align="left")
                cur_y -= 4.0 * S

        f_poly([(sx0 + 3 * S, cur_y - 0.9 * S), (sx0 + 13 * S, cur_y - 0.9 * S),
                (sx0 + 13 * S, cur_y + 0.9 * S), (sx0 + 3 * S, cur_y + 0.9 * S)],
               rgb=(0.06, 0.52, 0.26), fill_rgb=(0.91, 0.98, 0.93), wpt=0.35)
        f_text("正压洁净保护区（防外源侵入）", sx0 + 15.5 * S, cur_y, h_txt, align="left")
        cur_y -= 4.0 * S
        f_poly([(sx0 + 3 * S, cur_y - 0.9 * S), (sx0 + 13 * S, cur_y - 0.9 * S),
                (sx0 + 13 * S, cur_y + 0.9 * S), (sx0 + 3 * S, cur_y + 0.9 * S)],
               rgb=(0.78, 0.22, 0.12), fill_rgb=(0.99, 0.92, 0.90), wpt=0.35)
        f_text("相对负压防控区（防气溶胶外泄）", sx0 + 15.5 * S, cur_y, h_txt, align="left")
        cur_y -= 4.8 * S

        f_line(sx0, cur_y + 2.2 * S, ix1, cur_y + 2.2 * S, wpt=0.40)
        f_text("【流线组织与共享段管控条件】", sx0 + 2.5 * S, cur_y - 0.3 * S, h_hdr, align="left")
        cur_y -= 4.2 * S
        for rt in model.get("routes") or []:
            if cur_y < tb_top + 5.0 * S:
                break
            sc = _short_label(rt.get("scenario", ""), 25)
            f_text(f"• {rt['id']}：{'→'.join(rt.get('nodes') or [])}", sx0 + 2.5 * S, cur_y, h_txt * 0.88, align="left")
            cur_y -= 3.1 * S
            if sc and cur_y >= tb_top + 4.5 * S:
                f_text(f"   {sc}", sx0 + 2.5 * S, cur_y, h_txt * 0.80, align="left", rgb=(0.35, 0.38, 0.42))
                cur_y -= 3.4 * S


# ---------- 主渲染入口 ----------

def conversion_receipt(dxf, dwg, converter, test_mode=False):
    from edcad_common import runtime_identity
    receipt = {**runtime_identity(),"tool_version":TOOL_VERSION,"receipt_type": "cad_conversion", "created_at": now_iso(),
               "converter": converter, "dxf_sha256": file_sha256(dxf), "dwg_sha256": file_sha256(dwg),
               "test_mode": test_mode, "not_for_release": test_mode}
    if Path(converter).is_file():
        receipt["converter_sha256"] = file_sha256(converter)
        proc = subprocess.run(["powershell.exe","-NoProfile","-Command",
                               "(Get-Item -LiteralPath $env:EDCAD_CONVERTER_PATH).VersionInfo.FileVersion"],
                              env={**os.environ,"EDCAD_CONVERTER_PATH":converter},capture_output=True,
                              creationflags=subprocess.CREATE_NO_WINDOW)
        receipt["converter_version"] = proc.stdout.decode(errors="replace").strip()
    path = dwg.with_suffix(".conversion.json")
    dump_json(receipt, path)
    return str(path)


def route_paths(model):
    rooms = model.get("rooms",[])
    rooms_by_id = {r["id"]:r for r in rooms}
    openings = [o for o in model.get("openings",[]) if o.get("construction_state")!="blocked"]
    ops = {o["id"]:o for o in openings}
    routes = model.get("routes",[])
    paths = {}
    open_pts = {o["id"]: (float(o["cad"]["insert"][0]), float(o["cad"]["insert"][1]))
                for o in openings if (o.get("cad") or {}).get("insert")}
    corridor_spines = {r["id"]: _extract_corridor_spines(r) for r in rooms if r.get("kind") == "corridor"}
    lane_offsets = [-280.0, 0.0, 280.0, -140.0, 140.0, -420.0, 420.0]
    corridor_lane_idx: dict[str, int] = defaultdict(int)

    for rt in routes:
        nodes = rt.get("nodes") or []
        via = rt.get("via") or []
        raw_pts: list[tuple[float, float]] = []

        for k, nd in enumerate(nodes):
            rm = rooms_by_id.get(nd)
            if rm is None or rm.get("kind") == "external":
                # 外部出入口：在连接门外侧留 450mm 短引线
                door_id = via[0] if k == 0 and via else (via[-1] if k == len(nodes) - 1 and via else None)
                if door_id and door_id in open_pts:
                    dp_xy = open_pts[door_id]
                    door = ops[door_id]
                    wdeg = float(door.get("cad",{}).get("rotation",0))
                    nx_e, ny_e = -math.sin(math.radians(wdeg)), math.cos(math.radians(wdeg))
                    interior = next((rooms_by_id[o] for o in door.get("between",[]) if o in rooms_by_id and rooms_by_id[o].get("kind")!="external"),{})
                    if _point_in_poly(dp_xy[0]+nx_e*400,dp_xy[1]+ny_e*400,interior.get("cad",{}).get("boundary",[])):
                        nx_e,ny_e=-nx_e,-ny_e
                    ext_pt = (dp_xy[0] + nx_e * 500.0, dp_xy[1] + ny_e * 500.0)
                    raw_pts.extend([ext_pt, dp_xy] if k == 0 else [dp_xy, ext_pt])
                continue

            p_in = open_pts.get(via[k - 1]) if k > 0 and (k - 1) < len(via) else None
            p_out = open_pts.get(via[k]) if k < len(via) else None
            slot = corridor_lane_idx[nd]
            corridor_lane_idx[nd] += 1
            loff = lane_offsets[slot % len(lane_offsets)]
            seg_pts = _route_through_space(rm, p_in, p_out, loff, corridor_spines.get(nd))
            raw_pts.extend(seg_pts)

        smooth = _fillet_polyline(raw_pts, radius=180.0)
        explicit = rt.get("polyline")
        paths[rt["id"]] = explicit or smooth
    return paths


def render_project_cad(
    model: dict,
    out_dxf: str | Path,
    out_pdf: str | Path | None = None,
    base_dxf: str | Path | None = None,
    company: str = "",
    stamp_text: str = "阶段标识：方案设计·供客户确认·不作施工用",
    mutations: dict | None = None,
    with_stub_dwg: bool = False,
    emit_native_dwg: bool = False,
    com_save: bool = False,
    test_mode: bool = False,
) -> dict:
    import ezdxf

    if with_stub_dwg and not test_mode:
        raise ValueError("TEST_MODE_REQUIRED")
    outputs = [Path(out_dxf).resolve(), Path(out_dxf).with_suffix(".dwg").resolve()]
    if out_pdf:
        outputs.append(Path(out_pdf).resolve())
    if len(set(outputs)) != len(outputs) or (base_dxf and Path(base_dxf).resolve() in outputs):
        raise ValueError("底图、DWG、DXF 和 PDF 需使用独立路径")
    model = geometry_model(model)
    mut = mutations or {}
    scene = VectorScene()
    base_report = None
    if base_dxf:
        doc = ezdxf.readfile(str(base_dxf))
        base_report = import_base(doc, scene)
        for block in doc.blocks:
            for ent in block:
                if ent.dxf.is_supported("color"):
                    ent.dxf.color = 252
                    ent.dxf.discard("true_color")
        for lyr in doc.layers:
            if lyr.dxf.name not in LAYER_CATALOG and lyr.dxf.name != "0":
                lyr.lock()
    else:
        doc = ezdxf.new("R2018")

    doc.header["$INSUNITS"] = mut.get("insunits", 4)
    _setup_dxf_styles_and_linetypes(doc)
    msp = doc.modelspace()

    rooms = model.get("rooms") or []
    rooms_by_id = {r["id"]: r for r in rooms if isinstance(r, dict)}
    openings = [o for o in model.get("openings", []) if o.get("construction_state") != "blocked"]
    equipment = model.get("equipment") or []
    routes = model.get("routes") or []

    all_x, all_y = [], []
    for r in rooms:
        for px, py in (r.get("cad") or {}).get("boundary") or []:
            all_x.append(float(px))
            all_y.append(float(py))
    if base_report and base_report["source_bbox"]:
        x0,y0,x1,y1 = base_report["source_bbox"]
        all_x.extend([x0,x1])
        all_y.extend([y0,y1])
    if not all_x:
        all_x, all_y = [0.0, 20000.0], [0.0, 12000.0]
    bx0, bx1 = min(all_x), max(all_x)
    by0, by1 = min(all_y), max(all_y)
    bw, bh = max(bx1 - bx0, 3000.0), max(by1 - by0, 2000.0)
    scale_denom = choose_drawing_scale(bw + 3200.0, bh + 3200.0)
    S = float(scale_denom)

    # 1. 第 2 页专用洁净/风险分区柔和底色
    for r in rooms:
        if r.get("kind") == "external":
            continue
        bnd = (r.get("cad") or {}).get("boundary") or []
        if len(bnd) < 3:
            continue
        hc = r.get("hazard_class", "neutral")
        cl = _clean_env_cleanliness((r.get("cleanliness") or {}).get("value"), bool(r.get("pressure_regime")))
        fill = None
        if r.get("phase") == "reserved":
            fill = (0.95, 0.95, 0.96)
        elif hc == "bio_or_amplicon":
            fill = (0.99, 0.93, 0.92)
        elif hc == "clean_product":
            fill = (0.91, 0.96, 0.99)
        elif cl:
            fill = (0.92, 0.98, 0.94)
        if fill is not None:
            _ensure_layer(doc, "标注-洁净分区")
            zone = msp.add_hatch(dxfattribs={"layer": "标注-洁净分区"})
            zone.rgb = tuple(round(c * 255) for c in fill)
            zone.paths.add_polyline_path([(p[0], p[1]) for p in bnd], is_closed=True)
            scene.add_polyline("标注-洁净分区", [(p[0], p[1]) for p in bnd], closed=True,
                               rgb=fill, fill_rgb=fill, width_pt=0.18, pages=(2,))

    # 2. 隐藏净面积边界层
    from shapely.geometry import Polygon
    nets = net_spaces(rooms)
    for r in rooms:
        net = nets.get(r["id"])
        if net is None:
            continue
        r["_net_boundary"] = list(net.exterior.coords)[:-1]
        r["_axis_area"] = Polygon(r["cad"]["boundary"]).area / 1e6
        r["_net_area"] = net.area / 1e6
        _dxf_poly(msp, doc, scene, "校验-净面积边界", r["_net_boundary"], closed=True, dxf_only=True)

    # 3. 提取墙体并在门/传递窗位置打断
    wall_segs = _extract_wall_segments(rooms)
    drop_ids = set(mut.get("drop_ids") or [])
    opening_host_info: dict[str, tuple[float, float, float]] = {}

    for o in openings:
        oid = o["id"]
        if oid in drop_ids:
            continue
        cad = o.get("cad") or {}
        ins_xy = cad.get("insert")
        if not ins_xy:
            continue
        ox, oy = float(ins_xy[0]), float(ins_xy[1])
        w_open = float((o.get("clear_width_target") or {}).get("value") or (600.0 if o.get("type") == "passbox" else 900.0))

        best_seg = None
        best_dist = 250.0
        for seg in wall_segs:
            dist, t = _dist_point_to_seg(ox, oy, seg["x1"], seg["y1"], seg["x2"], seg["y2"])
            if dist <= best_dist and -150.0 <= t <= seg["length"] + 150.0:
                best_dist = dist
                best_seg = seg

        if best_seg is not None:
            # A doorway can straddle a subdivision of a shared wall.
            for seg in wall_segs:
                _, t = _dist_point_to_seg(ox, oy, seg["x1"], seg["y1"], seg["x2"], seg["y2"])
                ux,uy = (seg["x2"]-seg["x1"])/seg["length"], (seg["y2"]-seg["y1"])/seg["length"]
                cross = ux*(best_seg["y2"]-best_seg["y1"])-uy*(best_seg["x2"]-best_seg["x1"])
                offset = abs((ox-seg["x1"])*uy-(oy-seg["y1"])*ux)
                if abs(cross) < 0.1 and offset <= best_dist + 0.1:
                    start,end = max(0,t-w_open/2),min(seg["length"],t+w_open/2)
                    if end > start:
                        seg["cutouts"].append((start,end))
            wall_deg = math.degrees(math.atan2(best_seg["y2"] - best_seg["y1"], best_seg["x2"] - best_seg["x1"])) % 180.0
            btw = o.get("between") or []
            swing_sign = 1.0
            if len(btw) == 2 and btw[1] in rooms_by_id:
                r_target = rooms_by_id[btw[1]]
                tbnd = (r_target.get("cad") or {}).get("boundary")
                if tbnd and len(tbnd) >= 3:
                    nx, ny = -math.sin(math.radians(wall_deg)), math.cos(math.radians(wall_deg))
                    if _point_in_poly(ox - nx * 400.0, oy - ny * 400.0, tbnd):
                        swing_sign = -1.0
            thick = WALL_TYPES[best_seg["wall_type"]]["thickness"]
            opening_host_info[oid] = (wall_deg, swing_sign, thick)
        else:
            opening_host_info[oid] = (float(cad.get("rotation", 0.0)), 1.0, 50.0)

    used_walls_set = set()
    for seg in wall_segs:
        wt_k = seg["wall_type"]
        used_walls_set.add(wt_k)
        L = seg["length"]
        ux, uy = (seg["x2"] - seg["x1"]) / L, (seg["y2"] - seg["y1"]) / L
        cuts = sorted(seg["cutouts"])
        merged_cuts = []
        for a, b in cuts:
            if merged_cuts and a <= merged_cuts[-1][1] + 5.0:
                merged_cuts[-1] = (merged_cuts[-1][0], max(merged_cuts[-1][1], b))
            else:
                merged_cuts.append((a, b))

        cursor = 0.0
        has_cut_before = False
        for a, b in merged_cuts:
            if a - cursor > 10.0:
                _draw_wall_subsegment(
                    msp, doc, scene,
                    seg["x1"] + ux * cursor, seg["y1"] + uy * cursor,
                    seg["x1"] + ux * a, seg["y1"] + uy * a,
                    wt_k, cap_start=has_cut_before, cap_end=True,
                )
            cursor = b
            has_cut_before = True
        if L - cursor > 10.0:
            _draw_wall_subsegment(
                msp, doc, scene,
                seg["x1"] + ux * cursor, seg["y1"] + uy * cursor,
                seg["x2"], seg["y2"],
                wt_k, cap_start=has_cut_before, cap_end=False,
            )

    # 4. 二期预留斜向虚线
    for r in rooms:
        if r.get("phase") != "reserved":
            continue
        bnd = (r.get("cad") or {}).get("boundary") or []
        if len(bnd) >= 4:
            rxs = [p[0] for p in bnd]
            rys = [p[1] for p in bnd]
            _dxf_line(msp, doc, scene, "预留-二期空间", min(rxs) + 120, min(rys) + 120,
                      max(rxs) - 120, max(rys) - 120, dashed=True, width_pt=0.25)
            _dxf_line(msp, doc, scene, "预留-二期空间", min(rxs) + 120, max(rys) - 120,
                      max(rxs) - 120, min(rys) + 120, dashed=True, width_pt=0.25)

    # 5. 门、开口、传递窗
    door_stats: dict[str, dict] = {}
    door_zones: list[tuple[float, float, float]] = []
    for o in openings:
        oid = o["id"]
        if oid in drop_ids:
            continue
        cad = o.get("cad") or {}
        if not cad.get("insert"):
            continue
        ins_xy = list(cad["insert"])
        rot = float(cad.get("rotation", 0.0))
        layer = resolve_opening_layer(o)

        if oid in (mut.get("shift_objects") or {}):
            sh = mut["shift_objects"][oid]
            ins_xy[0] += sh.get("dx", 0)
            ins_xy[1] += sh.get("dy", 0)
            rot = (rot + sh.get("drot", 0)) % 360.0
            layer = sh.get("layer", layer)

        wall_deg, swing_sign, thick = opening_host_info.get(oid, (rot, 1.0, 50.0))
        w_val = int(round((o.get("clear_width_target") or {}).get("value") or 900))
        # 记录门扇扫掠中心以供房间文字避让
        nx_s, ny_s = -math.sin(math.radians(wall_deg)) * swing_sign, math.cos(math.radians(wall_deg)) * swing_sign
        door_zones.append((float(ins_xy[0]) + nx_s * w_val * 0.45, float(ins_xy[1]) + ny_s * w_val * 0.45, w_val * 0.72))

        dcode = format_tangent_door_code(o)
        if dcode not in door_stats:
            kind_lbl = {"door": "平开门", "double_door": "双扇门", "roller_door": "快卷门",
                        "passbox": "传递窗", "opening": "门洞", "window": "观察窗"}.get(o.get("type", "door"), "门")
            door_stats[dcode] = {"kind": kind_lbl, "width": w_val, "count": 0}
        door_stats[dcode]["count"] += 1

        base_blk = cad.get("block", "EDC_DOOR" if o.get("type") != "passbox" else "EDC_PASSBOX")
        is_door = o.get("type") in ("door", "double_door")
        miss_sc = oid in (mut.get("missing_swing_clear") or [])

        if is_door and miss_sc:
            bname = f"{base_blk}__NOSWING_{oid}"
            blk = _ensure_hidden_attrib_block(doc, bname, ["ID"])
            attrs = {"ID": oid}
        elif is_door:
            bname = f"{base_blk}__{oid}"
            blk = _ensure_hidden_attrib_block(doc, bname, ["ID", "SWING_CLEAR"])
            attrs = {"ID": oid, "SWING_CLEAR": ""}
        else:
            bname = f"{base_blk}__{oid}"
            blk = _ensure_hidden_attrib_block(doc, bname, ["ID"])
            attrs = {"ID": oid}

        _draw_opening_geometry(
            msp, doc, scene, o, float(ins_xy[0]), float(ins_xy[1]),
            wall_deg if oid not in (mut.get("shift_objects") or {}) else rot,
            swing_sign, layer, blk, rot, thick, dxf_mut_missing_swing=miss_sc,
        )
        _add_hidden_insert(msp, doc, bname, layer, ins_xy, rot, attrs)

    swing_distances(doc, openings, wall_segs, equipment)

    # 6. 7 类参数化设备
    room_eq_boxes: dict[str, list[tuple[float, float, float, float]]] = defaultdict(list)
    for eq in equipment:
        if eq["id"] in drop_ids:
            continue
        cad = eq.get("cad") or {}
        if not cad.get("insert"):
            continue
        _draw_equipment_item(msp, doc, scene, eq)
        sv = (eq.get("size_target") or {}).get("value") or {}
        ew = float(sv.get("w") or 1200.0)
        ed = float(sv.get("d") or 800.0)
        ex, ey = float(cad["insert"][0]), float(cad["insert"][1])
        room_eq_boxes[eq.get("room", "")].append((ex - ew / 2, ey - ed / 2, ex + ew / 2, ey + ed / 2))

    # 7. 房间标签块 + 跟随房间尺寸的净空自适应排版
    if "EDCAD_ROOM_ID" not in doc.appids:
        doc.appids.new("EDCAD_ROOM_ID")
    room_label_centers: dict[str, tuple[float, float]] = {}
    for r in rooms:
        cad = r.get("cad") or {}
        if not cad or not cad.get("insert"):
            continue
        rid = r["id"]
        phase_val = r.get("phase", "current")
        if rid in (mut.get("flip_phase_rooms") or []):
            phase_val = "current" if phase_val == "reserved" else "reserved"
        layer = resolve_room_tag_layer(r)
        base_blk = cad.get("block", "EDC_ROOM_TAG")
        if rid in (mut.get("strip_phase_rooms") or []):
            bname = f"{base_blk}__NOPHASE_{rid}"
            _ensure_hidden_attrib_block(doc, bname, ["ID", "NAME"])
            attrs = {"ID": rid, "NAME": r.get("name", "")}
        else:
            bname = f"{base_blk}__{rid}"
            _ensure_hidden_attrib_block(doc, bname, ["ID", "NAME", "PHASE"])
            attrs = {"ID": rid, "NAME": r.get("name", ""), "PHASE": phase_val}
        _add_hidden_insert(msp, doc, bname, layer, cad["insert"], cad.get("rotation", 0.0), attrs)

        if r.get("kind") == "external":
            continue
        at = float((r.get("area_target") or {}).get("value") or 0.0)
        clear_rect = _find_best_clear_rect(r, room_eq_boxes.get(rid, []), door_zones)
        room_label_centers[rid] = (clear_rect[0], clear_rect[1])
        leader_to = (clear_rect[0] + 1200.0, by0 - 900.0 if abs(clear_rect[1] - by0) < abs(by1 - clear_rect[1]) else by1 + 900.0)
        _draw_room_info_card(msp, doc, scene, r, at, clear_rect, leader_to)

    # 8. 选项 A 建筑尺寸标注：外围双道 + 走廊真实横截面净宽
    all_xs_grid = sorted({round(p[0], 1) for r in rooms if r.get("kind") != "external"
                          for p in ((r.get("cad") or {}).get("boundary") or [])})
    all_ys_grid = sorted({round(p[1], 1) for r in rooms if r.get("kind") != "external"
                          for p in ((r.get("cad") or {}).get("boundary") or [])})

    def _filter_grid(vals):
        res = []
        for v in vals:
            if not res or v - res[-1] >= 750.0:
                res.append(v)
        if vals and res[-1] != vals[-1]:
            if vals[-1] - res[-1] < 450.0 and len(res) > 1:
                res[-1] = vals[-1]
            else:
                res.append(vals[-1])
        return res

    gx = _filter_grid(all_xs_grid)
    gy = _filter_grid(all_ys_grid)
    d1_off = 8.0 * S
    d2_off = 15.0 * S
    for i in range(len(gx) - 1):
        _draw_arch_dim(msp, doc, scene, (gx[i], by0), (gx[i + 1], by0), (0.0, -1.0), d1_off, scale_denom)
    if len(gx) >= 2:
        _draw_arch_dim(msp, doc, scene, (gx[0], by0), (gx[-1], by0), (0.0, -1.0), d2_off, scale_denom)
    for i in range(len(gy) - 1):
        _draw_arch_dim(msp, doc, scene, (bx0, gy[i]), (bx0, gy[i + 1]), (-1.0, 0.0), d1_off, scale_denom)
    if len(gy) >= 2:
        _draw_arch_dim(msp, doc, scene, (bx0, gy[0]), (bx0, gy[-1]), (-1.0, 0.0), d2_off, scale_denom)

    for r in rooms:
        if r.get("kind") == "corridor":
            _draw_corridor_true_clear_widths(msp, doc, scene, r, room_label_centers.get(r["id"], (0.0, 0.0)), scale_denom)

    # 9. 正交走廊脊线分道流线（绝不斜穿墙壁）+ EDC_ARROW 回读块
    from shapely.geometry import LineString,Point
    from shapely.ops import substring
    from plan_rules import site_intersections
    paths = route_paths(model)
    _ensure_hidden_attrib_block(doc,"EDC_ARROW",["ID","ROUTE"])
    for rt in routes:
        layer = resolve_route_layer(rt.get("category", "material"))
        is_dash = layer in ("流线-物料", "流线-疏散")
        dash_pat = (4.0,1.6,1.0,1.6) if layer=="流线-污物" else None
        smooth = paths[rt["id"]]
        if len(smooth) >= 2:
            path = LineString(smooth)
            segments = rt.get("segments") or []
            spans = [(smooth, is_dash)]
            if segments and len(segments)==len(rt.get("via",[])):
                ops = {o["id"]:o for o in openings}
                marks = [path.project(Point(ops[oid]["cad"]["insert"])) for oid in rt["via"] if oid in ops and ops[oid].get("cad",{}).get("insert")]
                if len(marks)==len(segments):
                    cuts = [0]+[(a+b)/2 for a,b in zip(marks,marks[1:])]+[path.length]
                    spans = []
                    for i,seg in enumerate(segments):
                        part = substring(path,cuts[i],cuts[i+1])
                        pending = seg.get("state",seg.get("status"))=="site_pending"
                        spans.append((list(part.coords),pending or is_dash))
                        if pending:
                            p = part.interpolate(0.5,normalized=True)
                            _dxf_text(msp,doc,scene,layer,f"待核 {rt['via'][i]} {seg.get('issue','')}",p.x,p.y+S*2,S*2.2,pages=(2,))
                        for node in rt.get("nodes",[])[i:i+2]:
                            room = rooms_by_id.get(node,{})
                            if room.get("kind") in {"lift","stair"}:
                                p = part.interpolate(0.5,normalized=True)
                                _dxf_text(msp,doc,scene,layer,f"竖向 {node}",p.x,p.y-S*2,S*2.2,pages=(2,))
            if "EDCAD" not in doc.appids:
                doc.appids.new("EDCAD")
            for idx,(pts,dashed) in enumerate(spans):
                route_entity = _dxf_poly(msp,doc,scene,layer,pts,dashed=dashed,dash=dash_pat,width_pt=0.68,pages=(2,))
                if route_entity is not None:
                    route_entity.set_xdata("EDCAD",[(1000,rt["id"]),(1070,idx)])
            for element,p in site_intersections(model.get("uncertain_site_elements",[]),path):
                _dxf_circle(msp,doc,scene,layer,p.x,p.y,2*S,pages=(2,))
                _dxf_text(msp,doc,scene,layer,f"待核 {element['id']} {element.get('issue','')}",p.x+3*S,p.y+3*S,2.3*S,pages=(2,))
            p_prev, p_last = smooth[-2], smooth[-1]
            if math.hypot(p_last[0] - p_prev[0], p_last[1] - p_prev[1]) > 1.0:
                ang = math.degrees(math.atan2(p_last[1] - p_prev[1], p_last[0] - p_prev[0]))
                _draw_swallowtail_arrow(msp, doc, scene, layer, p_last[0], p_last[1], ang, 2.8 * S, pages=(2,))

        for m in rt.get("cad_marks") or []:
            mid = m["id"]
            if mid in drop_ids:
                continue
            ins_xy = list(m["insert"])
            rot = float(m.get("rotation", 0.0))
            m_layer = layer
            if mid in (mut.get("shift_objects") or {}):
                sh = mut["shift_objects"][mid]
                ins_xy[0] += sh.get("dx", 0)
                ins_xy[1] += sh.get("dy", 0)
                rot = (rot + sh.get("drot", 0)) % 360.0
                m_layer = sh.get("layer", m_layer)
            _add_hidden_insert(msp, doc, m.get("block", "EDC_ARROW"), m_layer, ins_xy, rot,
                               {"ID": mid, "ROUTE": rt["id"]})
            _draw_swallowtail_arrow(msp, doc, scene, m_layer, float(ins_xy[0]), float(ins_xy[1]),
                                    rot, 3.0 * S, pages=(2,))

    # 10. 按含外尺寸链后的真实总包围盒精确居中套 A3 图框
    vis_x0 = bx0 - d2_off - 3.0 * S
    vis_x1 = bx1 + 2.0 * S
    vis_y0 = by0 - d2_off - 3.0 * S
    vis_y1 = by1 + 2.0 * S
    drawn_cx = (vis_x0 + vis_x1) / 2.0
    drawn_cy = (vis_y0 + vis_y1) / 2.0

    frame_w = A3_W_MM * S
    frame_h = A3_H_MM * S
    # 左侧主图视口相对 fx0/fy0 的中心：(mg_l=16, side_w=104, mg=7 -> x 范围 16..293, 中心 154.5；y 范围 14..290, 中心 152)
    vp_cx_rel = (16.0 + (A3_W_MM - 7.0 - 104.0)) / 2.0 * S
    vp_cy_rel = (13.0 + (A3_H_MM - 7.0)) / 2.0 * S
    fx0 = drawn_cx - vp_cx_rel
    fy0 = drawn_cy - vp_cy_rel

    used_walls = sorted(used_walls_set, key=lambda k: WALL_TYPES[k]["priority"])
    frame_start = len(scene.primitives)
    overflow = _draw_a3_sheet_and_sidebar(
        msp, doc, scene, model, fx0, fy0, scale_denom,
        1, "FA-01", "工艺平面及设备尺寸布置图",
        used_walls, scene.used_layers, door_stats, company, stamp_text,
    )
    _draw_a3_sheet_and_sidebar(
        msp, doc, scene, model, fx0, fy0, scale_denom,
        2, "FA-02", "人物污流线及压差梯度分区图",
        used_walls, scene.used_layers, door_stats, company, stamp_text,
    )

    specs = [{"scene":scene,"page_no":n,"origin_x_mm":fx0,"origin_y_mm":fy0,"scale_denom":scale_denom} for n in (1,2)]
    names = ["FA-01_平面设备尺寸图","FA-02_流线压差分区图"]
    # Keep each room together, including its identification, area and review status.
    columns = []
    current = []
    line_count = 0
    for group in overflow:
        if current and line_count + len(group) > 32:
            columns.append(current)
            current = []
            line_count = 0
        current.append(group)
        line_count += len(group)
    if current:
        columns.append(current)
    for start in range(0, len(columns), 2):
        n = len(specs) + 1
        left = fx0 + (n-2)*(frame_w+20*S)
        layer = "图框-图签图例"
        title = f"FA-{n:02} 房间功能面积与受控环境参数续表"
        _dxf_text(msp, doc, scene, layer, title, left+12*S, fy0+280*S, 5*S, align="left", pages=(n,))
        for col, groups in enumerate(columns[start:start+2]):
            x = left + (12 + col*200)*S
            y = fy0 + 263*S
            for group in groups:
                _dxf_line(msp,doc,scene,layer,x,y+4*S,x+190*S,y+4*S,width_pt=0.28,pages=(n,))
                for j,line in enumerate(group):
                    h = min((3.5 if j==0 else 3.0)*S, 184*S/max(1, _em_width(line)))
                    _dxf_text(msp,doc,scene,layer,line,x+(2 if j==0 else 6)*S,y,h,align="left",pages=(n,))
                    y -= 7.5*S
        specs.append({**specs[0],"page_no":n,"origin_x_mm":left})
        names.append(f"FA-{n:02}_环境参数续表")
    import re
    scale_local = 100
    critical_rooms = {r["id"] for r in rooms if re.search("更衣|物净|气闸",r.get("name",""))}
    doors = [o for o in openings if o.get("cad",{}).get("insert") and o.get("type") not in {"window"}]
    hub_doors = [o for o in doors if critical_rooms.intersection(o.get("between",[]))]
    main_pt = min((max(95,min(122,((o.get("clear_width_target") or {}).get("value") or 900)*0.13))*72/25.4/S for o in doors),default=10)
    keys = model.get("key_nodes") or []
    targets = doors if S>300 else hub_doors if main_pt<5.5 and len(hub_doors)>=3 else []
    centers = []
    for key in keys:
        if isinstance(key,dict):
            bounds = key.get("bbox")
            center = key.get("center") or ([(bounds[0]+bounds[2])/2,(bounds[1]+bounds[3])/2] if bounds else None)
        else:
            center = rooms_by_id.get(key,{}).get("cad",{}).get("insert")
        if center:
            centers.append(center)
    covered = set()
    remaining = list(targets)
    while centers or remaining:
        cx,cy = centers.pop(0) if centers else remaining[0]["cad"]["insert"][:2]
        zoom_doors = [o for o in doors if o["id"] not in covered and abs(o["cad"]["insert"][0]-cx)<10500 and abs(o["cad"]["insert"][1]-cy)<10000][:16]
        covered.update(o["id"] for o in zoom_doors)
        remaining = [o for o in remaining if o["id"] not in covered]
        n=len(specs)+1
        title=f"FA-{n:02} 关键节点局部详图 1:{scale_local}"
        left,bottom=cx-12800,cy-13700
        idx_x0,idx_x1=max(bx0,cx-12500),min(bx1,cx+12500)
        idx_y0,idx_y1=max(by0,cy-12300),min(by1,cy+12300)
        bounds=[(idx_x0,idx_y0),(idx_x1,idx_y0),(idx_x1,idx_y1),(idx_x0,idx_y1)]
        _dxf_poly(msp,doc,scene,"标注-详图索引",bounds,closed=True,dashed=True,pages=(1,))
        _dxf_text(msp,doc,scene,"标注-详图索引",f"详 FA-{n:02}",(idx_x0+idx_x1)/2,idx_y1+2*S,2.5*S,pages=(1,))
        cropped=VectorScene()
        cropped.primitives.extend({**p,"pages":(n,),"clip_detail":True} for p in scene.primitives
                                   if 1 in p.get("pages",(1,2)) and not p["layer"].startswith(("图框","标注-尺寸","标注-详图索引")))
        annotations=[(title,10,280,4.2)]
        for i,o in enumerate(zoom_doors):
            ox,oy=o["cad"]["insert"][:2]
            annotations.append((str(i+1),(ox-left)/100,(oy-bottom)/100,3.0))
            state={"new":"新建","existing_retained":"保留","retained":"保留","candidate_tbd":"待核"}.get(o.get("construction_state","new"),o.get("construction_state",""))
            annotations.append((f"{i+1}  {o['id']}  {format_tangent_door_code(o)}",259,263-15*i,2.65))
            annotations.append((f"{(o.get('clear_width_target') or {}).get('value','待测')} mm  {state}  {' / '.join(o.get('between',[]))}",259,257-15*i,2.5))
        for txt,x,y,h in annotations:
            cropped.add_text("图框-图签图例",txt,left+x*100,bottom+y*100,h*100,align="left",pages=(n,))
        specs.append({"scene":cropped,"page_no":n,"origin_x_mm":left,"origin_y_mm":bottom,
                      "scale_denom":scale_local,"detail_center":(cx,cy),"annotations":annotations})
        names.append(f"FA-{n:02}_关键节点详图")
    from ezdxf.enums import TextEntityAlignment
    alignments = {"center": TextEntityAlignment.MIDDLE_CENTER, "left": TextEntityAlignment.MIDDLE_LEFT,
                  "right": TextEntityAlignment.MIDDLE_RIGHT}

    viewport_layer = "图框-视口边界"
    _ensure_layer(doc, viewport_layer)
    doc.layers.get(viewport_layer).dxf.plot = 0
    for name, spec in zip(names, specs):
        page = spec["page_no"]
        if name in doc.layouts:
            raise ValueError(f"底图已含同名方案布局 {name}")
        layout = doc.layouts.new(name)
        layout.page_setup(size=(A3_W_MM, A3_H_MM), margins=(0, 0, 0, 0), units="mm")
        def paper_xy(x, y):
            return ((x-spec["origin_x_mm"])/spec["scale_denom"], (y-spec["origin_y_mm"])/spec["scale_denom"])
        vp = None
        vp_attrs = {"layer": viewport_layer, "flags": 16384}
        if page <= 2:
            cx, cy = (16+309)/2, (14+290)/2
            vp = layout.add_viewport(center=(cx,cy), size=(293,276), view_center_point=(fx0+cx*S,fy0+cy*S),
                                     view_height=276*S, dxfattribs=vp_attrs)
        elif "detail_center" in spec:
            vp = layout.add_viewport(center=(128,137), size=(250,246), view_center_point=spec["detail_center"],
                                     view_height=246*spec["scale_denom"], dxfattribs=vp_attrs)
        if vp is not None:
            for layer_def in doc.layers:
                ln = layer_def.dxf.name
                if ln == "图框-图签图例" or (page > 2 and ln in {"标注-尺寸","标注-详图索引"}):
                    vp.freeze(ln)
                    continue
                if ln not in LAYER_CATALOG:
                    continue
                visible, rgb, _ = _page_layer_style(ln, 2 if page == 2 else 1, LAYER_CATALOG)
                if not visible:
                    vp.freeze(ln)
                else:
                    overrides = layer_def.get_vp_overrides()
                    overrides.set_rgb(vp.dxf.handle, tuple(round(c * 255) for c in rgb))
                    overrides.commit()
        furniture = spec["scene"].primitives if "detail_center" in spec else scene.primitives[frame_start:]
        for item in furniture:
            if page not in item["pages"] or item["layer"] != "图框-图签图例":
                continue
            attrs = {"layer": "图框-图签图例"}
            rgb = item["rgb"] or LAYER_CATALOG[item["layer"]]["pdf_rgb"]
            kind = item["kind"]
            if kind == "line":
                e = layout.add_line(paper_xy(item["x1"], item["y1"]), paper_xy(item["x2"], item["y2"]), dxfattribs=attrs)
            elif kind == "polyline":
                pts = [paper_xy(x, y) for x, y in item["pts"]]
                if item["fill_rgb"]:
                    hatch = layout.add_hatch(dxfattribs=attrs)
                    hatch.rgb = tuple(round(c * 255) for c in item["fill_rgb"])
                    hatch.paths.add_polyline_path(pts, is_closed=True)
                e = layout.add_lwpolyline(pts, close=item["closed"], dxfattribs=attrs)
            elif kind == "text":
                e = layout.add_text(item["text"], dxfattribs={**attrs, "style": "EDC_CN",
                                    "height": item["height_mm"]/spec["scale_denom"], "width": 0.82 if item["narrow"] else 0.90})
                e.set_placement(paper_xy(item["x"], item["y"]), align=alignments[item["align"]])
            else:
                raise ValueError(f"不支持的图签图元 {kind}")
            e.rgb = tuple(round(c * 255) for c in rgb)

    out_dxf_p = Path(out_dxf)
    out_dxf_p.parent.mkdir(parents=True, exist_ok=True)

    res = {
        "dxf": str(out_dxf_p),
        "scale": f"1:{scale_denom}",
        "scale_denom": scale_denom,
        "layers": sorted(scene.used_layers),
        "pdf_page_specs": specs,
        "base_import": base_report,
        "test_mode": test_mode, "not_for_release": test_mode,
    }
    if base_report:
        dump_json(base_report,out_dxf_p.with_suffix(".base.json"))
        if not base_report["equivalent"]:
            raise ValueError("BASE_NOT_EQUIVALENT: " + str(base_report))
    dwg_p = out_dxf_p.with_suffix(".dwg")
    if emit_native_dwg and find_accoreconsole() is None:
        emit_native_dwg = False
        res["dwg_mode"] = "none"
        res["dwg_note"] = "未检测到 AutoCAD，已输出 DXF 与 PDF"
    if emit_native_dwg:
        destinations = [dwg_p, out_dxf_p, dwg_p.with_suffix(".conversion.json")]
        if out_pdf:
            page_font_pack(specs)
        if out_pdf:
            destinations.append(Path(out_pdf))
        if len({f.resolve() for f in destinations}) != len(destinations):
            raise ValueError("DWG、DXF 和 PDF 需要独立的输出文件")
        with tempfile.TemporaryDirectory(dir=out_dxf_p.parent, prefix="native_") as work:
            stage = Path(work).resolve()
            prepared = stage / "prepared.dxf"
            doc.saveas(prepared)
            sheets = [{"name": f"sheet-{i}", "layout": name, "bounds": [0, 0, A3_W_MM, A3_H_MM]}
                      for i, name in enumerate(names, 1)]
            published = stage / "plan.dwg"
            pdf = stage / "plan.pdf" if out_pdf else None
            publish(prepared, published, sheets, combined_pdf=pdf, com_save=com_save, plot_at_paper_scale=True)
            # Commit only after both CAD runs and PDF merging have succeeded.
            receipt = conversion_receipt(published.with_suffix(".dxf"), published, str(find_accoreconsole()), test_mode)
            files = [published, published.with_suffix(".dxf"), Path(receipt)] + ([pdf] if pdf else [])
            previous = []
            installed = []
            try:
                for source, destination in zip(files, destinations):
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    if destination.exists():
                        backup = stage / ("previous" + destination.suffix)
                        shutil.copy2(destination, backup)
                        previous.append((backup, destination))
                    installed.append(destination)
                    shutil.copy2(source, destination)
            except OSError:
                for destination in installed:
                    if not any(destination == old for _, old in previous):
                        destination.unlink(missing_ok=True)
                for backup, destination in previous:
                    if destination in installed:
                        shutil.copy2(backup, destination)
                raise
        res.update(dwg=str(dwg_p), dwg_mode="native_autocad", conversion_receipt=str(dwg_p.with_suffix(".conversion.json")))
        if out_pdf:
            res["pdf"] = str(out_pdf)
        return res

    doc.saveas(str(out_dxf_p))
    if with_stub_dwg:
        dwg_p.write_bytes(b"AC1032_EDCAD_V32:" + out_dxf_p.name.encode("utf8"))
        res.update(dwg=str(dwg_p),dwg_mode="stub",conversion_receipt=conversion_receipt(out_dxf_p,dwg_p,"fixture",True))
    if out_pdf:
        res["pdf"] = str(write_vector_pdf(out_pdf,specs,LAYER_CATALOG))
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(description="DesignFirst Pro 方案辅助 DWG/DXF + 多页彩色工程 PDF 生成器")
    ap.add_argument("model", help="model.json 路径")
    ap.add_argument("-o", "--out", required=True, help="输出 DXF 路径")
    ap.add_argument("--pdf", help="输出 多页彩色矢量 PDF 路径（默认与 DXF 同名 .pdf）")
    ap.add_argument("--base-dxf", help="已校准的原建筑底图 DXF（置灰锁层叠画）")
    ap.add_argument("--company", default="", help="设计单位名称（写入图签）")
    ap.add_argument("--no-dwg", action="store_true", help="跳过本机 AutoCAD 原生 DWG 转换")
    ap.add_argument("--with-stub-dwg", action="store_true", help="生成测试占位 .dwg（须配合 --test-mode）")
    ap.add_argument("--autocad-com", action="store_true", help="尝试调用 Windows 本机 AutoCAD COM 保存原生 DWG")
    ap.add_argument("--test-mode",action="store_true")
    a = ap.parse_args(argv)
    if a.with_stub_dwg and not a.test_mode:
        ap.error("TEST_MODE_REQUIRED")

    model = load_json(a.model)
    out_dxf = Path(a.out)
    out_pdf = Path(a.pdf) if a.pdf else out_dxf.with_suffix(".pdf")
    res = render_project_cad(
        model, out_dxf, out_pdf=out_pdf,
        base_dxf=a.base_dxf, company=a.company,
        with_stub_dwg=a.with_stub_dwg, test_mode=a.test_mode,
        emit_native_dwg=not (a.no_dwg or a.with_stub_dwg), com_save=a.autocad_com,
    )
    dwg_info = f" | DWG({res.get('dwg_mode', 'none')}): {res['dwg']}" if res.get("dwg") else ""
    print(f"[render_cad] 比例 {res['scale']} | 图层 {len(res['layers'])} 个 -> DXF: {res['dxf']}{dwg_info} | PDF: {res.get('pdf')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
