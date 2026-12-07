"""设计数据、工程测算、信源防呆与输入溯源检查：V01–V19。仅依赖标准库。

用法：python validate_model.py model.json [--calc design/01_sizing_calc.json] -o qa/validate.json
退出码：0 = 无 FAIL/ERROR；2 = 存在 FAIL 或 ERROR；3 = 输入无法读取
"""
from __future__ import annotations

import argparse
import math
import re
import sys
from collections import defaultdict, deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from edcad_common import (  # noqa: E402
    DEFAULT_CONFLICT_PAIRS, ITEM_OPENINGS, OPENING_TYPES, PERSON_CATEGORIES, PERSON_OPENINGS,
    ROUTE_CATEGORIES, SCHEMA_VERSION, Receipt, canonical_hash, dump_json, load_json, print_receipt,
)

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-\.]*$")
ORIGINS = {"client_specified", "engineer_derived", "client_tbd", "site_assumed"}
CLIENT_SOURCE_TYPES = {"base_drawing", "client_doc", "equipment_doc", "meeting_note"}

ENUMS = {
    "project.stage": {"concept", "design_confirm", "preliminary"},
    "project.tier": {"L1", "L2", "L3"},
    "room.kind": {"room", "corridor", "external", "stair", "lift", "shaft"},
    "room.phase": {"current", "reserved"},
    "room.hazard_class": {"clean_product", "bio_or_amplicon", "neutral"},
    "origin": ORIGINS,
    "opening.direction": {"both", "a_to_b", "b_to_a"},
    "source.type": {"base_drawing", "client_doc", "equipment_doc", "meeting_note", "standard", "kb_card", "other"},
    "source.read_status": {"verified", "pending", "failed"},
    "source.tier": {"T1", "T2", "T3", "T4"},
    "role.kind": {"person", "item"},
    "equipment.model_status": {"confirmed", "placeholder", "pending"},
    "issue.type": {"client_confirm", "design", "tool", "execution", "input"},
    "issue.status": {"open", "resolved_pending_review", "closed", "deferred"},
    "decision.status": {"proposed", "confirmed", "superseded"},
    "value.status": {"confirmed", "tentative", "pending"},
    "project.status": {"working", "client_review", "frozen"},
    "process_step.kind": {"main", "qc", "support", "storage", "waste", "mep"},
}
REQUIRED_TOP = ["schema_version", "project", "sources", "roles", "zones", "rooms", "openings", "routes"]
LIST_KEYS = [
    "input_ledger", "process_steps", "sources", "roles", "zones",
    "rooms", "openings", "equipment", "routes", "decisions", "issues",
]


def _lst(model, key):
    v = model.get(key)
    return v if isinstance(v, list) else []


def _bbox_short_side(pts) -> float | None:
    if not pts or len(pts) < 3:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return min(max(xs) - min(xs), max(ys) - min(ys))


from model_coverage import STATES, access_gaps, active, calc_errors, coverage, equipment_balance, geometry_model


def validate(model: dict, model_sha: str, model_path: str = "", calc_data: dict | None = None) -> dict:
    model = geometry_model(model)
    proj = model.get("project") if isinstance(model.get("project"), dict) else {}
    proj_tier = proj.get("tier", "L2")
    inp_meta = {
        "model_file": model_path,
        "model_sha256": model_sha,
        "model_revision": proj.get("revision"),
        "project_tier": proj_tier,
        "calc_sha256": canonical_hash(calc_data) if calc_data else None,
    }
    if model_path and isinstance(calc_data,dict) and calc_data:
        raw = Path(model_path).resolve()
        declared = model.get("sizing_basis",{}).get("input_file")
        candidates = [raw.parent/declared] if declared else [raw.parent/"sizing_input.json",raw.parent.parent/"design/01_sizing_calc_input.json"]
        basis_path = next((p for p in candidates if p.is_file()),None)
        if basis_path:
            inp_meta["sizing_input_path"] = str(basis_path.resolve())
            inp_meta["sizing_input_sha256"] = canonical_hash(load_json(basis_path))
        elif declared:
            inp_meta["sizing_input_missing"] = str(candidates[0])
    rc = Receipt("validate_model", inp_meta)
    titles = {
        "V01": "结构与枚举", "V02": "编号唯一与引用完整", "V03": "取值状态（目标/实测分开）",
        "V04": "路线连接合法", "V05": "角色准入", "V06": "禁行与作业间穿越", "V07": "房间可达",
        "V08": "疏散路径", "V09": "必需路线与废物外运", "V10": "冲突路线共享段", "V11": "本期/预留标识",
        "V12": "设备占位", "V13": "问题与决定", "V14": "底图与资料登记",
        "V15": "全链条工艺工序与按档位支撑空间完整性",
        "V16": "方案级工程测算、下限与搬运包络符合性",
        "V17": "污染控制与相对压差梯度防倒灌",
        "V18": "信源四级可信度与防脏资料污染核查",
        "V19": "输入溯源与四类出身标签（甲方给定/我方完善/代拟/现场待核）核查",
    }
    titles.update(V20="需求台数与独立设备实例", V21="在用房间可通行出入口")
    for k, t in titles.items():
        rc.rule(k, t)

    rooms = {r.get("id"): r for r in _lst(model, "rooms") if isinstance(r, dict)}
    openings = {o.get("id"): o for o in _lst(model, "openings") if isinstance(o, dict)}
    routes = [r for r in _lst(model, "routes") if isinstance(r, dict)]
    route_by_id = {r.get("id"): r for r in routes}
    roles = {r.get("id"): r for r in _lst(model, "roles") if isinstance(r, dict)}
    issues_by_id = {i.get("id"): i for i in _lst(model, "issues") if isinstance(i, dict)}
    sources_by_id = {s.get("id"): s for s in _lst(model, "sources") if isinstance(s, dict)}

    usable = [o for o in openings.values() if o.get("construction_state","new") != "blocked"]
    gaps = access_gaps(model, usable)
    for room in filter(active, rooms.values()):
        rid = room["id"]
        rc.applicable("V21")
        if rid in gaps:
            rc.add("V21", rid, "FAIL", "ACCESS_MISSING 无人员通行门或过渡房缺少第二个相邻空间")
        else:
            rc.ok("V21", rid)
    for opening in openings.values():
        if opening.get("construction_state","new") not in STATES:
            rc.applicable("V01")
            rc.add("V01", opening["id"], "FAIL", "OPENING_STATE_INVALID")
    for route in routes:
        if any(openings.get(oid,{}).get("construction_state") == "blocked" for oid in route.get("via",[])):
            rc.applicable("V04")
            rc.add("V04", route["id"], "FAIL", "ROUTE_OPENING_BLOCKED")

    # ---------- V01 结构与枚举 ----------
    rc.applicable("V01")
    missing_top = [k for k in REQUIRED_TOP if k not in model]
    bad_lists = [k for k in LIST_KEYS if k in model and not isinstance(model[k], list)]
    if missing_top or bad_lists:
        rc.add("V01", "MODEL", "FAIL", f"缺少顶层字段 {missing_top}；非列表字段 {bad_lists}")
    elif model.get("schema_version") != SCHEMA_VERSION:
        rc.add("V01", "MODEL", "FAIL", f"schema_version 应为 {SCHEMA_VERSION}，实际 {model.get('schema_version')}")
    else:
        rc.ok("V01", "MODEL")

    def enum_check(label, value, required=True):
        if value is None:
            return None if not required else f"{label} 缺失"
        if value not in ENUMS[label]:
            return f"{label}={value!r} 不在 {sorted(ENUMS[label])}"
        return None

    checks = [("PROJECT", [enum_check("project.stage", proj.get("stage", "design_confirm"))])]
    for s in _lst(model, "sources"):
        checks.append((s.get("id"), [enum_check("source.type", s.get("type")),
                                     enum_check("source.read_status", s.get("read_status")),
                                     enum_check("source.tier", s.get("source_tier"), required=False)]))
    for r in _lst(model, "roles"):
        checks.append((r.get("id"), [enum_check("role.kind", r.get("kind"))]))
    for r in rooms.values():
        checks.append((r.get("id"), [enum_check("room.kind", r.get("kind")),
                                     enum_check("room.phase", r.get("phase")),
                                     enum_check("room.hazard_class", r.get("hazard_class"), required=False),
                                     enum_check("origin", r.get("origin"), required=False)]))
    for o in openings.values():
        t = o.get("type")
        errs = [None if t in OPENING_TYPES else f"opening.type={t!r} 不在 {sorted(OPENING_TYPES)}",
                enum_check("opening.direction", o.get("direction", "both"))]
        checks.append((o.get("id"), errs))
    for e in _lst(model, "equipment"):
        checks.append((e.get("id"), [enum_check("equipment.model_status", e.get("model_status")),
                                     enum_check("origin", e.get("origin"), required=False)]))
    for r in routes:
        c = r.get("category")
        checks.append((r.get("id"), [None if c in ROUTE_CATEGORIES else f"route.category={c!r} 无效"]))
    for i in _lst(model, "issues"):
        checks.append((i.get("id"), [enum_check("issue.type", i.get("type")),
                                     enum_check("issue.status", i.get("status"))]))
    for d in _lst(model, "decisions"):
        checks.append((d.get("id"), [enum_check("decision.status", d.get("status"))]))
    for ps in _lst(model, "process_steps"):
        checks.append((ps.get("id"), [enum_check("process_step.kind", ps.get("kind"))]))
    for il in _lst(model, "input_ledger"):
        checks.append((il.get("id"), [enum_check("origin", il.get("origin")),
                                      enum_check("value.status", il.get("status", "tentative"))]))
    if proj:
        checks.append(("PROJECT", [enum_check("project.status", proj.get("status", "working")),
                                   enum_check("project.tier", proj.get("tier", "L2")),
                                   None if proj.get("units") == "mm" else f"project.units 应为 mm，实际 {proj.get('units')!r}"]))
    for oid, errs in checks:
        rc.applicable("V01")
        errs = [e for e in errs if e]
        if errs:
            rc.add("V01", str(oid), "FAIL", "；".join(errs))
        else:
            rc.ok("V01", str(oid))

    # ---------- V02 编号唯一与引用 ----------
    all_ids = defaultdict(list)
    for key in ["input_ledger", "process_steps", "sources", "zones", "rooms", "openings", "equipment", "routes", "decisions", "issues"]:
        for o in _lst(model, key):
            if isinstance(o, dict):
                all_ids[o.get("id")].append(key)
    for r in routes:
        for m in r.get("cad_marks", []) or []:
            all_ids[m.get("id")].append("cad_marks")
    for oid, where in all_ids.items():
        rc.applicable("V02")
        if not oid or not isinstance(oid, str) or not ID_RE.match(oid):
            rc.add("V02", str(oid), "FAIL", f"编号缺失或含非法字符（出现在 {where}）")
        elif len(where) > 1:
            rc.add("V02", oid, "FAIL", f"编号重复 {len(where)} 次：{where}")
        else:
            rc.ok("V02", oid)

    zone_ids = {z.get("id") for z in _lst(model, "zones")}

    def ref_check(obj_id, problems):
        rc.applicable("V02")
        if problems:
            rc.add("V02", str(obj_id), "FAIL", "引用无效：" + "；".join(problems))
        else:
            rc.ok("V02", f"{obj_id}#refs")

    for r in rooms.values():
        p = []
        if r.get("kind") != "external" and r.get("zone") not in zone_ids:
            p.append(f"zone {r.get('zone')!r} 不存在")
        for role in r.get("allowed_roles", []) or []:
            if role != "*" and role not in roles:
                p.append(f"allowed_roles 中 {role!r} 不存在")
        ref_check(r.get("id"), p)
    for o in openings.values():
        b = o.get("between")
        p = []
        if not (isinstance(b, list) and len(b) == 2 and b[0] != b[1]):
            p.append("between 必须是两个不同的房间")
        else:
            p += [f"房间 {x!r} 不存在" for x in b if x not in rooms]
        ref_check(o.get("id"), p)
    for e in _lst(model, "equipment"):
        ref_check(e.get("id"), [] if e.get("room") in rooms else [f"room {e.get('room')!r} 不存在"])
    for r in routes:
        p = []
        nodes, via = r.get("nodes") or [], r.get("via") or []
        p += [f"节点 {n!r} 不存在" for n in nodes if n not in rooms]
        p += [f"开口 {v!r} 不存在" for v in via if v not in openings]
        p += [f"禁行 {n!r} 不存在" for n in r.get("forbidden", []) or [] if n not in rooms]
        p += [f"角色 {x!r} 不存在" for x in r.get("roles", []) or [] if x not in roles]
        if len(nodes) < 2:
            p.append("节点少于 2 个")
        if len(via) != max(len(nodes) - 1, 0):
            p.append(f"via 数量 {len(via)} 应为 nodes-1 = {len(nodes) - 1}")
        for s in r.get("shared_segments", []) or []:
            if s.get("with_route") not in route_by_id:
                p.append(f"共享段 with_route {s.get('with_route')!r} 不存在")
            p += [f"共享段对象 {x!r} 不存在" for x in s.get("objects", []) or [] if x not in all_ids]
        ref_check(r.get("id"), p)
    for i in _lst(model, "issues"):
        ref_check(i.get("id"), [f"对象 {x!r} 不存在" for x in i.get("objects", []) or []
                                if x not in all_ids and x not in roles and x != "PROJECT"])
    for d in _lst(model, "decisions"):
        sup = d.get("supersedes")
        ref_check(d.get("id"), [] if not sup or sup in all_ids else [f"supersedes {sup!r} 不存在"])

    # ---------- V03 取值状态 ----------
    confirmed_value_sources: list[tuple[str, str]] = []
    value_nodes: list[tuple[str, dict]] = []

    def walk(obj, path):
        if isinstance(obj, dict):
            if "value" in obj and "status" in obj:
                yield ("value", path, obj)
            for k, v in obj.items():
                if isinstance(k, str) and k.endswith("_actual"):
                    yield ("actual", f"{path}.{k}", v)
                else:
                    yield from walk(v, f"{path}.{k}")
        elif isinstance(obj, list):
            for idx, v in enumerate(obj):
                oid = v.get("id") if isinstance(v, dict) and v.get("id") else str(idx)
                yield from walk(v, f"{path}[{oid}]")

    for kind, path, v in walk({k: model.get(k) for k in LIST_KEYS if k != "input_ledger"}, ""):
        rc.applicable("V03")
        path = path.lstrip(".")
        if kind == "actual":
            if v is None:
                rc.ok("V03", path)
            elif isinstance(v, dict) and v.get("method") and v.get("evidence"):
                rc.ok("V03", path)
            else:
                rc.add("V03", path, "FAIL", "模型中出现实测值但缺少 method/evidence；实测值只能来自回读回执")
            continue
        value_nodes.append((path, v))
        st, val = v.get("status"), v.get("value")
        if st not in ENUMS["value.status"]:
            rc.add("V03", path, "FAIL", f"status={st!r} 无效")
        elif st == "pending" and val is not None:
            rc.add("V03", path, "FAIL", f"待确认值必须为空，实际为 {val!r}（未知不能填数）")
        elif st == "confirmed" and (val is None or not v.get("source")):
            rc.add("V03", path, "FAIL", "已确认值必须有值且有 source")
        elif st == "tentative" and (val is None or not (v.get("source") or v.get("note"))):
            rc.add("V03", path, "FAIL", "暂定值必须有值，并写明 source 或 note（理由）")
        else:
            if st == "confirmed" and v.get("source"):
                confirmed_value_sources.append((path, str(v["source"])))
            rc.ok("V03", path)

    # ---------- V04 路线连接 ----------
    for r in routes:
        rid, cat = r.get("id"), r.get("category")
        nodes, via = r.get("nodes") or [], r.get("via") or []
        allowed = PERSON_OPENINGS if cat in PERSON_CATEGORIES else ITEM_OPENINGS
        for i in range(len(nodes) - 1):
            rc.applicable("V04")
            a, b = nodes[i], nodes[i + 1]
            vid = via[i] if i < len(via) else None
            o = openings.get(vid)
            tag = f"{rid}: {a}→{b}"
            if o is None:
                rc.add("V04", tag, "FAIL", f"缺少有效开口（via={vid!r}），不能用箭头穿墙补连接")
                continue
            btw = o.get("between") or []
            if set(btw) != {a, b}:
                rc.add("V04", tag, "FAIL", f"开口 {vid} 连接的是 {btw}，不是 {a} 与 {b}")
            elif o.get("type") not in allowed:
                who = "人员" if cat in PERSON_CATEGORIES else "物品"
                rc.add("V04", tag, "FAIL", f"{who}路线（{cat}）不能经过 {o.get('type')} {vid}")
            elif o.get("direction", "both") == "a_to_b" and a != btw[0]:
                rc.add("V04", tag, "FAIL", f"{vid} 为单向 {btw[0]}→{btw[1]}，路线方向相反")
            elif o.get("direction", "both") == "b_to_a" and a != btw[1]:
                rc.add("V04", tag, "FAIL", f"{vid} 为单向 {btw[1]}→{btw[0]}，路线方向相反")
            else:
                rc.ok("V04", tag)

    # ---------- V05 角色准入 ----------
    for r in routes:
        if r.get("category") == "evacuation":
            continue
        for n in r.get("nodes") or []:
            room = rooms.get(n)
            if room is None:
                continue
            for role in r.get("roles") or []:
                rc.applicable("V05")
                tag = f"{r.get('id')}@{n}"
                ar = room.get("allowed_roles")
                if not ar:
                    rc.add("V05", tag, "REVIEW_REQUIRED", f"房间 {n} 未定义 allowed_roles")
                elif "*" in ar or role in ar:
                    rc.ok("V05", f"{tag}/{role}")
                else:
                    rc.add("V05", tag, "FAIL", f"角色 {role} 不允许进入 {n}（允许：{ar}）")

    # ---------- V06 禁行与穿越 ----------
    for r in routes:
        nodes = r.get("nodes") or []
        forb = set(r.get("forbidden") or [])
        for idx, n in enumerate(nodes):
            room = rooms.get(n)
            if room is None:
                continue
            rc.applicable("V06")
            tag = f"{r.get('id')}@{n}"
            if n in forb:
                rc.add("V06", tag, "FAIL", f"路线经过了禁行房间 {n}")
            elif 0 < idx < len(nodes) - 1 and room.get("through_allowed", True) is False:
                rc.add("V06", tag, "FAIL", f"{n} 不允许作为通道，路线却途经该房间")
            else:
                rc.ok("V06", tag)

    # ---------- 物理连通图 ----------
    adj = defaultdict(set)
    room_person_doors: dict[str, list[dict]] = defaultdict(list)
    for o in usable:
        b = o.get("between") or []
        if o.get("type") in PERSON_OPENINGS and len(b) == 2 and all(x in rooms for x in b):
            adj[b[0]].add(b[1])
            adj[b[1]].add(b[0])
            room_person_doors[b[0]].append(o)
            room_person_doors[b[1]].append(o)

    def reach(starts):
        seen, dq = set(starts), deque(starts)
        while dq:
            x = dq.popleft()
            for y in adj[x]:
                if y not in seen:
                    seen.add(y)
                    dq.append(y)
        return seen

    externals = [k for k, v in rooms.items() if v.get("kind") == "external"]
    exits = [k for k, v in rooms.items() if v.get("kind") == "external" and v.get("is_exit")]
    inner = [k for k, v in rooms.items() if v.get("kind") in ("room", "corridor", "stair", "lift")]

    # ---------- V07 可达 ----------
    if not externals:
        rc.applicable("V07")
        rc.add("V07", "PROJECT", "FAIL", "没有 external 节点，无法判断房间是否可从外部到达")
    else:
        seen = reach(externals)
        for k in inner:
            rc.applicable("V07")
            if k in seen:
                rc.ok("V07", k)
            else:
                st = "REVIEW_REQUIRED" if rooms[k].get("phase") == "reserved" else "FAIL"
                rc.add("V07", k, st, f"{k} 无法经门或开口从外部到达")

    # ---------- V08 疏散 ----------
    rc.applicable("V08")
    if not exits:
        rc.add("V08", "PROJECT", "FAIL", "没有标记 is_exit 的安全出口方向")
    else:
        seen = reach(exits)
        for k in inner:
            if rooms[k].get("phase") != "current":
                continue
            rc.applicable("V08")
            if k in seen:
                rc.ok("V08", k)
            else:
                rc.add("V08", k, "FAIL", f"{k} 无法经门或开口到达安全出口")
        rc.add("V08", "PROJECT", "REVIEW_REQUIRED",
               "本阶段已核验疏散路径连通性；精确疏散距离与安全出口门开向在深化阶段复核")

    # ---------- V09 必需路线与废物外运 ----------
    required = proj.get("required_route_categories") or ["staff", "material", "waste", "evacuation"]
    cats = defaultdict(list)
    for r in routes:
        cats[r.get("category")].append(r)
    for c in required:
        rc.applicable("V09")
        if cats.get(c):
            rc.ok("V09", f"category:{c}")
        else:
            rc.add("V09", f"category:{c}", "FAIL", f"缺少必需的 {c} 路线")
    for r in cats.get("waste", []):
        rc.applicable("V09")
        nodes = r.get("nodes") or []
        last = rooms.get(nodes[-1]) if nodes else None
        if last is None or last.get("kind") != "external":
            rc.add("V09", r.get("id"), "FAIL",
                   f"废物路线止于 {nodes[-1] if nodes else '空'}，未覆盖到外运出口（external）")
        else:
            rc.ok("V09", r.get("id"))

    # ---------- V10 共享段 ----------
    pairs = (model.get("rules") or {}).get("conflict_pairs") or DEFAULT_CONFLICT_PAIRS
    conflict = {frozenset(p) for p in pairs}

    def objset(r):
        s = {n for n in r.get("nodes") or [] if rooms.get(n, {}).get("kind") != "external"}
        s |= set(r.get("via") or [])
        return s

    def endpoints(r):
        n = r.get("nodes") or []
        return {n[0], n[-1]} if n else set()

    for i, r1 in enumerate(routes):
        for r2 in routes[i + 1:]:
            if frozenset([r1.get("category"), r2.get("category")]) not in conflict:
                continue
            if r1.get("category") == r2.get("category"):
                continue
            rc.applicable("V10")
            tag = f"{r1.get('id')}×{r2.get('id')}"
            shared = (objset(r1) & objset(r2)) - (endpoints(r1) & endpoints(r2))
            if not shared:
                rc.ok("V10", tag)
                continue
            decls = [s for s in r1.get("shared_segments") or [] if s.get("with_route") == r2.get("id")]
            decls += [s for s in r2.get("shared_segments") or [] if s.get("with_route") == r1.get("id")]
            declared = set()
            for s in decls:
                declared |= set(s.get("objects") or [])
            undeclared = sorted(shared - declared)
            if undeclared:
                rc.add("V10", tag, "FAIL", f"{r1.get('category')} 与 {r2.get('category')} 共用 {undeclared}，未声明共享段及控制条件",
                       evidence={"shared": sorted(shared)})
                continue
            weak = [s for s in decls if set(s.get("objects") or []) & shared
                    and not (s.get("status") == "confirmed" and (s.get("basis") or "").strip())]
            if weak:
                rc.add("V10", tag, "REVIEW_REQUIRED",
                       f"共用 {sorted(shared)}；控制方式“{weak[0].get('control', '')}”待客户与规范确认",
                       evidence={"shared": sorted(shared)})
            else:
                rc.ok("V10", tag)

    # ---------- V11 本期/预留 ----------
    n_cur = n_res = 0
    for k, room in rooms.items():
        if room.get("kind") == "external":
            continue
        rc.applicable("V11")
        ph = room.get("phase")
        if ph not in ("current", "reserved"):
            rc.add("V11", k, "FAIL", "缺少 phase（本期/预留）")
        else:
            n_cur += ph == "current"
            n_res += ph == "reserved"
            rc.ok("V11", k)
    for r in routes:
        if r.get("category") == "evacuation":
            continue
        for n in r.get("nodes") or []:
            if rooms.get(n, {}).get("phase") == "reserved":
                rc.applicable("V11")
                rc.add("V11", f"{r.get('id')}@{n}", "REVIEW_REQUIRED", f"路线经过预留房间 {n}，请确认本期是否启用")
    rc.note("V11", f"本期 {n_cur} 间，预留 {n_res} 间。")

    # ---------- V12 设备 ----------
    n_ph = 0
    for e in _lst(model, "equipment"):
        rc.applicable("V12")
        eid = e.get("id")
        size = e.get("size_target") or {}
        if e.get("room") not in rooms:
            rc.add("V12", eid, "FAIL", "设备所在房间不存在")
        elif not size or size.get("status") == "pending" or size.get("value") is None:
            rc.add("V12", eid, "REVIEW_REQUIRED", "设备尺寸待确认，占位需后续复核")
        else:
            n_ph += e.get("model_status") == "placeholder"
            rc.ok("V12", eid)
    if n_ph:
        rc.note("V12", f"{n_ph} 台设备为占位（placeholder），型号确认后需复核。")

    # ---------- V13 问题与决定 ----------
    for it in _lst(model, "issues"):
        rc.applicable("V13")
        iid, st = it.get("id"), it.get("status")
        if st == "closed" and not it.get("closed_by"):
            rc.add("V13", iid, "FAIL", "问题已关闭但没有记录复核人 closed_by")
        elif st in ("open", "resolved_pending_review") and not (it.get("handling") and it.get("close_condition")):
            rc.add("V13", iid, "REVIEW_REQUIRED", "未关闭问题缺少当前推进办法或关闭条件")
        else:
            rc.ok("V13", iid)
    for d in _lst(model, "decisions"):
        rc.applicable("V13")
        if d.get("status") == "confirmed" and not d.get("confirmed_by"):
            rc.add("V13", d.get("id"), "FAIL", "已确认的决定没有记录确认人 confirmed_by")
        else:
            rc.ok("V13", d.get("id"))

    # ---------- V14 资料登记 ----------
    bases = [s for s in _lst(model, "sources") if s.get("type") == "base_drawing"]
    if not bases:
        rc.applicable("V14")
        rc.add("V14", "PROJECT", "FAIL", "未登记底图（base_drawing）")
    for s in _lst(model, "sources"):
        rc.applicable("V14")
        sid = s.get("id")
        if s.get("type") == "base_drawing":
            if s.get("read_status") != "verified":
                rc.add("V14", sid, "FAIL", f"底图 read_status={s.get('read_status')!r}，未核验前不能宣称按原图精确布置")
            elif not s.get("sha256"):
                rc.add("V14", sid, "FAIL", "底图未登记 sha256 指纹")
            elif not s.get("verify_note"):
                rc.add("V14", sid, "REVIEW_REQUIRED", "底图已标 verified，但未写核对方式 verify_note")
            else:
                rc.ok("V14", sid)
        elif not s.get("sha256") and s.get("type") not in ("standard", "kb_card"):
            rc.add("V14", sid, "REVIEW_REQUIRED", "资料未登记 sha256")
        else:
            rc.ok("V14", sid)

    # ---------- V15 全链条工艺工序与按档位支撑空间完整性 ----------
    dp = model.get("domain_profile")
    rc.applicable("V15")
    if not isinstance(dp, dict) or not dp.get("industry") or not dp.get("mep_strategy"):
        rc.add("V15", "DOMAIN_PROFILE", "FAIL", "缺少 domain_profile")
    else:
        rc.ok("V15", "DOMAIN_PROFILE")

    psteps = _lst(model, "process_steps")
    req_step_kinds = {"main", "support", "waste", "mep"}
    present_kinds = {ps.get("kind") for ps in psteps if isinstance(ps, dict)}
    rc.applicable("V15")
    missing_kinds = sorted(req_step_kinds - present_kinds)
    if missing_kinds:
        rc.add("V15", "PROCESS_CHAIN", "FAIL", f"process_steps 缺少关键工序类别 {missing_kinds}")
    else:
        rc.ok("V15", "PROCESS_CHAIN")

    for ps in psteps:
        rc.applicable("V15")
        pid = ps.get("id", "PS")
        ps_rooms = ps.get("rooms") or []
        ext_fac = ps.get("external_facility")
        compact = ps.get("compact_integrated")
        if ps_rooms:
            bad = [r for r in ps_rooms if r not in rooms]
            if bad:
                rc.add("V15", pid, "FAIL", f"工序承接房间 {bad} 不存在")
            else:
                rc.ok("V15", pid)
        elif isinstance(compact, dict):
            if (model.get("domain_profile") or {}).get("requires_dedicated_mep") and ps.get("kind") == "mep":
                rc.add("V15", pid, "FAIL", "本项目独立风险要求单设机房")
            else:
                hrooms = compact.get("host_rooms") or []
                bad = [r for r in hrooms if r not in rooms]
                if not hrooms or bad or not (compact.get("note") or "").strip():
                    rc.add("V15", pid, "FAIL", "compact_integrated 须指明有效的 host_rooms 及 note")
                else:
                    rc.ok("V15", pid)
        elif ext_fac:
            iss_id = ps.get("issue")
            if not iss_id or iss_id not in issues_by_id:
                rc.add("V15", pid, "FAIL", f"工序依托外部设施“{ext_fac}”，必须关联核实问题单（issue）")
            else:
                rc.ok("V15", pid)
        else:
            rc.add("V15", pid, "FAIL", f"工序“{ps.get('name',pid)}”未交代空间落位")

    # ---------- V16 方案级工程测算、下限与搬运包络符合性 ----------
    for e in _lst(model, "equipment"):
        ship = e.get("ship_size_mm")
        if not isinstance(ship, dict):
            continue
        rc.applicable("V16")
        eid, rm_id = e.get("id"), e.get("room")
        req_door = min(float(ship.get("w", 0)), float(ship.get("d", 0))) + 150.0
        doors = room_person_doors.get(rm_id, [])
        max_w = max(((d.get("clear_width_target") or {}).get("value") or 0) for d in doors) if doors else 0
        if max_w < req_door:
            rc.add("V16", f"{eid}@{rm_id}", "FAIL",
                   f"设备最小搬运宽 + 150mm 余量 = {req_door:.0f} mm，大于房间 {rm_id} 最大门净宽 {max_w} mm")
        else:
            rc.ok("V16", f"{eid}@door")

    required = None
    errors = calc_errors(model, calc_data) if isinstance(calc_data,dict) and calc_data else []
    if isinstance(calc_data,dict) and calc_data and (inp_meta.get("sizing_input_missing") or inp_meta.get("sizing_input_sha256",calc_data.get("input_sha256"))!=calc_data.get("input_sha256")):
        errors.append("CALC_INPUT_STALE")
    if errors or (calc_data is not None and not isinstance(calc_data,dict)):
        rc.applicable("V16")
        rc.add("V16", "SIZING_CALC", "NOT_RUN" if errors == ["CALC_BASIS_MISSING"] else "FAIL", ", ".join(errors) or "CALC_STRUCTURE")
        calc_data = None
    rc.applicable("V20")
    if not calc_data:
        rc.add("V20", "SIZING_CALC", "NOT_RUN" if proj.get("stage", "design_confirm")=="design_confirm" else "REVIEW_REQUIRED", "CALC_MISSING")
        rc.applicable("V16")
        rc.add("V16", "SIZING_CALC", "NOT_RUN" if proj.get("stage", "design_confirm")=="design_confirm" else "REVIEW_REQUIRED", "未附方案级工程定量测算回执（01_sizing_calc.json）")
    else:
        required, errors = equipment_balance(model, calc_data)
        rc.add("V20", "EQUIPMENT", "FAIL" if errors else "PASS", "; ".join(errors))
        for ag in calc_data.get("anti_gaming_violations") or []:
            rc.applicable("V16")
            rc.add("V16", f"anti_gaming:{ag.get('object')}", "FAIL", f"经验参数限值拦截：{ag.get('message')}")
        for ov in calc_data.get("anti_gaming_overrides") or []:
            rc.applicable("V16")
            rc.add("V16", f"override:{ov.get('object')}", "REVIEW_REQUIRED",
                   f"参数突破常规经验参数限值（豁免说明：{ov.get('override_reason')}），须人工对账确认")

        sb = calc_data.get("site_balance") or {}
        rc.applicable("V16")
        if sb.get("fits_site") is False:
            rc.add("V16", "SITE_BALANCE", "FAIL",
                   f"预计需总面积 {sb.get('estimated_total_floor_needed_m2')} m² 超出场地 {sb.get('available_floor_area_m2')} m²")
        else:
            rc.ok("V16", "SITE_BALANCE")

        from spatial_geometry import net_spaces
        net_bounds = net_spaces(model["rooms"])
        for rid, rcalc in (calc_data.get("room_min_areas") or {}).items():
            rc.applicable("V16")
            min_a = float(rcalc["min_area_m2"])
            min_short = float(rcalc.get("min_short_side_mm", 0))
            if rid not in rooms:
                rc.add("V16", rid, "FAIL", f"测算要求的空间/机房 {rid}（最小 {min_a} m²）未在模型中设置")
                continue
            tgt_a = (rooms[rid].get("area_target") or {}).get("value")
            if not isinstance(tgt_a, (int, float)) or tgt_a < min_a - 1e-6:
                rc.add("V16", rid, "FAIL",
                       f"房间目标面积 {tgt_a} m² 小于工程测算最小包络面积 {min_a} m²（{rcalc.get('source')}）")
                continue
            shape = net_bounds.get(rid)
            rect = shape.minimum_rotated_rectangle if shape is not None else None
            short_mm = min(math.dist(a,b) for a,b in zip(rect.exterior.coords,list(rect.exterior.coords)[1:])) if rect and rect.geom_type == "Polygon" else None
            if short_mm is not None and min_short > 0 and short_mm < min_short - 1.0:
                rc.add("V16", rid, "FAIL",
                       f"房间短边净宽 {short_mm:.0f} mm 小于设备布置最小净宽 {min_short:.0f} mm")
            else:
                rc.ok("V16", rid)

        for tc in calc_data.get("transport_checks") or []:
            rc.applicable("V16")
            rid = tc.get("room_id")
            req_w = float(tc.get("required_clear_door_w_mm", 0))
            doors = room_person_doors.get(rid, [])
            max_w = max(((d.get("clear_width_target") or {}).get("value") or 0) for d in doors) if doors else 0
            if max_w < req_w:
                rc.add("V16", f"{tc.get('name')}@{rid}", "FAIL",
                       f"测算要求进场最小门净宽 {req_w:.0f} mm，房间 {rid} 最大门净宽仅 {max_w} mm")
            elif not tc.get("fits_freight_lift", True):
                rc.add("V16", f"{tc.get('name')}@LIFT", "REVIEW_REQUIRED",
                       f"{tc.get('name')} 进场需 {req_w:.0f} mm 超货梯门宽，须确认拆装或吊装方案")
            else:
                rc.ok("V16", f"transport:{tc.get('name')}")

        for la in calc_data.get("load_alerts") or []:
            rc.applicable("V16")
            rc.add("V16", f"load:{la['room_id']}", "REVIEW_REQUIRED",
                   f"重型设备 {la['name']} 折算楼面荷载 {la['equiv_load_kpa']} kN/m² > 原楼板允许 {la['allowable_kpa']} kN/m²：{la['action']}")

    # ---------- V17 污染控制与相对压差梯度防倒灌 ----------
    any_hazard = any(r.get("hazard_class") in ("clean_product", "bio_or_amplicon") for r in rooms.values())
    if not any_hazard:
        rc.note("V17", "未取得特殊危险源标注，规则适用性另按业务活动和房间用途检查。")
    else:
        for o in openings.values():
            if o.get("type") == "window":
                continue
            b = o.get("between") or []
            if len(b) != 2 or any(x not in rooms for x in b):
                continue
            ra, rb = rooms[b[0]], rooms[b[1]]
            if ra.get("kind") == "external" or rb.get("kind") == "external":
                continue
            rc.applicable("V17")
            oid = o.get("id")
            pa, pb = ra.get("pressure_regime"), rb.get("pressure_regime")
            ha, hb = ra.get("hazard_class", "neutral"), rb.get("hazard_class", "neutral")
            if (ha != "neutral" or hb != "neutral") and (pa is None or pb is None):
                rc.add("V17", oid, "FAIL", f"连接受控房间 {b[0]} 与 {b[1]}，须明确两侧 pressure_regime")
                continue
            errs = []
            if ha == "bio_or_amplicon" and hb != "bio_or_amplicon" and pa > pb:
                errs.append(f"污染源间 {b[0]}({pa} Pa) 压差高于相邻 {b[1]}({pb} Pa)，导致污染外泄倒灌")
            if hb == "bio_or_amplicon" and ha != "bio_or_amplicon" and pb > pa:
                errs.append(f"污染源间 {b[1]}({pb} Pa) 压差高于相邻 {b[0]}({pa} Pa)，导致污染外泄倒灌")
            if o.get("type") in PERSON_OPENINGS:
                if ha == "clean_product" and hb == "neutral" and pa <= pb:
                    errs.append(f"洁净核心间 {b[0]}({pa} Pa) 未高于相邻 {b[1]}({pa} Pa -> {pb} Pa)")
                if hb == "clean_product" and ha == "neutral" and pb <= pa:
                    errs.append(f"洁净核心间 {b[1]}({pb} Pa) 未高于相邻 {b[0]}({pa} Pa)")
            if errs:
                rc.add("V17", oid, "FAIL", "；".join(errs))
            else:
                rc.ok("V17", oid)

    # ---------- V18 信源四级可信度与防脏资料污染核查 ----------
    for s in _lst(model, "sources"):
        rc.applicable("V18")
        sid = s.get("id")
        stype = s.get("type")
        stier = s.get("source_tier")
        if stype == "standard" and stier == "T4":
            rc.add("V18", sid, "FAIL", "严禁将 T4 普通网页/营销软文登记为规范标准（standard）来源")
        elif stype == "standard" and stier not in ("T1", "T2"):
            rc.add("V18", sid, "REVIEW_REQUIRED", f"标准来源 {sid} 未标注 T1/T2 权威信源等级")
        else:
            rc.ok("V18", sid)

    valid_sources = set(sources_by_id) | {d["id"] for d in _lst(model,"decisions") if d.get("status") == "confirmed"}
    if calc_data:
        valid_sources.update("calc:"+r for r in calc_data.get("room_min_areas",{}))
        valid_sources.update("calc:"+r["id"] for r in calc_data.get("throughput",[]))
    for entry in _lst(model,"input_ledger"):
        if entry.get("status")=="confirmed" or entry.get("source"):
            confirmed_value_sources.append((entry["id"],entry.get("source")))
    for path,source in confirmed_value_sources:
        if source not in valid_sources:
            for rule in ("V03","V18"):
                rc.applicable(rule)
                rc.add(rule,path,"FAIL",f"确认值引用无法解析 {source!r}")
    for vpath, src_id in confirmed_value_sources:
        s = sources_by_id.get(src_id)
        if s and s.get("source_tier") == "T4":
            rc.applicable("V18")
            rc.add("V18", vpath, "FAIL", f"已确认参数 {vpath} 引用了 T4 低可信网贴来源 {src_id}")

    # ---------- V19 输入溯源与四类出身标签核查 ----------
    ledger = _lst(model, "input_ledger")
    if not ledger:
        rc.applicable("V19")
        rc.add("V19", "INPUT_LEDGER", "REVIEW_REQUIRED",
               "未填写 input_ledger（项目级输入与代拟假设台账），建议补充以便自动生成客户溯源对照表")
    for il in ledger:
        rc.applicable("V19")
        iid = il.get("id", "IL")
        org = il.get("origin")
        st = il.get("status", "tentative")
        src = il.get("source")
        if org == "client_specified":
            s_obj = sources_by_id.get(src)
            if not src or not s_obj or s_obj.get("type") not in CLIENT_SOURCE_TYPES:
                rc.add("V19", iid, "FAIL",
                       f"标为甲方给定（client_specified）的条目必须绑定客户原始文件或底图出处（当前 source={src!r}），严禁假借甲方名义")
            else:
                rc.ok("V19", iid)
        elif org in ("client_tbd", "site_assumed"):
            if st == "confirmed":
                rc.add("V19", iid, "FAIL",
                       f"标为 {org}（待甲方拍板或现场待核）的前提尚未核实，不得标为 confirmed")
            elif not (il.get("basis_or_impact") or "").strip():
                rc.add("V19", iid, "FAIL", f"{org} 条目必须写明推算依据或前提改变时的影响（basis_or_impact）")
            else:
                rc.ok("V19", iid)
        elif org == "engineer_derived":
            if not (il.get("basis_or_impact") or "").strip():
                rc.add("V19", iid, "FAIL", "我方推算完善（engineer_derived）条目必须写明工艺/规范/测算依据（basis_or_impact）")
            else:
                rc.ok("V19", iid)

    # 检查房间和取值节点上的 origin 一致性
    for r in rooms.values():
        if r.get("kind") == "external" or not r.get("origin"):
            continue
        rc.applicable("V19")
        rid, org = r["id"], r["origin"]
        if org == "client_specified":
            src = r.get("origin_source") or (r.get("area_target") or {}).get("source")
            s_obj = sources_by_id.get(src)
            if not src or not s_obj or s_obj.get("type") not in CLIENT_SOURCE_TYPES:
                rc.add("V19", f"room:{rid}", "FAIL",
                       f"房间 {rid} 标为甲方给定（client_specified），但未绑定有效的客户文件/底图 source（当前 {src!r}）")
            else:
                rc.ok("V19", f"room:{rid}")
        elif org == "engineer_derived":
            note = r.get("origin_note") or (r.get("area_target") or {}).get("note") or (r.get("area_target") or {}).get("source")
            if not note:
                rc.add("V19", f"room:{rid}", "FAIL", f"房间 {rid} 标为我方推算完善，必须附推算理由或决定编号")
            else:
                rc.ok("V19", f"room:{rid}")
        else:
            rc.ok("V19", f"room:{rid}")

    for vpath, v in value_nodes:
        org = v.get("origin")
        if not org:
            continue
        rc.applicable("V19")
        if org not in ORIGINS:
            rc.add("V19", vpath, "FAIL", f"origin={org!r} 不在 {sorted(ORIGINS)}")
        elif org in ("client_tbd", "site_assumed") and v.get("status") == "confirmed":
            rc.add("V19", vpath, "FAIL", f"{vpath} 出身为 {org}，未确认前不得标为 confirmed")
        elif org == "client_specified":
            s_obj = sources_by_id.get(v.get("source"))
            if not s_obj or s_obj.get("type") not in CLIENT_SOURCE_TYPES:
                rc.add("V19", vpath, "FAIL", f"{vpath} 标为甲方给定，但 source={v.get('source')!r} 不是客户/底图文件")
            else:
                rc.ok("V19", vpath)
        else:
            rc.ok("V19", vpath)

    rc.measurements = {
        "project_tier": proj_tier,
        "rooms_current": n_cur, "rooms_reserved": n_res,
        "process_steps_count": len(psteps),
        "input_ledger_by_origin": {
            org: sum(1 for x in ledger if x.get("origin") == org) for org in sorted(ORIGINS)
        },
        "area_target_total_m2": round(sum((r.get("area_target") or {}).get("value") or 0
                                          for r in rooms.values()
                                          if r.get("phase") == "current"
                                          and isinstance((r.get("area_target") or {}).get("value"), (int, float))), 2),
        "routes": {c: len(v) for c, v in cats.items()},
    }
    closed = {r["category"] for r in routes if len(r.get("nodes",[])) >= 2 and len(r.get("via",[])) == len(r["nodes"])-1
              and all(oid in openings and openings[oid].get("construction_state") != "blocked"
                      and set(openings[oid].get("between",[])) == set(r["nodes"][i:i+2]) for i,oid in enumerate(r["via"]))}
    rc.measurements["coverage_ledger"] = coverage(model, usable, required=required, closed=closed)
    rc.measurements["criteria_overrides"] = list(model.get("criteria_overrides", [])) + ((calc_data or {}).get("anti_gaming_overrides", []))
    for entry in rc.measurements["criteria_overrides"]:
        if not isinstance(entry,dict) or any(entry.get(k) in (None,"",[]) for k in ("reason","objects","residual_deviation","reviewer")):
            rc.applicable("V16")
            rc.add("V16", "CRITERIA_OVERRIDE","NOT_RUN","判据变更缺少依据、对象、残余偏差或复核人")
    from plan_rules import check_plan
    check_plan(rc,model,calc_data)
    return rc.finalize()


def main(argv=None):
    ap = argparse.ArgumentParser(description="edcad 设计数据、测算与溯源检查 V01–V19")
    ap.add_argument("model")
    ap.add_argument("--calc", help="方案级工程定量测算结果 01_sizing_calc.json")
    ap.add_argument("-o", "--out")
    ap.add_argument("-q", "--quiet", action="store_true")
    a = ap.parse_args(argv)
    try:
        model = load_json(a.model)
        calc_data = load_json(a.calc) if a.calc else None
    except Exception as e:  # noqa: BLE001
        print(f"ERROR 无法读取输入：{e}")
        return 3
    rec = validate(model, canonical_hash(model), str(Path(a.model)), calc_data=calc_data)
    if a.calc:
        from edcad_common import file_sha256
        rec["inputs"]["calc_file_sha256"] = file_sha256(a.calc)
    if a.out:
        dump_json(rec, a.out)
    if not a.quiet:
        print_receipt(rec)
    return 2 if any(r["status"] in ("FAIL", "ERROR", "NOT_RUN") for r in rec["rules"].values()) else 0


if __name__ == "__main__":
    sys.exit(main())
