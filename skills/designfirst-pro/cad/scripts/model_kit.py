"""DesignFirst Pro 精简建模工具：用几十行 Python 构造标准 model.json 与 sizing_input.json。"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from edcad_common import SCHEMA_VERSION, canonical_hash, dump_json, file_sha256  # noqa: E402

ROUTE_LAYERS = {
    "staff": "流线-人员",
    "visitor": "流线-人员",
    "maintenance": "流线-人员",
    "equipment": "流线-物料",
    "material": "流线-物料",
    "sample": "流线-物料",
    "product": "流线-物料",
    "waste": "流线-污物",
    "evacuation": "流线-疏散",
}


def _poly_centroid(pts: list[list[float]]) -> list[float]:
    if not pts:
        return [0.0, 0.0]
    area2 = 0.0
    cx = 0.0
    cy = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        cross = x1 * y2 - x2 * y1
        area2 += cross
        cx += (x1 + x2) * cross
        cy += (y1 + y2) * cross
    if abs(area2) > 1e-6:
        return [round(cx / (3.0 * area2), 1), round(cy / (3.0 * area2), 1)]
    return [round(sum(p[0] for p in pts) / n, 1), round(sum(p[1] for p in pts) / n, 1)]


class Model:
    """单层工程方案模型构建器。"""

    def __init__(
        self,
        id: str,
        name: str,
        client: str = "",
        revision: str = "A",
        industry: str = "",
        mep_strategy: str = "",
        stage: str = "design_confirm",
        tier: str = "L2",
        scope: str = "",
        out_of_scope: list[str] | None = None,
        required_routes: list[str] | None = None,
        status: str = "client_review",
        regulatory_bodies: list[str] | None = None,
        key_hazards: list[str] | None = None,
    ):
        self._id = id
        self._tier = tier
        self._data: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "project": {
                "id": id,
                "name": name,
                "client": client,
                "stage": stage,
                "tier": tier,
                "revision": revision,
                "status": status,
                "units": "mm",
                "scope": scope or name,
                "out_of_scope": list(out_of_scope or ["逐房间负荷精算", "管网综合与施工详图"]),
                "required_route_categories": list(
                    required_routes or ["staff", "material", "product", "waste", "evacuation"]
                ),
            },
            "domain_profile": {
                "industry": industry or "工程空间方案设计",
                "regulatory_bodies": list(regulatory_bodies or []),
                "key_hazards": list(key_hazards or []),
                "mep_strategy": mep_strategy or "按项目投资档位配置通用环控与公用工程支撑空间",
            },
            "process_steps": [],
            "sources": [],
            "roles": [],
            "zones": [],
            "rooms": [],
            "openings": [],
            "equipment": [],
            "routes": [],
            "decisions": [],
            "issues": [],
            "input_ledger": [],
        }
        self._sizing_rooms: list[dict[str, Any]] = []
        self._sizing_site: dict[str, Any] = {}
        self._sizing_extra: dict[str, Any] = {}

    def source_base(
        self,
        file: str,
        floor: str,
        note: str,
        sha256: str | None = None,
        id: str = "SRC-BASE-01",
        version: str = "V1",
        source_tier: str = "T1",
    ) -> Model:
        digest = sha256
        if not digest:
            p = Path(file)
            digest = file_sha256(p) if p.is_file() else "0" * 64
        self._data["sources"].append({
            "id": id,
            "type": "base_drawing",
            "file": file,
            "version": version,
            "sha256": digest,
            "units": "mm",
            "floor": floor,
            "read_status": "verified",
            "verify_note": note,
            "source_tier": source_tier,
        })
        return self

    def source(self, id: str, type: str, file: str, **extra) -> Model:
        entry = {
            "id": id,
            "type": type,
            "file": file,
            "read_status": extra.pop("read_status", "verified"),
            "source_tier": extra.pop("source_tier", "T1"),
        }
        entry.update(extra)
        self._data["sources"].append(entry)
        return self

    def role(self, id: str, name: str, kind: str = "person") -> Model:
        self._data["roles"].append({"id": id, "name": name, "kind": kind})
        return self

    def zone(self, id: str, name: str, desc: str = "") -> Model:
        self._data["zones"].append({"id": id, "name": name, "description": desc})
        return self

    def exit(self, id: str, name: str) -> Model:
        self._data["rooms"].append({
            "id": id,
            "name": name,
            "kind": "external",
            "phase": "current",
            "is_exit": True,
            "allowed_roles": ["*"],
        })
        return self

    def room(
        self,
        id: str,
        name: str,
        zone: str,
        rect: tuple[float, float, float, float] | None = None,
        poly: list[list[float]] | None = None,
        target: float | None = None,
        target_note: str = "",
        target_status: str = "tentative",
        target_source: str | None = None,
        wall: str = "panel_50",
        roles: list[str] | None = None,
        function: str = "",
        hazard: str = "neutral",
        pressure: float | None = None,
        through: bool = True,
        kind: str = "room",
        phase: str = "current",
        origin: str | None = None,
        insert: list[float] | None = None,
        **extra,
    ) -> Model:
        if poly is not None:
            boundary = [[float(p[0]), float(p[1])] for p in poly]
        elif rect is not None:
            x1, y1, x2, y2 = rect
            boundary = [[float(x1), float(y1)], [float(x2), float(y1)], [float(x2), float(y2)], [float(x1), float(y2)]]
        else:
            raise ValueError(f"房间 {id} 必须提供 rect 或 poly")

        entry: dict[str, Any] = {
            "id": id,
            "name": name,
            "zone": zone,
            "function": function or name,
            "kind": kind,
            "phase": phase,
            "through_allowed": through,
            "hazard_class": hazard,
            "allowed_roles": list(roles or ["*"]),
            "wall_type": wall,
            "cad": {
                "block": "EDC_ROOM_TAG",
                "layer": "标注-房间信息",
                "insert": list(insert) if insert else _poly_centroid(boundary),
                "boundary": boundary,
            },
        }
        if pressure is not None:
            entry["pressure_regime"] = pressure
        if target is not None:
            at: dict[str, Any] = {"value": float(target), "unit": "m2", "status": target_status}
            if target_status == "confirmed" and target_source:
                at["source"] = target_source
            elif target_note:
                at["note"] = target_note
            elif target_status == "tentative":
                at["note"] = "方案暂定目标面积"
            entry["area_target"] = at
        if origin:
            entry["origin"] = origin
        entry.update(extra)
        self._data["rooms"].append(entry)
        return self

    def door(
        self,
        id: str,
        between: list[str] | tuple[str, str],
        at: tuple[float, float] | list[float],
        rot: float = 0,
        width: float = 1000,
        kind: str = "door",
        direction: str = "both",
        swing: float | None = 350,
        status: str = "tentative",
        source: str | None = None,
        note: str = "",
        layer: str | None = None,
        **extra,
    ) -> Model:
        is_pb = kind == "passbox"
        blk = "EDC_PASSBOX" if is_pb else "EDC_DOOR"
        lyr = layer or ("门窗-传递窗" if is_pb else "门窗-洁净平开门")
        cwt: dict[str, Any] = {"value": width, "unit": "mm", "status": status}
        if status == "confirmed" and source:
            cwt["source"] = source
        else:
            cwt["note"] = note or ("传递窗净宽" if is_pb else "门洞暂定净宽")
        cad_obj: dict[str, Any] = {
            "block": blk,
            "layer": lyr,
            "insert": [float(at[0]), float(at[1])],
            "rotation": rot,
        }
        if not is_pb and swing is not None:
            cad_obj["swing_clear"] = swing
        entry: dict[str, Any] = {
            "id": id,
            "type": kind,
            "between": [between[0], between[1]],
            "direction": direction,
            "clear_width_target": cwt,
            "cad": cad_obj,
        }
        entry.update(extra)
        self._data["openings"].append(entry)
        return self

    def equip(
        self,
        id: str,
        name: str,
        room: str,
        at: tuple[float, float] | list[float],
        w: float,
        d: float,
        h: float | None = None,
        rot: float = 0,
        category: str = "core",
        status: str = "placeholder",
        weight: float | None = None,
        source: str | None = None,
        note: str = "",
        layer: str | None = None,
        **extra,
    ) -> Model:
        size_val: dict[str, float] = {"w": w, "d": d}
        if h is not None:
            size_val["h"] = h
        val_status = "confirmed" if (status == "confirmed" and source) else "tentative"
        st: dict[str, Any] = {"value": size_val, "unit": "mm", "status": val_status}
        if val_status == "confirmed":
            st["source"] = source
        else:
            st["note"] = note or "方案设备占位尺寸"
        layer_map = {"core": "设备-工艺核心", "bench": "设备-实验台柜", "mep": "设备-机电主机"}
        entry: dict[str, Any] = {
            "id": id,
            "name": name,
            "room": room,
            "category": category,
            "model_status": status,
            "size_target": st,
            "cad": {
                "block": "EDC_EQUIP",
                "layer": layer or layer_map.get(category, "设备-工艺核心"),
                "insert": [float(at[0]), float(at[1])],
                "rotation": rot,
            },
        }
        if weight is not None:
            entry["operating_weight_kg"] = weight
        entry.update(extra)
        self._data["equipment"].append(entry)
        return self

    def route(
        self,
        id: str,
        category: str,
        roles: list[str],
        nodes: list[str],
        via: list[str],
        scenario: str = "",
        arrow: tuple[float, float, float] | None = None,
        **extra,
    ) -> Model:
        marks = []
        if arrow is not None:
            marks.append({
                "id": f"{id}-M1",
                "block": "EDC_ARROW",
                "layer": ROUTE_LAYERS.get(category, "流线-物料"),
                "insert": [float(arrow[0]), float(arrow[1])],
                "rotation": float(arrow[2]),
            })
        entry: dict[str, Any] = {
            "id": id,
            "category": category,
            "roles": list(roles),
            "scenario": scenario or id,
            "nodes": list(nodes),
            "via": list(via),
            "cad_marks": marks,
        }
        entry.update(extra)
        self._data["routes"].append(entry)
        return self

    def step(self, id: str, kind: str, name: str, rooms: list[str], note: str = "", **extra) -> Model:
        entry: dict[str, Any] = {"id": id, "kind": kind, "name": name, "rooms": list(rooms)}
        if note:
            entry["note"] = note
        entry.update(extra)
        self._data["process_steps"].append(entry)
        return self

    def issue(
        self,
        id: str,
        title: str,
        type: str = "design",
        status: str = "open",
        objects: list[str] | None = None,
        handling: str = "",
        close_condition: str = "",
        owner: str = "",
        blocks_gates: list[str] | None = None,
        **extra,
    ) -> Model:
        entry: dict[str, Any] = {
            "id": id,
            "type": type,
            "status": status,
            "title": title,
            "objects": list(objects or []),
            "handling": handling,
            "close_condition": close_condition,
            "owner": owner,
            "blocks_gates": list(blocks_gates or []),
        }
        entry.update(extra)
        self._data["issues"].append(entry)
        return self

    def ledger(
        self,
        id: str,
        category: str,
        origin: str,
        content: str,
        status: str = "tentative",
        source: str | None = None,
        basis_or_impact: str = "",
        **extra,
    ) -> Model:
        entry: dict[str, Any] = {
            "id": id,
            "category": category,
            "origin": origin,
            "status": status,
            "content": content,
        }
        if source:
            entry["source"] = source
        if basis_or_impact:
            entry["basis_or_impact"] = basis_or_impact
        entry.update(extra)
        self._data["input_ledger"].append(entry)
        return self

    def decision(
        self,
        id: str,
        title: str,
        choice: str,
        status: str = "confirmed",
        reason: str = "",
        **extra,
    ) -> Model:
        entry: dict[str, Any] = {
            "id": id,
            "title": title,
            "choice": choice,
            "status": status,
            "reason": reason,
        }
        entry.update(extra)
        self._data["decisions"].append(entry)
        return self

    def sizing_site(self, **kwargs) -> Model:
        self._sizing_site.update(kwargs)
        return self

    def sizing_room(self, room_id: str, equipment: list[dict[str, Any]] | None = None, **extra) -> Model:
        entry: dict[str, Any] = {"room_id": room_id, "equipment_list": list(equipment or [])}
        entry.update(extra)
        self._sizing_rooms.append(entry)
        return self

    def sizing_extra(self, **kwargs) -> Model:
        self._sizing_extra.update(kwargs)
        return self

    def build_sizing_input(self) -> dict[str, Any] | None:
        if not self._sizing_rooms and not self._sizing_site and not self._sizing_extra:
            return None
        out: dict[str, Any] = {
            "project_id": self._id,
            "project_tier": self._tier,
            "room_envelopes": list(self._sizing_rooms),
        }
        if self._sizing_site:
            out["site"] = dict(self._sizing_site)
        out.update(self._sizing_extra)
        return out

    def build(self) -> tuple[dict[str, Any], dict[str, Any] | None]:
        data = dict(self._data)
        sizing = self.build_sizing_input()
        if sizing is not None:
            data["sizing_basis"] = {
                "input_sha256": canonical_hash(sizing),
                "room_ids": [r["room_id"] for r in self._sizing_rooms],
            }
        return data, sizing

    def save(self, floor_dir: str | Path) -> tuple[Path, Path | None]:
        root = Path(floor_dir).resolve()
        data, sizing = self.build()
        model_p = root / "model" / "model.json"
        dump_json(data, model_p)
        sizing_p: Path | None = None
        if sizing is not None:
            sizing_p = root / "design" / "01_sizing_calc_input.json"
            dump_json(sizing, sizing_p)
        return model_p, sizing_p
