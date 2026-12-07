"""Model facts shared by the plan, its validation and the independent drawing readback."""

from collections import Counter
import math
import re
from shapely.geometry import Polygon

from edcad_common import PERSON_OPENINGS

STATES = ("new", "existing_retained", "blocked", "candidate_tbd")
ENV_FIELDS = {"cleanliness": "洁净度", "temp_rh": "温湿度", "dew_point": "露点", "pressure_regime": "压差"}


def active(room):
    return room.get("phase") == "current" and room.get("kind") in ("room", "corridor")


def geometry_model(model):
    rooms = []
    for room in model.get("rooms", []) or []:
        if not isinstance(room, dict):
            continue
        cad = dict(room["cad"]) if isinstance(room.get("cad"), dict) else {}
        geo = room.get("planning_geometry") or {}
        if isinstance(geo, list):
            geo = {"polygon": geo}
        elif not isinstance(geo, dict):
            geo = {}
        points = cad.get("boundary") or next(
            (
                geo[k]
                for k in ("shell", "boundary", "polygon_mm", "polygon", "points", "vertices")
                if geo.get(k)
            ),
            [],
        )
        if (
            points
            and len(points) >= 3
            and all(
                isinstance(p, (list, tuple))
                and len(p) >= 2
                and all(isinstance(v, (int, float)) and math.isfinite(v) for v in p[:2])
                for p in points
            )
        ):
            boundary = [p[:2] for p in points]
            if boundary[0] == boundary[-1]:
                boundary.pop()
            if len(boundary) >= 3:
                cad["boundary"] = boundary
                label = geo.get("label_xy") or list(Polygon(boundary).representative_point().coords[0])
                cad.setdefault("insert", label)
        normalized = {**room, "cad": cad}
        for key in ("cleanliness", "temp_rh", "dew_point"):
            if room.get(key) is not None and not isinstance(room[key], dict):
                normalized[key] = {"value": room[key]}
        rooms.append(normalized)
    return {**model, "rooms": rooms}


def env_values(room):
    result = {}
    for key in ENV_FIELDS:
        field = room.get(key)
        value = field.get("value") if isinstance(field, dict) else field
        if value is None or value == "" or (key == "pressure_regime" and value == 0):
            continue
        text = f"{value:+g}Pa" if key == "pressure_regime" and isinstance(value, (int, float)) else str(value)
        if isinstance(field, dict) and field.get("status") in ("pending", "tentative", "site_pending"):
            text += "（待核）"
        result[key] = text
    return result


def environment_rows(room):
    # A searchable row is self-contained in both the DXF and the printed PDF.
    return [f"{room['id']}  {ENV_FIELDS[key]}  {value}" for key, value in env_values(room).items()]


def access_gaps(model, usable_openings):
    missing = []
    for room in filter(active, model["rooms"]):
        rid = room["id"]
        neighbors = set()
        for op in usable_openings:
            between = op.get("between") or []
            if (
                op.get("type") in PERSON_OPENINGS
                and op.get("construction_state", "new") != "blocked"
                and rid in between
            ):
                neighbors.update(set(between) - {rid})
        hub = re.search("更衣|一更|二更|缓冲|气闸", room.get("name", "") + str(room.get("function", "")))
        if len(neighbors) < (2 if hub else 1):
            missing.append(rid)
    return missing


def coverage(model, usable_openings, expressed=None, required=None, blocks=None, closed=None):
    rooms = [r for r in model["rooms"] if active(r)]
    controlled = [r["id"] for r in model["rooms"] if env_values(r)]
    missing = access_gaps(model, usable_openings)
    categories = set(model.get("project", {}).get("required_route_categories", []))
    return {
        "rooms_total": len(rooms),
        "access_checked": len(rooms),
        "rooms_with_access": len(rooms) - len(missing),
        "missing_access": missing,
        "controlled_rooms": len(controlled),
        "expressed_rooms": None if expressed is None else len(set(controlled) & expressed),
        "missing_environment": None if expressed is None else sorted(set(controlled) - expressed),
        "equipment_required": required,
        "model_instances": len(model.get("equipment", [])),
        "drawing_blocks": blocks,
        "route_categories_required": len(categories),
        "route_categories_closed": None if closed is None else len(categories & closed),
        "missing_route_categories": None if closed is None else sorted(categories - closed),
    }


def calc_errors(model, calc):
    from edcad_common import runtime_identity
    proj = model["project"]
    basis = model.get("sizing_basis", {})
    errors = []
    if calc.get("source_sha256") != runtime_identity()["source_sha256"]:
        errors.append("CALC_SOURCE_STALE")
    if (
        calc.get("calc_type") != "scheme_sizing_calc"
        or calc.get("project_id") != proj.get("id")
        or calc.get("project_tier") != proj.get("tier", "L2")
    ):
        errors.append("CALC_PROJECT_OR_TIER")
    digest = calc.get("input_sha256")
    if not re.fullmatch("[a-f0-9]{64}", str(digest)) or (
        basis.get("input_sha256") and digest != basis["input_sha256"]
    ):
        errors.append("CALC_INPUT_HASH")
    if calc.get("units") != {"length": "mm", "area": "m2"} or proj.get("units") != "mm":
        errors.append("CALC_UNITS")
    rows = calc.get("room_min_areas")
    ids = {r["id"] for r in model["rooms"]}
    if not basis.get("room_ids") or not basis.get("input_sha256"):
        errors.append("CALC_BASIS_MISSING")
    covered = calc.get("covered_room_ids")
    if not isinstance(covered, list) or not all(isinstance(x, str) for x in covered):
        covered = []
    if (
        not isinstance(rows, dict)
        or not rows
        or not set(rows) <= ids
        or set(rows) != set(basis.get("room_ids", []))
        or set(rows) != set(covered)
        or not all(
            isinstance(v, dict)
            and v.get("room_id") == k
            and isinstance(v.get("min_area_m2"), (int, float))
            and isinstance(v.get("min_short_side_mm"), (int, float))
            for k, v in rows.items()
        )
    ):
        errors.append("CALC_ROOM_COVERAGE")
    if (
        not isinstance(calc.get("site_balance"), dict)
        or type(calc["site_balance"].get("fits_site")) is not bool
    ):
        errors.append("CALC_SITE_BALANCE")
    for key in (
        "throughput",
        "equipment_requirements",
        "transport_checks",
        "load_alerts",
        "anti_gaming_violations",
        "anti_gaming_overrides",
    ):
        if not isinstance(calc.get(key), list) or not all(isinstance(v, dict) for v in calc[key]):
            errors.append("CALC_STRUCTURE_" + key)
    required_fields = {
        "equipment_requirements": ("room", "key", "count"),
        "throughput": ("room", "id", "required_units"),
        "transport_checks": ("room_id", "required_clear_door_w_mm"),
        "load_alerts": ("room_id", "name", "equiv_load_kpa", "allowable_kpa", "action"),
    }
    for key, fields in required_fields.items():
        rows = calc.get(key)
        if isinstance(rows, list) and all(isinstance(v, dict) for v in rows):
            if any(any(f not in v for f in fields) for v in rows):
                errors.append("CALC_STRUCTURE_" + key)
            if key == "equipment_requirements" and any(
                type(v.get("count")) is not int
                or v["count"] < 1
                or not isinstance(v.get("key"), str)
                or v.get("room") not in ids
                for v in rows
            ):
                errors.append("CALC_EQUIPMENT_REQUIREMENT")
            if key == "transport_checks" and any(
                not isinstance(v.get("required_clear_door_w_mm"), (int, float)) for v in rows
            ):
                errors.append("CALC_TRANSPORT_WIDTH")
    return errors


def equipment_balance(model, calc):
    wanted = Counter()
    for row in calc.get("equipment_requirements", []):
        wanted[(row["room"], row["key"])] += row["count"]
    actual = Counter((e.get("room"), e.get("sizing_key", e.get("id"))) for e in model.get("equipment", []))
    errors = []
    for row in calc.get("throughput", []):
        if wanted[row.get("room"), row.get("id")] != row.get("required_units"):
            errors.append(f"THROUGHPUT_COUNT {row.get('id')}")
    for key in wanted.keys() | actual.keys():
        if wanted[key] != actual[key]:
            errors.append(f"INSTANCE_COUNT {key}: {actual[key]}/{wanted[key]}")
    ids = set()
    for eq in model.get("equipment", []):
        eid = eq.get("id")
        dims = (eq.get("size_target") or {}).get("value") or {}
        if (
            not isinstance(dims, dict)
            or not eid
            or eid in ids
            or not all(
                isinstance(dims.get(k), (int, float)) and math.isfinite(dims[k]) and dims[k] > 0
                for k in ("w", "d")
            )
        ):
            errors.append(f"INSTANCE_ENVELOPE {eid}")
        if re.search(r"(?:[×*xX]\s*(?:[2-9]|[1-9]\d+)\b|(?:[2-9]|[1-9]\d+)\s*台)", eq.get("name", "")):
            errors.append(f"INSTANCE_MULTIPLICITY {eid}")
        ids.add(eid)
    return sum(wanted.values()), errors
