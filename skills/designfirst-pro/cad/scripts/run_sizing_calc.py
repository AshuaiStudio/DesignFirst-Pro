"""方案级工程测算。经验参数按项目适用范围复核，投资运维档位独立于合规条件。"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from edcad_common import TOOL_VERSION, canonical_hash, dump_json, load_json, now_iso  # noqa: E402

PHYSICAL_BOUNDS = {
    "min_circulation_factor": 1.30,
    "min_staffed_op_front_mm": 900.0,
    "max_equipment_utilization": 0.92,
    "min_locker_area_per_person_m2": 0.50,
    "min_airlock_area_per_person_m2": 1.20,
}


def compute_sizing(inp: dict) -> dict:
    positive = set("batch_capacity cycle_hours shift_hours utilization w_mm d_mm ship_w_mm freight_lift_door_w_mm circulation_factor stack_height_m ceiling_height_m ach safety_factor freight_lift_door_w_mm allowable_floor_load_kpa corridor_grossing_factor turnover_days".split())
    integers = set("redundancy count max_shift_staff max_batch_entry".split())
    def check_values(obj, path):
        for key, val in obj.items():
            field = f"{path}.{key}"
            if isinstance(val, dict):
                check_values(val, field)
            elif isinstance(val, list):
                for i, row in enumerate(val):
                    if isinstance(row, dict):
                        check_values(row, f"{field}[{i}]")
            elif key in positive | integers or key.endswith(("_mm", "_m2", "_m3", "_kg", "_hours")) or key == "daily_demand" or type(val) in (float, int):
                if type(val) not in (float, int) or not math.isfinite(val) or val < 0 or (key in positive and val == 0) or (key in integers and val != int(val)) or (key == "utilization" and val > 1):
                    raise ValueError(f"SIZING_INPUT_RANGE {field}={val!r}")
    check_values(inp, "sizing_input")
    tier = inp.get("project_tier", "L2")
    site = inp.get("site") or {}
    allow_load = float(site.get("allowable_floor_load_kpa", 2.5))
    lift_door_w = float(site.get("freight_lift_door_w_mm", 1400))

    anti_gaming_violations: list[dict] = []
    anti_gaming_overrides: list[dict] = []

    def check_bound(obj_id: str, param: str, actual_val: float, limit_val: float, cmp: str, override_reason: str | None):
        violated = (actual_val < limit_val - 1e-6) if cmp == "min" else (actual_val > limit_val + 1e-6)
        if not violated:
            return
        msg = f"{param}={actual_val} 超出本方案经验参数{'下限' if cmp=='min' else '上限'} {limit_val}"
        if (override_reason or "").strip():
            review = next((o for o in inp.get("criteria_overrides",[]) if obj_id in o.get("objects",[]) and o.get("field")==param),{})
            anti_gaming_overrides.append({"object":obj_id,"objects":[obj_id],"field":param,"message":msg,
                                          "reason":override_reason.strip(),"override_reason":override_reason.strip(),
                                          "residual_deviation":actual_val-limit_val,"reviewer":review.get("reviewer")})
        else:
            anti_gaming_violations.append({
                "object": obj_id,
                "param": param,
                "actual": actual_val,
                "bound": limit_val,
                "message": msg + "（核实适用范围并登记复核依据）",
            })

    # ---------- 1. 产能/通量 -> 设备台数 ----------
    throughput_out = []
    count_map: dict[str, int] = {}
    for item in inp.get("throughput_items") or []:
        tid = item["id"]
        q = float(item["daily_demand"])
        c = float(item["batch_capacity"])
        t_cyc = float(item["cycle_hours"])
        h_sh = float(item.get("shift_hours", 8.0))
        util = float(item.get("utilization", 0.8))
        check_bound(tid, "utilization", util, PHYSICAL_BOUNDS["max_equipment_utilization"], "max",
                    item.get("override_reason"))
        red = int(item.get("redundancy", 0))
        raw = (q * t_cyc) / (c * h_sh * util)
        req = int(math.ceil(raw - 1e-9)) + red
        count_map[tid] = req
        throughput_out.append({
            "id": tid, "name": item.get("name", tid), "room": item.get("room"),
            "daily_demand": q, "demand_unit": item.get("demand_unit", "批/日"),
            "batch_capacity": c, "cycle_hours": t_cyc, "shift_hours": h_sh,
            "utilization": util, "raw_units": round(raw, 2), "redundancy": red, "required_units": req,
        })

    # ---------- 2. 设备包络 -> 房间最小面积、最小净宽、荷载与运输初筛 ----------
    room_min_areas: dict[str, dict] = {}
    transport_checks: list[dict] = []
    load_alerts: list[dict] = []
    missing_load_data = []

    def add_constraint(rid, row, definition):
        group = definition.get("use_group", "shared_space")
        entry = room_min_areas.setdefault(rid, {"room_id": rid, "room_name": row["room_name"], "constraints": []})
        entry["constraints"].append({**row, "use_group": group})
        groups = {}
        for c in entry["constraints"]:
            groups[c["use_group"]] = max(groups.get(c["use_group"], 0), c["min_area_m2"])
        entry.update(min_area_m2=round(sum(groups.values()), 2),
                     min_short_side_mm=max(c["min_short_side_mm"] for c in entry["constraints"]),
                     source=" + ".join(c["source"] for c in entry["constraints"]),
                     combination="同一 use_group 互斥取大，不同 use_group 并存相加")
    equipment_requirements = []
    for rm in inp.get("room_envelopes") or []:
        rid = rm["room_id"]
        floor_min = float(rm.get("floor_min_m2", 6.0))
        k_circ = float(rm.get("circulation_factor", 1.45))
        check_bound(rid, "circulation_factor", k_circ, PHYSICAL_BOUNDS["min_circulation_factor"], "min",
                    rm.get("override_reason"))
        bench_m2 = float(rm.get("aux_bench_m2", 0.0))
        swing_m2 = float(rm.get("door_swing_m2", 1.2))
        mode = rm.get("layout_mode", "single_row")

        eq_sum_m2 = 0.0
        max_depth_pack = 0.0
        max_op_front = 1200.0
        eq_details = []
        for eq in rm.get("equipment_list") or []:
            cnt = count_map[eq["from_calc"]] if eq.get("from_calc") in count_map else int(eq.get("count", 1))
            equipment_requirements.append({"room": rid, "key": eq.get("from_calc") or eq.get("equipment_id") or eq["name"], "count": cnt})
            w = float(eq["w_mm"])
            d = float(eq["d_mm"])
            op = float(eq.get("op_front_mm", 1200))
            if not eq.get("unattended", False):
                check_bound(f"{rid}:{eq.get('name','')}", "op_front_mm", op,
                            PHYSICAL_BOUNDS["min_staffed_op_front_mm"], "min", eq.get("override_reason"))
            rear = float(eq.get("maint_rear_mm", 200))
            side = float(eq.get("side_clear_mm", 200))
            unit_m2 = ((w + 2 * side) * (d + op + rear)) / 1e6
            eq_sum_m2 += cnt * unit_m2
            max_depth_pack = max(max_depth_pack, d + rear)
            max_op_front = max(max_op_front, op)

            ship_w = float(eq.get("ship_w_mm", min(w, d)))
            req_door_w = round(ship_w + 150.0)
            transport_checks.append({
                "equipment_id": eq.get("equipment_id"),
                "name": eq.get("name", ""),
                "room_id": rid,
                "ship_min_w_mm": ship_w,
                "required_clear_door_w_mm": req_door_w,
                "fits_freight_lift": req_door_w <= lift_door_w,
            })

            if not eq.get("operating_weight_kg") or not eq.get("support_conditions"):
                missing_load_data.append({"room_id":rid,"name":eq.get("name"),"missing":[k for k in ("operating_weight_kg","support_conditions") if not eq.get(k)]})
            wt_kg = float(eq.get("operating_weight_kg", 0.0))
            if wt_kg >= 200.0:
                pad_m2 = max(0.5, (w * d / 1e6) * 1.5)
                eq_kpa = round((wt_kg * 9.81 / 1000.0) / pad_m2, 2)
                if eq_kpa > allow_load:
                    load_alerts.append({
                        "equipment_id": eq.get("equipment_id") or eq.get("name"),
                        "name": eq.get("name", ""),
                        "room_id": rid,
                        "operating_weight_kg": wt_kg,
                        "equiv_load_kpa": eq_kpa,
                        "allowable_kpa": allow_load,
                        "action": "待结构专业复核设备自重、支承条件及楼板承载资料",
                    })
            eq_details.append({"name": eq.get("name", ""), "from_calc":eq.get("from_calc"), "count": cnt, "unit_envelope_m2": round(unit_m2, 2)})

        calc_area = round(max(floor_min, (eq_sum_m2 + bench_m2 + swing_m2) * k_circ), 1)
        if mode == "double_row":
            min_short = round(2 * max_depth_pack + max(1500.0, max_op_front))
        else:
            min_short = round(max_depth_pack + max_op_front + 400.0) if eq_details else 2200

        add_constraint(rid, {
            "room_id": rid, "room_name": rm.get("room_name", rid), "source": "equipment_envelope",
            "min_area_m2": calc_area, "min_short_side_mm": min_short,
            "equipment_sum_m2": round(eq_sum_m2, 2), "aux_bench_m2": bench_m2,
            "circulation_factor": k_circ, "details": eq_details,
        }, rm)

    # ---------- 3. 定员 -> 更衣与净化容量 ----------
    for gz in inp.get("gowning_zones") or []:
        rid = gz["room_id"]
        staff_n = int(gz.get("max_shift_staff", 4))
        batch_n = int(gz.get("max_batch_entry", min(staff_n, 3)))
        locker_a = float(gz.get("area_per_locker_m2", 0.7))
        airlock_a = float(gz.get("area_per_airlock_person_m2", 1.8))
        check_bound(rid, "area_per_locker_m2", locker_a, PHYSICAL_BOUNDS["min_locker_area_per_person_m2"], "min",
                    gz.get("override_reason"))
        check_bound(rid, "area_per_airlock_person_m2", airlock_a, PHYSICAL_BOUNDS["min_airlock_area_per_person_m2"],
                    "min", gz.get("override_reason"))
        fmin = float(gz.get("min_area_m2", 6.0))
        calc_a = round(max(fmin, staff_n * locker_a + batch_n * airlock_a), 1)
        add_constraint(rid, {
            "room_id": rid, "room_name": gz.get("zone_name", rid), "source": "gowning_headcount",
            "min_area_m2": calc_a, "min_short_side_mm": int(gz.get("min_short_side_mm", 2100)),
            "max_shift_staff": staff_n, "max_batch_entry": batch_n,
        }, gz)

    # ---------- 4. 仓储与废物周转 ----------
    for st in inp.get("storage_and_waste") or []:
        rid = st["room_id"]
        vol = float(st.get("daily_volume_m3", 0.2))
        days = float(st.get("turnover_days", 7.0))
        h = float(st.get("stack_height_m", 1.6))
        u = float(st.get("utilization", 0.45))
        fix_a = float(st.get("fixed_equip_m2", 0.0))
        fmin = float(st.get("min_area_m2", 6.0))
        calc_a = round(max(fmin, (vol * days) / (h * u) + fix_a), 1)
        add_constraint(rid, {
            "room_id": rid, "room_name": st.get("name", rid), "source": "storage_turnover",
            "min_area_m2": calc_a, "min_short_side_mm": int(st.get("min_short_side_mm", 2200)),
        }, st)

    # ---------- 5. 风量匡算 -> 空调机房与技术用房预留（按 L1/L2/L3 区分，防过度设计） ----------
    mep = inp.get("hvac_and_mep") or {}
    hvac_systems = []
    total_airflow = 0.0
    for sys_item in mep.get("systems") or []:
        area = float(sys_item["zones_area_m2"])
        ch = float(sys_item.get("ceiling_height_m", 2.6))
        ach = float(sys_item.get("ach", 25))
        sf = float(sys_item.get("safety_factor", 1.15))
        q_air = round(area * ch * ach * sf)
        total_airflow += q_air
        hvac_systems.append({
            "id": sys_item["id"], "name": sys_item.get("name", sys_item["id"]),
            "zones_area_m2": area, "ceiling_height_m": ch, "ach": ach, "airflow_m3h": q_air,
        })

    sep_factor = 1.25 if len(hvac_systems) >= 2 else 1.0
    ahu_area = round(max(10.0, (total_airflow / 10000.0) * 12.5 * sep_factor), 1) if total_airflow > 0 else 0.0
    shaft_m2 = round(max(0.8, (total_airflow / 3600.0) / 8.5 * 2.2), 2) if total_airflow > 0 else 0.0

    mep_rooms_req = []
    for mr in mep.get("utility_rooms") or []:
        pmode = mr.get("provision_mode", "on_floor_room")
        req_a = 0.0 if pmode == "compact_integrated" else (
            ahu_area if mr.get("use_calculated_ahu_area") else float(mr.get("min_area_m2", 6.0))
        )
        entry = {
            "kind": mr.get("kind", "mep"), "name": mr.get("name", ""),
            "provision_mode": pmode, "room_id": mr.get("room_id"),
            "required_area_m2": round(req_a, 1), "note": mr.get("note", ""),
        }
        mep_rooms_req.append(entry)
        if pmode == "on_floor_room" and entry.get("room_id"):
            add_constraint(entry["room_id"], {
                "room_id": entry["room_id"], "room_name": entry["name"],
                "source": "mep_allowance", "min_area_m2": entry["required_area_m2"],
                "min_short_side_mm": int(mr.get("min_short_side_mm", 2400)),
            }, mr)

    # ---------- 6. 场地总面积平衡 ----------
    net_sum = round(sum(v["min_area_m2"] for v in room_min_areas.values()), 1)
    gross_factor = float(site.get("corridor_grossing_factor", 1.32))
    est_total_needed = round(net_sum * gross_factor, 1)
    avail = site.get("available_net_area_m2")
    margin = round(float(avail) - est_total_needed, 1) if avail is not None else None
    efficiency = round(net_sum / float(avail) * 100.0, 1) if avail else None

    linked = {(row["room"], row["key"]) for row in equipment_requirements}
    for row in throughput_out:
        if (row["room"], row["id"]) not in linked:
            equipment_requirements.append({"room":row["room"],"key":row["id"],"count":row["required_units"]})
    from edcad_common import runtime_identity
    return {
        **runtime_identity(),
        "covered_room_ids": sorted(room_min_areas),
        "units": {"length":"mm","area":"m2"},
        "missing_load_data":missing_load_data,
        "structural_review": "待结构专业复核；未提供设备自重、支承形式或集中荷载时不能判断承载能力",
        "equipment_requirements": equipment_requirements,
        "calc_type": "scheme_sizing_calc",
        "tool_version": TOOL_VERSION,
        "created_at": now_iso(),
        "input_sha256": canonical_hash(inp),
        "project_id": inp.get("project_id"),
        "project_tier": tier,
        "anti_gaming_violations": anti_gaming_violations,
        "anti_gaming_overrides": anti_gaming_overrides,
        "throughput": throughput_out,
        "room_min_areas": room_min_areas,
        "transport_checks": transport_checks,
        "load_alerts": load_alerts,
        "hvac_allowance": {
            "systems": hvac_systems,
            "total_airflow_m3h": round(total_airflow),
            "recommended_ahu_plant_m2": ahu_area,
            "recommended_shaft_area_m2": shaft_m2,
            "utility_rooms": mep_rooms_req,
        },
        "site_balance": {
            "functional_and_mep_min_net_m2": net_sum,
            "corridor_grossing_factor": gross_factor,
            "estimated_total_floor_needed_m2": est_total_needed,
            "available_floor_area_m2": avail,
            "margin_m2": margin,
            "net_efficiency_pct": efficiency,
            "fits_site": (margin >= 0) if margin is not None else True,
        },
    }


def render_calc_md(res: dict) -> str:
    lines = [
        f"# 方案级工程定量测算书（项目 `{res.get('project_id','')}` · 建设档位 `{res.get('project_tier','L2')}`）",
        "",
        f"- **生成时间**：{res['created_at']} ｜ **输入指纹**：`{res['input_sha256'][:12]}`",
        f"- **经验参数下限（附适用范围）**：`{'通过（0 违规）' if not res['anti_gaming_violations'] else '触发防作弊拦截！'}`",
        "",
        "## 1. 产能/通量与核心设备台数测算",
        "",
        "| 编号 | 工序设备 | 所在房间 | 日需求 | 单批容量 | 单批周期(h) | 班次工时(h) | 利用率 | 理论台数 | 冗余 | **配置台数** |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for t in res["throughput"] or []:
        lines.append(
            f"| `{t['id']}` | {t['name']} | `{t['room']}` | {t['daily_demand']} {t['demand_unit']} | "
            f"{t['batch_capacity']} | {t['cycle_hours']} | {t['shift_hours']} | {t['utilization']} | "
            f"{t['raw_units']} | {t['redundancy']} | **{t['required_units']}** |"
        )
    if not res["throughput"]:
        lines.append("| - | （无通量测算项） | - | - | - | - | - | - | - | - | - |")

    lines += [
        "",
        "## 2. 各空间工程最小净面积与最小短边净宽测算",
        "",
        "| 房间号 | 空间名称 | 测算依据模型 | **最小工程净面积(m²)** | **最小短边净宽(mm)** |",
        "|---|---|---|---:|---:|",
    ]
    for rid, r in res["room_min_areas"].items():
        lines.append(
            f"| `{rid}` | {r['room_name']} | `{r['source']}` | **{r['min_area_m2']}** | **{r['min_short_side_mm']}** |"
        )

    lines += ["", "同一 use_group 的互斥包络取最大值；不同组的并存用地相加。", "", res["structural_review"]]
    hv = res["hvac_allowance"]
    lines += [
        "",
        "## 3. 净化/受控风量匡算与机电技术用房预留（匹配建设档位）",
        "",
        f"- **总估算送排风量**：`{hv['total_airflow_m3h']} m³/h`",
        f"- **参考独立空调机房面积**：`{hv['recommended_ahu_plant_m2']} m²` ｜ **竖向总风井净截面积**：`{hv['recommended_shaft_area_m2']} m²`",
        "",
        "| 技术系统名称 | 落位模式 | 关联房号 | 要求预留地面面积(m²) | 说明 |",
        "|---|---|---|---:|---|",
    ]
    for u in hv["utility_rooms"]:
        lines.append(
            f"| {u['name']} | `{u['provision_mode']}` | `{u.get('room_id') or '集约/外层依托'}` | "
            f"{u['required_area_m2']} | {u.get('note','')} |"
        )

    lines += [
        "",
        "## 4. 设备进场门宽与重型设备荷载初筛",
        "",
        "| 设备名称 | 房间 | 进场最小宽(mm) | **要求最小门净宽(mm)** | 货梯可进 |",
        "|---|---|---:|---:|---|",
    ]
    for tc in res["transport_checks"]:
        lines.append(
            f"| {tc['name']} | `{tc['room_id']}` | {tc['ship_min_w_mm']} | **{tc['required_clear_door_w_mm']}** | "
            f"{'是' if tc['fits_freight_lift'] else '**否（需拆解或吊装）**'} |"
        )
    if res["load_alerts"]:
        lines += ["", "**结构楼面荷载超限预警（需核实自重、支承条件与楼板资料）：**"]
        for la in res["load_alerts"]:
            lines.append(
                f"- `{la['room_id']}` {la['name']}：满载 `{la['operating_weight_kg']} kg`，"
                f"折算均布 `{la['equiv_load_kpa']} kN/m²` > 原楼板允许 `{la['allowable_kpa']} kN/m²` —— {la['action']}"
            )

    sb = res["site_balance"]
    lines += [
        "",
        "## 5. 场地总面积平衡与得房率核算",
        "",
        f"- 功能与本层机房最小净面积合计：`{sb['functional_and_mep_min_net_m2']} m²`",
        f"- 乘交通与墙体公摊系数 `{sb['corridor_grossing_factor']}` 后预计需建筑面积：`{sb['estimated_total_floor_needed_m2']} m²`",
        f"- 场地可用建筑面积：`{sb['available_floor_area_m2']} m²` ｜ **面积余量**：`{sb['margin_m2']} m²`",
        "",
    ]
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="运行方案级工程定量测算")
    ap.add_argument("input_json")
    ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--md")
    a = ap.parse_args(argv)
    inp = load_json(a.input_json)
    try:
        res = compute_sizing(inp)
    except (KeyError, ValueError, TypeError) as exc:
        print(f"测算输入无效 {exc}", file=sys.stderr)
        return 2
    dump_json(res, a.out)
    if a.md:
        Path(a.md).parent.mkdir(parents=True, exist_ok=True)
        Path(a.md).write_text(render_calc_md(res), encoding="utf-8")
    if res["anti_gaming_violations"]:
        print(f"[run_sizing_calc] FAIL 触发经验参数下限（附适用范围）复核：{len(res['anti_gaming_violations'])} 项")
        return 2
    sb = res["site_balance"]
    print(f"[run_sizing_calc] 完成（档位 {res['project_tier']}）：房间测算 {len(res['room_min_areas'])} 间，"
          f"总风量 {res['hvac_allowance']['total_airflow_m3h']} m³/h，预计需总面积 {sb['estimated_total_floor_needed_m2']} m²")
    return 0


if __name__ == "__main__":
    sys.exit(main())
