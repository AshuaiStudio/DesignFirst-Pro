"""Shared millimetre geometry for model checks, drawing and CAD readback."""

import math
from collections import defaultdict
from shapely.geometry import Polygon, LineString, Point, box
from shapely import affinity
from shapely.ops import unary_union
from cad_standards import WALL_TYPES, infer_room_wall_type


def _extract_wall_segments(rooms: list[dict]) -> list[dict]:
    raw_edges = []
    xs_all = set()
    ys_all = set()
    for r in rooms:
        if r.get("kind") == "external":
            continue
        bnd = (r.get("cad") or {}).get("boundary") or []
        if len(bnd) < 3:
            continue
        for i in range(len(bnd)):
            x1, y1 = float(bnd[i][0]), float(bnd[i][1])
            x2, y2 = (
                float(bnd[(i + 1) % len(bnd)][0]),
                float(bnd[(i + 1) % len(bnd)][1]),
            )
            xs_all.update([round(x1, 1), round(x2, 1)])
            ys_all.update([round(y1, 1), round(y2, 1)])
            raw_edges.append((x1, y1, x2, y2, r))

    xs_sorted = sorted(xs_all)
    ys_sorted = sorted(ys_all)
    seg_map: dict[tuple, list[dict]] = defaultdict(list)

    def add_seg(ax: float, ay: float, bx: float, by: float, room: dict):
        if math.hypot(bx - ax, by - ay) < 5.0:
            return
        p1 = (round(ax, 1), round(ay, 1))
        p2 = (round(bx, 1), round(by, 1))
        if p1 > p2:
            p1, p2 = p2, p1
        key = (p1[0], p1[1], p2[0], p2[1])
        if room not in seg_map[key]:
            seg_map[key].append(room)

    for x1, y1, x2, y2, r in raw_edges:
        if abs(y1 - y2) < 1.0:
            y = round((y1 + y2) / 2.0, 1)
            xa, xb = min(x1, x2), max(x1, x2)
            pts = [xa] + [x for x in xs_sorted if xa + 1.0 < x < xb - 1.0] + [xb]
            for i in range(len(pts) - 1):
                add_seg(pts[i], y, pts[i + 1], y, r)
        elif abs(x1 - x2) < 1.0:
            x = round((x1 + x2) / 2.0, 1)
            ya, yb = min(y1, y2), max(y1, y2)
            pts = [ya] + [y for y in ys_sorted if ya + 1.0 < y < yb - 1.0] + [yb]
            for i in range(len(pts) - 1):
                add_seg(x, pts[i], x, pts[i + 1], r)
        else:
            add_seg(x1, y1, x2, y2, r)

    out = []
    for (x1, y1, x2, y2), adj_rooms in seg_map.items():
        wtypes = [infer_room_wall_type(rm) for rm in adj_rooms]
        wt = max(wtypes, key=lambda w: WALL_TYPES[w]["priority"])
        out.append(
            {
                "x1": x1,
                "y1": y1,
                "x2": x2,
                "y2": y2,
                "length": math.hypot(x2 - x1, y2 - y1),
                "rooms": adj_rooms,
                "wall_type": wt,
                "cutouts": [],
            }
        )
    return out


def net_spaces(rooms):
    strips = defaultdict(list)
    segments = _extract_wall_segments(rooms)
    for seg in segments:
        wall = LineString([(seg["x1"], seg["y1"]), (seg["x2"], seg["y2"])]).buffer(
            WALL_TYPES[seg["wall_type"]]["thickness"] / 2, cap_style="flat"
        )
        for room in seg["rooms"]:
            strips[room["id"]].append(wall)
    result = {}
    for room in rooms:
        points = room.get("cad", {}).get("boundary")
        if not points or len(points) < 3:
            continue
        axis = Polygon(points)
        if axis.is_valid:
            net = axis.difference(unary_union(strips[room["id"]])).simplify(0.01)
            if net.geom_type == "Polygon" and not net.is_empty:
                result[room["id"]] = net
    return result


def footprint(eq, placement=None):
    size = (eq.get("size_target") or {}).get("value") or {}
    placement = eq.get("cad", {}) if placement is None else placement
    origin = placement.get("insert")
    if not origin:
        return None
    contour = eq.get("footprint")
    if contour:
        if not isinstance(contour, list):
            return None
        shape = Polygon(contour)
    elif size.get("w") and size.get("d"):
        w, d = size["w"] / 2, size["d"] / 2
        shape = box(-w, -d, w, d)
    else:
        return None
    if not shape.is_valid:
        return None
    return affinity.translate(
        affinity.rotate(shape, placement.get("rotation", 0), origin=(0, 0)), *origin[:2]
    )


def check_equipment(rc, rule, equipment, nets, placements=None, doc=None):
    bodies, services = [], []
    for eq in equipment:
        eid, rid = eq["id"], eq.get("room")
        rc.applicable(rule)
        if placements is not None and eid not in placements:
            rc.add(rule, eid, "NOT_RUN", "设备缺少可回读的独立图块")
            continue
        body = footprint(eq, placements[eid] if placements is not None else None)
        if doc is not None and placements is not None and body is not None:
            from ezdxf.path import make_path
            from base_scene import visible

            ref = doc.entitydb[placements[eid]["handle"]]
            outlines = []
            for e in ref.virtual_entities():
                if (
                    e.dxftype() == "LWPOLYLINE"
                    and e.closed
                    and e.dxf.layer != "设备-操作检修区"
                    and visible(e, doc)
                ):
                    contour = Polygon(
                        [(p.x, p.y) for p in make_path(e).flattening(0.25)]
                    )
                    if contour.is_valid:
                        outlines.append(contour)
            body = max(outlines, key=lambda p: p.area, default=None)
        if body is None or rid not in nets:
            rc.add(rule, eid, "REVIEW_REQUIRED", "设备本体轮廓或房间净边界待复核")
            continue
        conflict = [other for other, poly in bodies if body.intersection(poly).area > 1]
        if not nets[rid].buffer(0.5).covers(body) or conflict:
            rc.add(rule, eid, "FAIL", f"设备本体穿出房间净边界或与设备相交 {conflict}")
        else:
            rc.ok(rule, eid)
        bodies.append((eid, body))
        clearance = eq.get("service_clearance_mm")
        if clearance is not None:
            services.append((eid, body.buffer(clearance, join_style="mitre")))
    for eid, service in services:
        hits = [
            other
            for other, poly in bodies
            if other != eid and service.intersection(poly).area > 1
        ]
        if hits:
            rc.applicable(rule)
            rc.add(rule, eid, "REVIEW_REQUIRED", f"检修区与设备重叠 {hits}")


def swing_distances(doc, openings, segments, equipment):
    by_id = {e.get_attrib_text("ID"): e for e in doc.modelspace().query("INSERT")}
    bodies = [p for eq in equipment if (p := footprint(eq)) is not None]
    arcs = {}
    for opening in openings:
        oid = opening["id"]
        ins = by_id.get(oid)
        if not ins or not ins.has_attrib("SWING_CLEAR"):
            continue
        sectors = []
        for e in ins.virtual_entities():
            if e.dxftype() == "ARC":
                sectors.append(
                    Polygon(
                        [tuple(e.dxf.center)[:2]]
                        + [tuple(p)[:2] for p in e.flattening(0.2)]
                    )
                )
        if sectors:
            arcs[oid] = unary_union(sectors)
    for oid, sweep in arcs.items():
        ins = by_id[oid]
        pt = Point(ins.dxf.insert.x, ins.dxf.insert.y)
        obs = bodies + [s for k, s in arcs.items() if k != oid]
        axes = [LineString([(s["x1"], s["y1"]), (s["x2"], s["y2"])]) for s in segments]
        host = min(axes, key=pt.distance, default=None)
        host_angle = (
            math.atan2(
                host.coords[1][1] - host.coords[0][1],
                host.coords[1][0] - host.coords[0][0],
            )
            if host
            else 0
        )
        for seg in segments:
            wall = LineString([(seg["x1"], seg["y1"]), (seg["x2"], seg["y2"])])
            # Exclude the host axis, including adjacent portions of a subdivided jamb.
            a, b = wall.coords
            off = (
                abs((pt.x - a[0]) * (b[1] - a[1]) - (pt.y - a[1]) * (b[0] - a[0]))
                / wall.length
            )
            angle = math.atan2(b[1] - a[1], b[0] - a[0])
            if (
                off <= 1
                and abs(math.sin(angle - host_angle)) < 0.001
                and wall.distance(sweep) <= 1
            ):
                continue
            obs.append(
                wall.buffer(
                    WALL_TYPES[seg["wall_type"]]["thickness"] / 2, cap_style="flat"
                )
            )
        if obs:
            ins.get_attrib(
                "SWING_CLEAR"
            ).dxf.text = f"{min(sweep.distance(p) for p in obs):.1f}"
