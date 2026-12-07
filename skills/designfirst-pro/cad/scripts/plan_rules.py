"""方案阶段的空间、物流与条件路线检查。"""

from collections import defaultdict
import math
import heapq
import re
from shapely.geometry import LineString, Polygon, Point
from spatial_geometry import net_spaces, check_equipment
from edcad_common import PERSON_OPENINGS

CLEAN = re.compile(r"万级|千级|百级|ISO\s*[5-8]|[ABCD]级", re.I)
CONTROLLED = re.compile(r"洁净|生物|扩增|酸碱|危化|受控|BSL|PCR|ISO\s*[5-8]", re.I)


def corridor_width(poly):
    if poly is None:
        return 0
    coords = list(poly.simplify(1).exterior.coords)
    candidates = []
    for a, b in zip(coords, coords[1:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        length = math.hypot(dx, dy)
        if length < 100:
            continue
        mid = Point((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
        dx, dy = -dy / length * 1e7, dx / length * 1e7
        ray = LineString([(mid.x - dx, mid.y - dy), (mid.x + dx, mid.y + dy)])
        cut = ray.intersection(poly)
        for part in getattr(cut, "geoms", [cut]):
            if part.length > 1 and part.distance(mid) < 1:
                candidates.append(part.length)
    return min(candidates, default=0)


def site_geometry(element):
    shape = element.get("geometry") or {}
    pts = (
        shape.get("coordinates", shape.get("points", []))
        if isinstance(shape, dict)
        else shape
    )
    kind = shape.get("type", "line").lower() if isinstance(shape, dict) else "line"
    if kind == "polygon":
        ring = pts[0] if pts and isinstance(pts[0][0], list) else pts
        return Polygon(ring) if len(ring) >= 3 else Polygon()
    return (
        LineString(pts)
        if isinstance(pts, (list, tuple)) and len(pts) >= 2
        else LineString()
    )


def site_intersections(elements, line):
    for element in elements:
        cross = line.intersection(site_geometry(element))
        if not cross.is_empty:
            yield element, cross.representative_point()


def check_plan(rc, model, calc):
    rooms = {r["id"]: r for r in model["rooms"]}
    ops = {o["id"]: o for o in model["openings"]}
    routes = {r["id"]: r for r in model["routes"]}
    issues = {i["id"] for i in model.get("issues", [])}
    decisions = {d["id"]: d for d in model.get("decisions", [])}
    ext = {id for id, r in rooms.items() if r.get("kind") == "external"}
    nets = net_spaces(model["rooms"])

    def report(rule, oid, status, message):
        rc.applicable(rule)
        rc.add(rule, oid, status, message)

    check_equipment(rc, "V12", model.get("equipment", []), nets)
    profile = model.get("domain_profile") or {}
    controlled = CONTROLLED.search(str(profile)) or CONTROLLED.search(
        str(model.get("process_steps", []))
    )
    process_rooms = {
        rid for step in model.get("process_steps", []) for rid in step.get("rooms", [])
    }
    requested_by_room = {
        entry.get("room_id"): entry["requested_area_m2"]
        for entry in model.get("input_ledger", [])
        if "requested_area_m2" in entry and entry.get("room_id")
    }
    for rid, r in rooms.items():
        if rid in requested_by_room and requested_by_room[rid] != r.get(
            "requested_area_m2"
        ):
            report("V16", rid, "FAIL", "房间须保留需求台账中的客户原始面积")
        if (
            (
                controlled
                and rid in process_rooms
                or CONTROLLED.search(str(r.get("cleanliness") or ""))
            )
            and r.get("kind") != "external"
            and not r.get("hazard_class")
        ):
            report("V17", rid, "NOT_RUN", "受控活动缺少 hazard_class")
        req = r.get("requested_area_m2")
        if isinstance(req, dict):
            req = req.get("value")
        if req is None:
            continue
        if type(req) not in (int, float) or not math.isfinite(req) or req <= 0:
            report("V16", rid, "FAIL", "原始需求面积无效")
            continue
        areas = [
            v
            for v in [
                (r.get("area_target") or {}).get("value"),
                nets[rid].area / 1e6 if rid in nets else None,
            ]
            if isinstance(v, (int, float))
        ]
        if areas and min(areas) < req * 0.85:
            d = decisions.get(r.get("capacity_decision") or r.get("decision")) or {}
            supported = (
                d.get("type")
                in {
                    "original_target_verification",
                    "representative_process_trial",
                    "expansion_or_relocation",
                }
                and d.get("evidence")
                and d.get("status") in {"confirmed", "proposed"}
            )
            report(
                "V16",
                rid,
                "REVIEW_REQUIRED" if supported else "FAIL",
                f"原需 {req:g} m²，当前 {min(areas):.2f} m²；容量处置 {d.get('id', '缺失')}",
            )
    for step in model.get("process_steps", []):
        for rid in step.get("rooms", []):
            room = rooms.get(rid, {})
            if re.search(
                "办公|休息|茶水", room.get("name", "") + " " + room.get("function", "")
            ) and (
                step.get("kind") in {"main", "waste", "mep"}
                or CONTROLLED.search(str(step))
            ):
                report("V15", step["id"], "FAIL", "工序与办公/休息用途不兼容")
            required = set(step.get("required_equipment", []))
            available = {
                item.get(k)
                for item in model.get("equipment", [])
                if item.get("room") in step.get("rooms", [])
                for k in ("name", "id", "requirement_key")
            }
            if required - available:
                report(
                    "V15",
                    step["id"],
                    "FAIL",
                    f"所需设备缺失 {sorted(required - available)}",
                )
            for key, want in (step.get("env_requirements") or {}).items():
                actual = room.get(key)
                if isinstance(actual, dict):
                    actual = actual.get("value")
                if actual != want:
                    report("V15", step["id"], "FAIL", f"{rid} 环境要求 {key} 未满足")
    elements = model.get("uncertain_site_elements", [])
    for element in elements:
        if (
            not element.get("id")
            or not element.get("description")
            or element.get("issue") not in issues
            or site_geometry(element).is_empty
        ):
            report(
                "V04",
                str(element.get("id")),
                "FAIL",
                "待核构件缺少几何、说明或有效问题单",
            )
    from render_cad import route_paths

    paths = route_paths(model) if elements else {}
    for rid, rt in routes.items():
        pts = paths.get(rid, [])
        if elements and len(pts) < 2:
            report("V04", rid, "NOT_RUN", "缺少路线几何，无法比对现场待核构件")
        if len(pts) >= 2:
            for element, _ in site_intersections(elements, LineString(pts)):
                if element.get("issue") not in (rt.get("pending_risks") or []) + (
                    rt.get("issues") or []
                ):
                    report(
                        "V04",
                        rid,
                        "FAIL",
                        f"穿越待核构件 {element['id']}，未登记 {element.get('issue')}",
                    )
        nodes, via, cat = rt.get("nodes", []), rt.get("via", []), rt.get("category")
        if cat != "evacuation" and not rt.get("roles"):
            report("V05", rid, "FAIL", "路线未指定准入角色")
        if len(nodes) < 2:
            continue
        start, end = (
            (nodes[-1], nodes[0])
            if cat in {"product", "waste"}
            else (nodes[0], nodes[-1])
        )
        if cat in {"staff", "material", "product", "waste"} and (
            start not in ext or rooms.get(end, {}).get("kind") != "room"
        ):
            report("V09", rid, "FAIL", "路线须连接外部入口及终端功能房")
        segments = rt.get("segments")
        if segments is not None and len(segments) != len(via):
            report("V09", rid, "FAIL", "条件路线段数与开口数不符")
        for i, (a, b, oid) in enumerate(zip(nodes, nodes[1:], via)):
            ra, rb, o = rooms.get(a, {}), rooms.get(b, {}), ops.get(oid, {})
            if ra.get("floor") != rb.get("floor") and not {
                ra.get("kind"),
                rb.get("kind"),
            } & {"stair", "lift"}:
                report("V09", rid, "FAIL", "跨层路线缺少楼梯或电梯节点")
            seg = (
                segments[i]
                if segments and i < len(segments)
                else {"state": "design_proposed"}
            )
            state = seg.get("state", seg.get("status"))
            if (
                state not in {"verified_existing", "design_proposed", "site_pending"}
                or seg.get("from", a) != a
                or seg.get("to", b) != b
                or seg.get("via", oid) != oid
            ):
                report("V09", rid, "FAIL", "条件段状态、节点或开口错误")
            elif state == "site_pending":
                ok = seg.get("issue") in issues and bool(
                    str(seg.get("fallback_note") or "").strip()
                )
                report(
                    "V09",
                    rid,
                    "REVIEW_REQUIRED" if ok else "FAIL",
                    f"现场待核段 {oid} 须有问题单与备选路线",
                )

            def classified(room):
                return CLEAN.search(
                    str((room.get("cleanliness") or {}).get("value", ""))
                )

            if (
                cat in {"material", "sample"}
                and classified(rb)
                and not classified(ra)
                and o.get("type") != "passbox"
            ):
                buffer = ra.get("function_type") in {
                    "airlock",
                    "material_airlock",
                    "material_purification",
                } or re.search("物净|物料气闸|物料缓冲", ra.get("name", ""))
                isolated = (
                    buffer
                    and i > 0
                    and via[i - 1] != oid
                    and all(
                        ops.get(d, {}).get("type") in {"door", "double_door"}
                        for d in [via[i - 1], oid]
                    )
                )
                decision = decisions.get(rt.get("isolation_decision"), {})
                if not isolated:
                    exception = (
                        decision.get("status") == "confirmed"
                        and decision.get("conditions")
                        and decision.get("reason")
                    )
                    report(
                        "V17",
                        rid,
                        "REVIEW_REQUIRED" if exception else "FAIL",
                        f"{b} 物料洁净边界缺物净气闸或传递窗",
                    )
    # A widest-path search retains the narrowest door/corridor of the best physically connected path.
    adj = defaultdict(list)
    for oid, o in ops.items():
        pair = o.get("between", [])
        if (
            len(pair) != 2
            or o.get("type") not in PERSON_OPENINGS
            or o.get("construction_state") in {"blocked", "candidate_tbd"}
        ):
            continue
        width = (o.get("clear_width_target") or {}).get("value") or 0
        for rid in pair:
            if rooms.get(rid, {}).get("kind") == "corridor":
                width = min(width, corridor_width(nets.get(rid)))
        for a, b in (pair, pair[::-1]):
            adj[a].append((b, width, oid))
    best = {}
    queue = [(-math.inf, r, []) for r in sorted(ext)]
    heapq.heapify(queue)
    while queue:
        neg, r, path = heapq.heappop(queue)
        if r in best:
            continue
        best[r] = (-neg, path)
        if rooms[r].get("through_allowed") is False and r not in ext:
            continue
        for other, w, oid in adj[r]:
            if other not in best:
                heapq.heappush(queue, (-min(-neg, w), other, path + [oid]))
    checks = [
        (e["id"], e.get("room"), min(s.get("w", 0), s.get("d", 0)) + 150, e)
        for e in model.get("equipment", [])
        if (s := e.get("ship_size_mm"))
    ]
    for check in (calc or {}).get("transport_checks", []):
        eq = next(
            (
                e
                for e in model.get("equipment", [])
                if e["id"] == check.get("equipment_id")
                or e.get("name") == check.get("name")
            ),
            {},
        )
        if check.get("fits_freight_lift") is False:
            delivery = eq.get("delivery_exception") or {}
            if not delivery.get("condition") or delivery.get("issue") not in issues:
                report("V16",check["name"],"FAIL","设备超货梯净宽；拆装或吊装进场须登记条件和有效问题单")
        checks.append(
            (check["name"], check["room_id"], check["required_clear_door_w_mm"], eq)
        )
    for eid, rid, need, eq in checks:
        width, path = best.get(rid, (0, []))
        declared = eq.get("delivery_route")
        if not declared:
            declared = next((route for route in routes.values()
                             if route.get("category")=="equipment" and route.get("nodes",[])[-1:]==[rid]), None)
        if declared:
            route = routes.get(declared, {}) if isinstance(declared, str) else declared
            nodes = route.get("nodes", [])
            path = route.get("via", [])
            widths = [
                next(
                    (w for next_id, w, oid in adj[a] if next_id == b and oid == door), 0
                )
                for a, b, door in zip(nodes, nodes[1:], path)
            ]
            width = (
                min(widths, default=0)
                if nodes
                and nodes[0] in ext
                and all(rooms.get(n,{}).get("through_allowed") is not False for n in nodes[1:-1])
                and nodes[-1] == rid
                and len(nodes) == len(path) + 1
                else 0
            )
        special = eq.get("delivery_exception") or {}
        valid_special = special.get("condition") and special.get("issue") in issues
        if special and not valid_special:
            report("V16", eid, "FAIL", "特殊运输进场缺条件或有效问题单")
        status = "REVIEW_REQUIRED" if width >= need or valid_special else "FAIL"
        report(
            "V16",
            eid,
            status,
            f"搬运路径 {path} 最窄 {width:.0f} mm，要求 {need:.0f} mm；转角与净高待深化核实",
        )
        rc.measurements.setdefault("delivery_routes", {})[eid] = {
            "via": path,
            "min_clear_mm": width,
            "required_mm": need,
        }
    criteria = profile.get("egress_criteria", {})
    evacuation = {
        oid
        for rt in routes.values()
        if rt.get("category") == "evacuation"
        for oid in rt.get("via", [])
    }
    exits = [
        o
        for o in ops.values()
        if o.get("type") in PERSON_OPENINGS
        and ext.intersection(o.get("between", []))
        and o.get("construction_state") != "blocked"
        and (
            o.get("is_safety_exit")
            or o["id"] in evacuation
            or any(
                "安全出口" in rooms.get(r, {}).get("name", "")
                for r in o.get("between", [])
            )
        )
    ]
    widths = [(o.get("clear_width_target") or {}).get("value") or 0 for o in exits]
    required_width = max(800, criteria.get("minimum_width_mm", 800))
    count = len({rid for o in exits for rid in o["between"] if rid in ext})
    failed = count < criteria.get("exit_count", 1) or any(
        w < required_width for w in widths
    )
    report(
        "V08",
        "疏散初筛",
        "FAIL" if failed else "REVIEW_REQUIRED",
        f"识别外部出口节点 {count}，门净宽 {widths} mm，筛查下限 {required_width} mm；建筑专业按使用性质、楼层、防火分区及 GB 55037—2022 第7章核实出口独立性和适用数量。",
    )
