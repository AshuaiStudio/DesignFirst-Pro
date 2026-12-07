"""Compare printed entities with model requirements, independently of hidden DXF attributes."""

from collections import defaultdict
import math
from pathlib import Path

from ezdxf import bbox
from ezdxf.path import make_path
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union
from shapely.affinity import translate

from base_scene import visible
from cad_standards import WALL_TYPES, resolve_route_layer
from edcad_common import file_sha256
from model_coverage import access_gaps, active, coverage, environment_rows
from spatial_geometry import _extract_wall_segments, net_spaces


def check_drawing(rc, model, doc, by_id, polygons, pdf_path, calc):
    msp = doc.modelspace()

    def record(rule, oid, ok, message, missing=False):
        rc.applicable(rule)
        rc.add(rule, oid, "PASS" if ok else ("NOT_RUN" if missing else "FAIL"), message)

    room_map = {r["id"]: r for r in model["rooms"]}
    plan_bounds = net_spaces(model["rooms"])
    hidden = [Polygon(p["pts"]) for p in polygons]
    for rid, r in room_map.items():
        if not active(r):
            continue
        boundary = plan_bounds.get(rid)
        geo = r.get("planning_geometry")
        holes = geo.get("holes") if isinstance(geo, dict) else None
        mapped = rid in by_id and boundary is not None and not holes
        mapped = mapped and any(boundary.boundary.hausdorff_distance(p.boundary) <= 1 for p in hidden)
        for rule in ("R09","R10"):
            record(rule, rid, mapped, "ROOM_MAPPING_MISSING 缺少图签或匹配的闭合边界", True)

    walls = defaultdict(list)
    routes = defaultdict(list)
    texts = set()
    closed_walls = []
    compact = lambda s: "".join(s.split())
    for ent in msp:
        if not visible(ent, doc):
            continue
        layer, kind = ent.dxf.layer, ent.dxftype()
        if kind in ("TEXT", "MTEXT"):
            texts.add(compact(ent.plain_text()))
        if (
            layer.startswith("隔墙-")
            and layer != "隔墙-构造纹理"
            and kind in ("LINE", "LWPOLYLINE", "POLYLINE")
        ):
            pts = [(p.x, p.y) for p in make_path(ent).flattening(0.5)]
            if len(pts) >= 2:
                line = LineString(pts)
                walls[layer].append(line)
                if line.is_ring:
                    closed_walls.append(line)
        if layer.startswith("流线-") and kind in ("LWPOLYLINE", "POLYLINE") and ent.has_xdata("EDCAD"):
            tags = ent.get_xdata("EDCAD")
            if tags:
                routes[tags[0].value].append(
                    (layer, LineString([(v.x, v.y) for v in make_path(ent).flattening(0.5)]))
                )
    wall_lines = {layer: unary_union(lines) for layer, lines in walls.items()}
    all_walls = unary_union(list(wall_lines.values()))
    openings = [o for o in model.get("openings", []) if o.get("construction_state") != "blocked"]
    segments = _extract_wall_segments(model["rooms"])
    edges = [LineString([(s["x1"], s["y1"]), (s["x2"], s["y2"])]) for s in segments]
    cuts = defaultdict(list)
    usable = []
    for op in openings:
        oid = op["id"]
        item = by_id.get(oid)
        pos = (op.get("cad") or {}).get("insert")
        if not item or not pos or not edges:
            record("R11", oid, False, "OPENING_GEOMETRY_MISSING", True)
            continue
        pt = Point(pos)
        idx = min(range(len(edges)), key=lambda j: edges[j].distance(pt))
        edge = edges[idx]
        a, b = edge.coords
        ux, uy = (b[0] - a[0]) / edge.length, (b[1] - a[1]) / edge.length
        center = edge.interpolate(edge.project(pt))
        width = (op.get("clear_width_target") or {}).get("value", 0)
        thick = WALL_TYPES[segments[idx]["wall_type"]]["thickness"]
        if not width or pt.distance(center) > 250:
            record("R11", oid, False, "OPENING_HOST_OR_WIDTH")
            continue
        cut = LineString(
            [(center.x + side * width * ux / 2, center.y + side * width * uy / 2) for side in (-1, 1)]
        )
        for j, line in enumerate(edges):
            if line.intersection(cut.buffer(0.1, cap_style=2)).length > 1:
                cuts[j].append(cut)
        # The middle of the entire aperture must be clear on both faces and the centreline.
        inner = cut.interpolate(2), cut.interpolate(cut.length - 2)
        region = LineString(inner).buffer(thick / 2 + 2, cap_style=2)
        open_gap = all_walls.intersection(region).length <= 5
        record("R12", oid, open_gap, "WALL_THROUGH_OPENING")
        ins = doc.entitydb[item["handle"]]
        parts = [
            e
            for e in ins.virtual_entities()
            if e.dxftype() in ("LINE", "LWPOLYLINE", "POLYLINE", "ARC", "CIRCLE") and visible(e, doc)
        ]
        vertices = [v for e in parts for v in make_path(e).flattening(1)]
        projected = [(v.x - pt.x) * ux + (v.y - pt.y) * uy for v in vertices]
        extent = max(projected) - min(projected) if projected else 0
        ok = visible(ins, doc) and width - 3 <= extent <= width + max(85, width * 0.45)
        if ok:
            normal = [-(v.x - pt.x) * uy + (v.y - pt.y) * ux for v in vertices]
            depth = max(normal) - min(normal)
            kind = op.get("type")
            ok = (
                min(projected) <= -width / 2 + 3
                and max(projected) >= width / 2 - 3
                and depth >= min(thick, 50) - 3
            )
            if kind == "passbox":
                ok = ok and depth >= max(440, thick + 300) - 3
            sliding = "sliding" in op.get("subtype", "").lower() or any(
                marker in op.get("name", "") for marker in ("推拉", "平移", "快速", "卷帘")
            )
            if kind in ("door", "double_door") and not sliding:
                ok = ok and depth >= 0.49 * width and any(e.dxftype() == "ARC" for e in parts)
        record("R11", oid, ok, "OPENING_BLOCK_ENVELOPE")
        if open_gap and ok:
            usable.append(op)

    for j, (edge, seg) in enumerate(zip(edges, segments)):
        meta = WALL_TYPES[seg["wall_type"]]
        a, b = edge.coords
        nx, ny = -(b[1] - a[1]) / edge.length, (b[0] - a[0]) / edge.length
        strip = unary_union([c.buffer(0.8, cap_style=2) for c in cuts[j]])
        required = edge.difference(strip)
        faces = wall_lines.get(meta["layer"], LineString()).buffer(1)
        gap = sum(
            translate(
                required, xoff=sign * nx * meta["thickness"] / 2, yoff=sign * ny * meta["thickness"] / 2
            )
            .difference(faces)
            .length
            for sign in (-1, 1)
        )
        record("R11", ",".join(r["id"] for r in seg["rooms"]), gap <= 4, f"WALL_COVERAGE {gap:.1f} mm")

    gaps = access_gaps(model, usable)
    for r in filter(active, model["rooms"]):
        rid = r["id"]
        bound = plan_bounds.get(rid)
        ring = bound is not None and any(x.hausdorff_distance(bound.boundary) < 180 for x in closed_walls)
        record("R12", rid, rid not in gaps and not ring, "ROOM_CLOSED_RING_OR_NO_ACCESS")

    for eq in model.get("equipment", []):
        eid = eq["id"]
        row = by_id.get(eid)
        size = (eq.get("size_target") or {}).get("value") or {}
        ok = False
        if row:
            ins = doc.entitydb[row["handle"]]
            geom = [
                e
                for e in doc.blocks[ins.dxf.name]
                if e.dxftype() in ("LINE", "LWPOLYLINE", "POLYLINE", "CIRCLE", "ARC") and visible(e, doc)
            ]
            extent = bbox.extents(geom)
            ok = (
                visible(ins, doc)
                and extent.has_data
                and all(
                    abs(actual - want) <= 2
                    for actual, want in [
                        (extent.size.x * abs(ins.dxf.get("xscale", 1)), size.get("w", 0)),
                        (extent.size.y * abs(ins.dxf.get("yscale", 1)), size.get("d", 0)),
                    ]
                )
            )
        record("R11", eid, ok, "EQUIPMENT_BLOCK_ENVELOPE")
    expected = {e["id"] for e in model.get("equipment", [])}
    blocks = [
        e.get_attrib_text("ID", "")
        for e in msp.query("INSERT")
        if e.dxf.name.startswith("EDC_EQUIP") or e.get_attrib_text("ID", "") in expected
    ]
    record("R13", "V20", len(blocks) == len(expected) and set(blocks) == expected, "EQUIPMENT_DXF_COUNT")
    required = None
    if calc is None:
        record("R13", "V20_CALC", False, "CALC_MISSING", True)
    if calc is not None:
        from model_coverage import calc_errors, equipment_balance

        errors = calc_errors(model, calc) if isinstance(calc, dict) else ["CALC_STRUCTURE"]
        if not errors:
            required, errors = equipment_balance(model, calc)
        record("R13", "V20_CALC", not errors, "; ".join(errors))

    closed = set()
    ops = {o["id"]: o for o in usable}
    for rt in model.get("routes", []):
        rid = rt["id"]
        lines = routes[rid]
        if len(lines)>1 and all(layer==lines[0][0] for layer,_ in lines):
            from shapely.ops import linemerge
            joined = linemerge([line for _,line in lines])
            if joined.geom_type=="LineString":
                lines=[(lines[0][0],joined)]
        if lines:
            from plan_rules import site_intersections
            for element,_ in site_intersections(model.get("uncertain_site_elements",[]),lines[0][1]):
                record("R11",rid,compact(f"待核 {element['id']} {element.get('issue','')}") in texts,"SITE_MARK_MISSING")
                record("R11",rid,element.get("issue") in (rt.get("pending_risks") or [])+(rt.get("issues") or []),"SITE_RISK_MISSING "+element["id"])
        via = rt.get("via", [])
        nodes = rt.get("nodes", [])
        ok = (
            len(lines) == 1
            and lines[0][0] == resolve_route_layer(rt.get("category", ""))
            and len(nodes) >= 2
            and len(via) == len(nodes) - 1
        )
        if ok:
            line = lines[0][1]
            ok = all(
                oid in ops
                and set(ops[oid].get("between", [])) == set(nodes[k : k + 2])
                and line.distance(Point(ops[oid]["cad"]["insert"])) <= 250
                for k, oid in enumerate(via)
            )
            for node, oid, coord in [
                (nodes[0], via[0], line.coords[0]),
                (nodes[-1], via[-1], line.coords[-1]),
            ]:
                poly = plan_bounds.get(node)
                point = Point(coord)
                ok = ok and (
                    poly.distance(point) <= 2
                    if poly is not None
                    else point.distance(Point(ops[oid]["cad"]["insert"])) <= 550
                )
        record("R11", rid, ok, "ROUTE_VISIBLE_CONTINUITY")
        if ok:
            closed.add(rt["category"])

    pdf_lines = set()
    pdf = Path(pdf_path)
    if pdf.is_file():
        from pypdf import PdfReader

        rc.inputs["pdf_sha256"] = file_sha256(pdf)
        try:
            for page in PdfReader(pdf).pages:
                pdf_lines.update(compact(line) for line in page.extract_text().splitlines())
        except Exception as exc:
            record("R14", "PDF", False, f"PDF_READ_ERROR {exc}")
    import pymupdf as fitz
    detail_layouts = [name.split("_")[0] for name in doc.layouts.names() if "_关键节点详图" in name]
    details = []
    if pdf.is_file():
        import re
        try:
            with fitz.open(pdf) as parsed:
                for i,page in enumerate(parsed):
                    spans = [sp for block in page.get_text("dict")["blocks"] for ln in block.get("lines",[]) for sp in ln["spans"]]
                    titles = [sp["text"] for sp in spans if "关键节点局部详图" in sp["text"]]
                    if titles:
                        codes = [sp for sp in spans if "mm " in sp["text"]]
                        scale_match = re.search(r"1\s*:\s*(\d+)"," ".join(titles))
                        details.append({"page":i+1,"label_min_pt":min((sp["size"] for sp in codes),default=0),
                                        "door_count":len(codes),"scale":int(scale_match[1]) if scale_match else 0})
        except (RuntimeError,ValueError) as exc:
            record("R14","PDF",False,f"PDF_READ_ERROR {exc}")
    rc.measurements["detail_legibility"] = details
    primary = next((lo for lo in doc.layouts if lo.name.startswith("FA-01")),None)
    view = next((e for e in primary.query("VIEWPORT") if e.dxf.id>1),None) if primary else None
    scale = view.dxf.view_height / view.dxf.height if view else None
    rc.measurements["main_scale_denom"] = round(scale,2) if scale else None
    if detail_layouts or model.get("key_nodes") or (scale and scale>300):
        record("R14","DETAIL_PAGES",len(details)==len(detail_layouts) and bool(details) and all(d["label_min_pt"]>=6 and 100<=d["scale"]<=300 for d in details),"DETAIL_MISSING_OR_UNREADABLE")
    expressed = set()
    for room in model["rooms"]:
        rows = environment_rows(room)
        if not rows:
            continue
        missing = [row for row in rows if compact(row) not in texts or compact(row) not in pdf_lines]
        record("R14", room["id"], not missing, "ENVIRONMENT_LOST " + str(missing), not pdf.is_file())
        if not missing:
            expressed.add(room["id"])
    rc.measurements["coverage_ledger"] = coverage(model, usable, expressed, required, len(blocks), closed)
