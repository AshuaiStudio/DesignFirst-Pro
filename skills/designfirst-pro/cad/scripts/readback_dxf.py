"""DXF 回读检查：R01–R08。依赖 ezdxf（pip install ezdxf）。

从最终 DXF 中按 ID 属性找出对象，与 model.json 中的 cad 预期比较；
实测值（面积、位置、转向）只写入回执的 measurements，不回写模型。

用法：python readback_dxf.py model.json final.dxf -c readback_config.json -o qa/readback.json
退出码：0 = 无 FAIL/ERROR；2 = 存在 FAIL 或 ERROR；3 = 输入无法读取（仍会输出 ERROR 回执）
"""
from __future__ import annotations

import argparse
import fnmatch
import math
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cad_standards import is_compatible_layer  # noqa: E402
from edcad_common import Receipt, canonical_hash, dump_json, file_sha256, load_json, print_receipt  # noqa: E402

from model_coverage import active, geometry_model
from drawing_coverage import check_drawing

TITLES = {
    "R11":"可见实体与连续流线", "R12":"墙体开洞与逐房出入口", "R13":"设备图块对账", "R14":"最终图纸环境指标",
    "R01": "文件身份与单位", "R02": "对象覆盖（缺失/多余/重复）", "R03": "位置、转向、块名、图层",
    "R04": "房间面积", "R05": "必需属性（缺测不通过）", "R06": "路线箭头", "R07": "阶段标识文字",
    "R08": "本期/预留属性", "R09": "构件骑墙与设备防碰撞几何核查",
    "R10": "中文字体防问号与房间文字自适应防穿墙重叠核查",
}
DEFAULT_CONFIG = {
    "units": "mm",
    "id_attrib": "ID",
    "route_attrib": "ROUTE",
    "phase_attrib": "PHASE",
    "phase_values": {"current": ["current", "本期"], "reserved": ["reserved", "预留"]},
    "room_boundary_layers": ["校验-净面积边界", "A-ROOM-BNDY"],
    "required_attribs": {"door": ["SWING_CLEAR"], "double_door": ["SWING_CLEAR"]},
    "numeric_attribs": ["SWING_CLEAR"],
    "stage_stamp_text": ["方案设计", "供客户确认", "不作施工"],
    "area_tol_pct": 10,
    "default_tol_pos": 50,
    "default_tol_rot": 1.0,
}
INSUNITS = {"mm": 4, "m": 6, "cm": 5}


def _layer_match(layer: str, patterns) -> bool:
    return any(fnmatch.fnmatchcase(layer.upper(), p.upper()) for p in patterns)


def _poly_area(pts) -> float:
    s = 0.0
    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        s += x1 * y2 - x2 * y1
    return abs(s) / 2.0


def _point_in_poly(x, y, pts) -> bool:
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


def _rot_diff(a, b) -> float:
    d = (a - b) % 360.0
    return min(d, 360.0 - d)


def index_objects(doc, cfg):
    """按 ID 属性索引模型空间中的块参照。若现有生成器不写属性，改这里（例如读 XDATA）。"""
    msp = doc.modelspace()
    idx = defaultdict(list)
    for ins in msp.query("INSERT"):
        attribs = {a.dxf.tag.upper(): a.dxf.text for a in ins.attribs}
        oid = attribs.get(cfg["id_attrib"].upper())
        if not oid:
            continue
        idx[oid.strip()].append({
            "handle": ins.dxf.handle, "block": ins.dxf.name, "layer": ins.dxf.layer,
            "insert": [round(ins.dxf.insert.x, 3), round(ins.dxf.insert.y, 3)],
            "rotation": round(float(ins.dxf.get("rotation", 0.0)), 4), "attribs": attribs,
        })
    return idx


def room_polygons(doc, cfg):
    polys = []
    for e in doc.modelspace().query("LWPOLYLINE POLYLINE"):
        if not _layer_match(e.dxf.layer, cfg["room_boundary_layers"]):
            continue
        if e.dxftype() == "LWPOLYLINE":
            if not e.closed:
                continue
            pts = [(p[0], p[1]) for p in e.get_points("xy")]
        else:
            if not e.is_closed:
                continue
            pts = [(v.dxf.location.x, v.dxf.location.y) for v in e.vertices]
        if len(pts) >= 3:
            polys.append({"handle": e.dxf.handle, "pts": pts, "area": _poly_area(pts)})
    return polys


def collect_texts(doc, max_depth=5):
    """收集模型空间、各布局及其引用块中的文字（用于阶段标识检查）。"""
    texts = []

    def from_entities(entities, depth):
        for e in entities:
            t = e.dxftype()
            if t == "TEXT":
                texts.append(e.dxf.text)
            elif t == "MTEXT":
                texts.append(e.plain_text())
            elif t == "INSERT":
                texts.extend(a.dxf.text for a in e.attribs)
                if depth < max_depth and e.dxf.name in doc.blocks:
                    from_entities(doc.blocks[e.dxf.name], depth + 1)
            elif t == "ATTDEF":
                pass

    for layout in doc.layouts:
        from_entities(layout, 0)
    return texts


def expectations(model):
    exp = []
    for r in model.get("rooms", []):
        if active(r) or r.get("cad"):
            exp.append({"id": r["id"], "kind": "room", "subtype": "room", "cad": r.get("cad", {}), "obj": r})
    for o in model.get("openings", []):
        if o.get("cad") and o.get("construction_state") != "blocked":
            exp.append({"id": o["id"], "kind": "opening", "subtype": o.get("type"), "cad": o["cad"], "obj": o})
    for e in model.get("equipment", []):
        if e.get("cad"):
            exp.append({"id": e["id"], "kind": "equipment", "subtype": "equipment", "cad": e["cad"], "obj": e})
    for rt in model.get("routes", []):
        for m in rt.get("cad_marks", []) or []:
            exp.append({"id": m["id"], "kind": "mark", "subtype": "mark", "cad": m, "obj": rt})
    return exp


def _compare_placement(x, found, cfg):
    cad = x["cad"]
    devs = []
    if cad.get("block"):
        exp_b = cad["block"]
        act_b = found["block"]
        if act_b != exp_b and not act_b.startswith(exp_b + "__"):
            devs.append(f"块名 {act_b} ≠ {exp_b}")
    if cad.get("layer") and not is_compatible_layer(cad["layer"], found["layer"]):
        devs.append(f"图层 {found['layer']} ≠ {cad['layer']}")
    if cad.get("insert"):
        tol = cad.get("tol_pos", cfg["default_tol_pos"])
        d = math.dist(found["insert"], cad["insert"][:2])
        if d > tol:
            devs.append(f"位置偏移 {d:.0f} mm > 容差 {tol}")
    if cad.get("rotation") is not None:
        tol = cad.get("tol_rot", cfg["default_tol_rot"])
        dr = _rot_diff(found["rotation"], cad["rotation"])
        if dr > tol:
            devs.append(f"转向 {found['rotation']}° ≠ {cad['rotation']}°")
    return devs


def _dist_pt_to_poly_edges(px: float, py: float, pts) -> float:
    best = float("inf")
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        vx, vy = x2 - x1, y2 - y1
        l2 = vx * vx + vy * vy
        if l2 < 1e-9:
            d = math.hypot(px - x1, py - y1)
        else:
            t = max(0.0, min(1.0, ((px - x1) * vx + (py - y1) * vy) / l2))
            d = math.hypot(px - (x1 + t * vx), py - (y1 + t * vy))
        if d < best:
            best = d
    return best


def readback(model, model_sha, dxf_path, cfg, cfg_sha=None, pdf_path=None, calc_data=None):
    model = geometry_model(model)
    inputs = {"model_sha256": model_sha, "model_revision": (model.get("project") or {}).get("revision"),
              "dxf_file": str(dxf_path), "dxf_sha256": None, "config_sha256": cfg_sha}
    inputs["calc_sha256"] = canonical_hash(calc_data) if calc_data else None
    rc = Receipt("readback_dxf", inputs)
    for k, t in TITLES.items():
        rc.rule(k, t)
    try:
        import ezdxf  # noqa: F401
        from ezdxf import recover
        inputs["dxf_sha256"] = file_sha256(dxf_path)
        doc, auditor = recover.readfile(str(dxf_path))
    except Exception as e:  # noqa: BLE001
        for k in TITLES:
            rc.applicable(k)
            rc.add(k, "DXF", "ERROR", f"无法读取 DXF 或缺少 ezdxf：{e}", checked=False)
        return rc.finalize()

    # R01
    rc.applicable("R01")
    ins_units = doc.header.get("$INSUNITS", 0)
    want = INSUNITS.get(cfg["units"])
    if ins_units == 0:
        rc.add("R01", "DXF", "REVIEW_REQUIRED", "$INSUNITS 未设置（无单位），需人工确认单位")
    elif ins_units != want:
        rc.add("R01", "DXF", "FAIL", f"$INSUNITS={ins_units}，与模型单位 {cfg['units']}（{want}）不一致")
    else:
        rc.ok("R01", "DXF")
    if auditor.has_errors:
        rc.applicable("R01")
        rc.add("R01", "DXF", "REVIEW_REQUIRED", f"DXF 结构审计发现 {len(auditor.errors)} 个错误（已尝试恢复）")

    idx = index_objects(doc, cfg)
    exp = expectations(model)
    exp_ids = {x["id"] for x in exp}
    model_ids = set(exp_ids)
    for key in ["rooms", "openings", "equipment", "routes"]:
        model_ids |= {o.get("id") for o in model.get(key, [])}

    # R02
    single = {}
    for x in exp:
        rc.applicable("R02")
        found = idx.get(x["id"], [])
        if not found:
            rc.add("R02", x["id"], "FAIL", "图中未找到该编号的对象（被删除或未写 ID 属性）")
        elif len(found) > 1:
            rc.add("R02", x["id"], "FAIL", f"图中该编号出现 {len(found)} 次",
                   evidence=[f["handle"] for f in found])
        else:
            single[x["id"]] = found[0]
            rc.ok("R02", x["id"])
    for oid, found in idx.items():
        if oid in exp_ids:
            continue
        rc.applicable("R02")
        if oid not in model_ids:
            rc.add("R02", oid, "FAIL", "图中出现模型里没有的编号（多余对象或编号错误）",
                   evidence=[f["handle"] for f in found])
        else:
            rc.add("R02", oid, "REVIEW_REQUIRED", "模型中有该对象但未定义 cad 预期，位置无法核对")

    # R03 / R06
    for x in exp:
        rid = "R06" if x["kind"] == "mark" else "R03"
        rc.applicable(rid)
        f = single.get(x["id"])
        if f is None:
            rc.add(rid, x["id"], "NOT_RUN", "对象缺失或重复，无法核对位置（见 R02）", checked=False)
            continue
        devs = _compare_placement(x, f, cfg)
        if x["kind"] == "mark":
            route_val = f["attribs"].get(cfg["route_attrib"].upper())
            if route_val != x["obj"].get("id"):
                devs.append(f"ROUTE 属性 {route_val!r} ≠ 所属路线 {x['obj'].get('id')}")
        rc.measurements.setdefault("placements", {})[x["id"]] = {"insert": f["insert"], "rotation": f["rotation"],
                                                                 "layer": f["layer"], "block": f["block"]}
        if devs:
            rc.add(rid, x["id"], "FAIL", "；".join(devs),
                   evidence={"expected": {k: x["cad"].get(k) for k in ("block", "layer", "insert", "rotation")},
                             "actual": {k: f[k] for k in ("block", "layer", "insert", "rotation")}})
        else:
            rc.ok(rid, x["id"])
    if not any(x["kind"] == "mark" for x in exp) and model.get("routes"):
        rc.applicable("R06")
        rc.add("R06", "PROJECT", "REVIEW_REQUIRED", "路线未定义箭头对象（cad_marks），流线图无法回读核对")

    # R04 面积
    from spatial_geometry import net_spaces, check_equipment
    from shapely.geometry import Polygon, box
    from ezdxf import bbox
    from base_scene import visible
    nets = net_spaces(model["rooms"])
    polys = room_polygons(doc, cfg)
    scale = 1e6 if cfg["units"] == "mm" else 1.0
    tol_pct = (model.get("rules") or {}).get("area_tol_pct", cfg["area_tol_pct"])
    def mapped_net(room):
        rid = room["id"]
        net = nets.get(rid)
        geo = room.get("planning_geometry")
        if net is None or (isinstance(geo,dict) and geo.get("holes")):
            return False
        axis = Polygon(room["cad"]["boundary"])
        return any(min(net.boundary.hausdorff_distance(Polygon(p["pts"]).boundary),
                       axis.boundary.hausdorff_distance(Polygon(p["pts"]).boundary))<=1 for p in polys)
    for x in exp:
        if x["kind"] != "room" or x["obj"].get("kind") not in ("room", "corridor"):
            continue
        rc.applicable("R04")
        f = single.get(x["id"])
        if f is None or not mapped_net(x["obj"]):
            rc.add("R04", x["id"], "NOT_RUN", "房间标签缺失，无法量测面积", checked=False)
            continue
        cands = [p for p in polys if _point_in_poly(f["insert"][0], f["insert"][1], p["pts"])]
        if not cands:
            rc.add("R04", x["id"], "FAIL", "房间标签不在任何闭合房间边界内，无法量测面积")
            continue
        p = min(cands, key=lambda c: c["area"])
        axis = Polygon(x["obj"]["cad"]["boundary"])
        measured = Polygon(p["pts"])
        if x["id"] in nets and measured.equals_exact(axis, 1, normalize=True):
            measured = nets[x["id"]]
        actual = round(measured.area / scale, 2)
        rc.measurements.setdefault("axis_area_m2", {})[x["id"]] = round(axis.area / scale,2)
        tgt = x["obj"].get("area_target") or {}
        rc.measurements.setdefault("area_actual_m2", {})[x["id"]] = {
            "value": actual, "method": "DXF 闭合净边界；旧轴线边界按对应墙厚扣半墙", "evidence": f"polyline {p['handle']}"}
        tv = tgt.get("value")
        if not isinstance(tv, (int, float)) or tv <= 0:
            rc.add("R04", x["id"], "REVIEW_REQUIRED", f"实测 {actual} m²，但没有可比较的目标面积")
            continue
        dev = (actual - tv) / tv * 100
        if abs(dev) > tol_pct:
            rc.add("R04", x["id"], "REVIEW_REQUIRED",
                   f"实测 {actual} m²，目标 {tv} m²，偏差 {dev:+.1f}% 超出 ±{tol_pct}%")
        else:
            rc.ok("R04", x["id"])

    # R05 必需属性
    req = {k: [t.upper() for t in v] for k, v in (cfg.get("required_attribs") or {}).items()}
    numeric = {t.upper() for t in cfg.get("numeric_attribs") or []}
    for x in exp:
        tags = req.get(x["subtype"]) or req.get(x["kind"]) or []
        if not tags:
            continue
        rc.applicable("R05")
        f = single.get(x["id"])
        if f is None:
            rc.add("R05", x["id"], "NOT_RUN", "对象缺失，属性未检查", checked=False)
            continue
        probs = []
        opening = x["obj"]
        sliding = "sliding" in str(opening.get("subtype", "")) or any(k in opening.get("name","") for k in ("推拉","平移","卷帘","快速门"))
        for t in tags:
            if t == "SWING_CLEAR" and sliding:
                rc.note("R05", f"{x['id']} 平移或卷升，无平开扫掠弧")
                continue
            if t not in f["attribs"]:
                probs.append(f"缺少属性 {t}（缺测，不能按 0 处理）")
                continue
            v = (f["attribs"][t] or "").strip()
            if v == "":
                probs.append(f"属性 {t} 为空")
            elif t in numeric:
                try:
                    if not math.isfinite(float(v)) or float(v) < 0:
                        probs.append(f"{t} 应为有限非负实数")
                except ValueError:
                    probs.append(f"属性 {t}={v!r} 不是数值")
        if probs:
            rc.add("R05", x["id"], "FAIL", "；".join(probs))
        else:
            rc.ok("R05", x["id"])

    # R07 阶段标识
    rc.applicable("R07")
    all_text = "\n".join(collect_texts(doc))
    miss = [s for s in cfg.get("stage_stamp_text") or [] if s not in all_text]
    if miss:
        rc.add("R07", "TITLEBLOCK", "FAIL", f"图中缺少阶段标识文字：{miss}")
    else:
        rc.ok("R07", "TITLEBLOCK")

    # R08 本期/预留
    pv = cfg.get("phase_values") or DEFAULT_CONFIG["phase_values"]
    for x in exp:
        if x["kind"] != "room" or x["obj"].get("kind") == "external":
            continue
        rc.applicable("R08")
        f = single.get(x["id"])
        if f is None or not mapped_net(x["obj"]):
            rc.add("R08", x["id"], "NOT_RUN", "房间标签缺失", checked=False)
            continue
        val = f["attribs"].get(cfg["phase_attrib"].upper())
        want = x["obj"].get("phase")
        if val is None:
            rc.add("R08", x["id"], "FAIL", f"房间标签缺少 {cfg['phase_attrib']} 属性，无法证明本期/预留范围")
        elif val.strip() not in pv.get(want, [want]):
            rc.add("R08", x["id"], "FAIL", f"图中 {cfg['phase_attrib']}={val!r}，模型为 {want}")
        else:
            rc.ok("R08", x["id"])

    # R09 构件骑墙与设备防碰撞几何核查
    rooms_by_id = {r.get("id"): r for r in model.get("rooms", []) if isinstance(r, dict)}
    for o in model.get("openings", []):
        cad = o.get("cad") or {}
        if not cad.get("insert"):
            continue
        btw = o.get("between") or []
        if len(btw) != 2:
            continue
        ra, rb = rooms_by_id.get(btw[0]), rooms_by_id.get(btw[1])
        bnda = (ra or {}).get("cad", {}).get("boundary")
        bndb = (rb or {}).get("cad", {}).get("boundary")
        if not (bnda and bndb):
            continue
        rc.applicable("R09")
        f = single.get(o["id"])
        pt = f["insert"] if f else cad["insert"]
        da = _dist_pt_to_poly_edges(pt[0], pt[1], bnda)
        db = _dist_pt_to_poly_edges(pt[0], pt[1], bndb)
        if da > 300.0 or db > 300.0:
            rc.add("R09", o["id"], "REVIEW_REQUIRED",
                   f"门窗 {o['id']} 未贴合两侧共享墙（距 {btw[0]}={da:.0f}mm，距 {btw[1]}={db:.0f}mm）")
        else:
            rc.ok("R09", o["id"])

    check_equipment(rc, "R09", model.get("equipment", []), nets, single,doc)

    # R10 中文字体防问号与房间文字自适应防穿墙/防重叠硬核查
    WESTERN_ONLY_FAMILIES = {"arial", "arial narrow", "times new roman", "courier new", "calibri", "verdana", "tahoma"}
    font_checked = 0
    font_bad = []
    room_text_boxes: list[tuple[str, float, float, float, float]] = []

    for ent in doc.modelspace().query("TEXT"):
        txt = ent.dxf.get("text", "") or ""
        if not txt.strip():
            continue
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in txt)
        if has_cjk:
            font_checked += 1
            st_name = ent.dxf.get("style", "Standard")
            st_obj = doc.styles.get(st_name) if st_name in doc.styles else None
            ext_fam = ""
            bigf = ""
            if st_obj is not None:
                try:
                    ext_fam = (st_obj.get_extended_font_data() or ("", False, False))[0] or ""
                except Exception:  # noqa: BLE001
                    ext_fam = ""
                bigf = (st_obj.dxf.get("bigfont", "") or "").strip()
            if (not ext_fam and not bigf) or (ext_fam.strip().lower() in WESTERN_ONLY_FAMILIES):
                font_bad.append(f"{txt[:10]!r}(style={st_name}, family={ext_fam!r})")

        lyr = ent.dxf.get("layer", "")
        if lyr in ("标注-房间信息", "标注-压差梯度", "A-ROOM-TAG"):
            ap = ent.dxf.get("align_point")
            ins_p = ap if ap is not None else ent.dxf.insert
            tx, ty = float(ins_p.x), float(ins_p.y)
            th = float(ent.dxf.get("height", 150.0))
            wf = float(ent.dxf.get("width", 0.9))
            em = sum(0.55 if ord(c) < 128 else 0.95 for c in txt) * wf
            tw = em * th
            room_text_boxes.append((txt, tx - tw / 2.0, ty - th / 2.0, tx + tw / 2.0, ty + th / 2.0))

    rc.applicable("R10")
    if font_bad:
        rc.add("R10", "CJK_FONT", "FAIL",
               f"发现 {len(font_bad)} 处中文文字缺少有效中文字体定义（CAD打开必变问号）：示例 {font_bad[:3]}")
    elif font_checked > 0:
        rc.ok("R10", "CJK_FONT")
    else:
        rc.ok("R10", "NO_CJK_TEXT")

    bound_ids = set()
    for ent in doc.modelspace().query("TEXT MTEXT"):
        if ent.dxf.layer not in ("标注-房间信息", "标注-压差梯度", "A-ROOM-TAG") or not visible(ent, doc):
            continue
        rc.applicable("R10")
        tags = ent.get_xdata("EDCAD_ROOM_ID") if ent.has_xdata("EDCAD_ROOM_ID") else []
        rid = tags[0].value if tags else None
        ext = bbox.extents([ent])
        if rid not in nets or not ext.has_data:
            rc.add("R10", ent.dxf.handle, "FAIL", "可见房间文字缺少有效所属房间或包围盒")
            continue
        bound_ids.add(rid)
        bounds = box(ext.extmin.x, ext.extmin.y, ext.extmax.x, ext.extmax.y)
        if not nets[rid].buffer(0.5).covers(bounds):
            rc.add("R10", rid, "FAIL", f"文字 {ent.plain_text()} 的包围盒穿出所属房间净边界")
        else:
            rc.ok("R10", rid)
    for room in filter(active, model["rooms"]):
        if room["id"] in nets and room["id"] not in bound_ids:
            rc.applicable("R10")
            rc.add("R10", room["id"], "FAIL", "缺少绑定所属房间的可见文字")

    # 检查房间标注文字两两之间是否重叠碰撞
    rc.applicable("R10")
    collisions = []
    for i in range(len(room_text_boxes)):
        t1, ax0, ay0, ax1, ay1 = room_text_boxes[i]
        # 保留 12% 字体外框余量防相邻行紧挨误报
        mx1, my1 = (ax1 - ax0) * 0.08, (ay1 - ay0) * 0.12
        for j in range(i + 1, len(room_text_boxes)):
            t2, bx0, by0, bx1, by1 = room_text_boxes[j]
            mx2, my2 = (bx1 - bx0) * 0.08, (by1 - by0) * 0.12
            ix = min(ax1 - mx1, bx1 - mx2) - max(ax0 + mx1, bx0 + mx2)
            iy = min(ay1 - my1, by1 - my2) - max(ay0 + my1, by0 + my2)
            if ix > 15.0 and iy > 15.0:
                collisions.append(f"{t1!r}×{t2!r}")
    if collisions:
        rc.add("R10", "TEXT_COLLISION", "FAIL", f"图面房间文字发生重叠碰撞（共 {len(collisions)} 处）：{collisions[:4]}")
    else:
        rc.ok("R10", "TEXT_NO_COLLISION")

    check_drawing(rc, model, doc, single, polys, pdf_path or Path(dxf_path).with_suffix(".pdf"), calc_data)
    overrides = list(model.get("criteria_overrides", [])) + list(cfg.get("criteria_overrides", []))
    changed = [("CONFIG", k) for k in DEFAULT_CONFIG if cfg.get(k) != DEFAULT_CONFIG[k]]
    for x in exp:
        for k,default in (("tol_pos",cfg["default_tol_pos"]), ("tol_rot",cfg["default_tol_rot"])):
            if k in x["cad"] and x["cad"][k] != default:
                changed.append((x["id"], k))
    for oid,field in changed:
        entry = next((o for o in overrides if o.get("field")==field and oid in o.get("objects",[])),{})
        if not all(entry.get(k) not in (None,"") for k in ("reason","residual_deviation","reviewer")):
            rc.applicable("R01")
            rc.add("R01",oid,"NOT_RUN","CRITERIA_OVERRIDE_UNDOCUMENTED " + field)
    rc.measurements["criteria_overrides"] = overrides + (calc_data.get("anti_gaming_overrides",[]) if isinstance(calc_data,dict) else [])
    return rc.finalize()


def load_config(path):
    cfg = dict(DEFAULT_CONFIG)
    if path:
        cfg.update(load_json(path))
    return cfg


def main(argv=None):
    ap = argparse.ArgumentParser(description="edcad DXF 回读检查 R01–R10")
    ap.add_argument("model")
    ap.add_argument("dxf")
    ap.add_argument("--pdf")
    ap.add_argument("--calc")
    ap.add_argument("-c", "--config")
    ap.add_argument("-o", "--out")
    ap.add_argument("-q", "--quiet", action="store_true")
    a = ap.parse_args(argv)
    model = load_json(a.model)
    cfg = load_config(a.config)
    cfg_sha = file_sha256(a.config) if a.config else None
    rec = readback(model, canonical_hash(model), a.dxf, cfg, cfg_sha, a.pdf, load_json(a.calc) if a.calc else None)
    rec["inputs"]["model_file"] = str(a.model)
    if a.out:
        dump_json(rec, a.out)
    if not a.quiet:
        print_receipt(rec)
    if rec["overall"] == "ERROR":
        return 3
    return 2 if any(r["status"] in ("FAIL", "ERROR", "NOT_RUN") for r in rec["rules"].values()) else 0


if __name__ == "__main__":
    sys.exit(main())
