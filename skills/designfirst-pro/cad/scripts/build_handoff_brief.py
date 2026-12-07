"""从 model.json 生成 CAD 任务书（handoff_brief.md）。仅依赖标准库。

用法：python build_handoff_brief.py model.json -o cad/handoff_brief.md
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cad_standards import (  # noqa: E402
    WALL_TYPES,
    detect_equip_archetype,
    format_tangent_door_code,
    infer_room_wall_type,
    resolve_equip_layer,
    resolve_opening_layer,
    resolve_room_tag_layer,
    resolve_route_layer,
)
from edcad_common import canonical_hash, load_json, now_iso  # noqa: E402


def render_handoff(model: dict, model_sha: str) -> str:
    proj = model.get("project") or {}
    bases = [s for s in model.get("sources") or [] if s.get("type") == "base_drawing"]
    lines = [
        f"# CAD 执行任务书：{proj.get('name', '')}（版本 {proj.get('revision', 'A')}）",
        "",
        f"- **生成时间**：{now_iso()}",
        "- **阶段标识（必须写入图框）**：方案设计·供客户确认·不作施工用",
        f"- **模型指纹 `model_sha256`**：`{model_sha}`",
        f"- **单位 / 默认细线规约**：`{proj.get('units', 'mm')}`（全图默认细线 `const_width=0` 不加粗；中文分类图层；白底彩色 2 页矢量 PDF）",
        "",
        "## 1. 底图保护、双机接力与固定约束",
        "",
    ]
    if bases:
        for b in bases:
            lines.append(
                f"- `{b.get('id')}`：`{b.get('file')}`（楼层 `{b.get('floor','-')}`，"
                f"单位 `{b.get('units','mm')}`，状态 `{b.get('read_status')}`，"
                f"sha256 `{str(b.get('sha256',''))[:16]}…`）—— {b.get('verify_note','')}"
            )
    else:
        lines.append("- （未登记底图）")
    lines += [
        "- **底图保护**：严禁在未校准无底图时伪造假柱网；已校准原建筑底图全部归灰锁定在 `原建-建筑底图`（ACI 252），直接以 `1:1 mm` 坐标叠画。",
        "- **可调范围**：局部非承重隔墙与门位可在 `±50 mm` 内微调避让柱边，面积偏差不超过 `±10%` 且不改变拓扑连接；超出范围须退回主设计更新 `model.json`。",
        "- **单机/双机接力铁律**：若打包至另一台 CAD 工作站微调图面，严禁删除/炸碎带隐藏 `ID` 的属性块；完工后**必须回传跑通 `S8 readback_dxf.py` 与 `S9 gate.py`** 方可外发。",
        "",
        "## 2. 房间、隔墙构造与标签清单（净边界写入隐藏不打印层 `校验-净面积边界`）",
        "",
        "| 编号 `ID` | 名称 `NAME` | 隔墙构造图层 | 阶段 `PHASE` | 目标面积(m²) | 受控指标（有用直给） | 标签层 / 定位 `(x,y)` |",
        "|---|---|---|---|---:|---|---|",
    ]
    for r in model.get("rooms") or []:
        if r.get("kind") == "external":
            continue
        at = (r.get("area_target") or {}).get("value")
        wt_k = infer_room_wall_type(r)
        wt_layer = WALL_TYPES[wt_k]["layer"]
        env = []
        if (r.get("cleanliness") or {}).get("value"):
            env.append(str(r["cleanliness"]["value"]))
        if (r.get("dew_point") or {}).get("value"):
            env.append(f"Dp{r['dew_point']['value']}")
        if (r.get("temp_rh") or {}).get("value"):
            env.append(str(r["temp_rh"]["value"]))
        pv = r.get("pressure_regime")
        if isinstance(pv, (int, float)) and pv != 0:
            env.append(f"{int(pv):+d}Pa")
        env_s = " / ".join(env) if env else "（常规无特殊受控指标，图面从简）"
        cad = r.get("cad") or {}
        ins = cad.get("insert")
        ins_s = f"`{resolve_room_tag_layer(r)}` ({ins[0]}, {ins[1]})" if ins else "-"
        lines.append(
            f"| `{r['id']}` | {r.get('name','')} | `{wt_layer}` | `{r.get('phase')}` | "
            f"{at if at is not None else '待定'} | {env_s} | {ins_s} |"
        )

    lines += [
        "",
        "## 3. 门、开口与传递窗清单（天正门代号 + 隐藏 `ID`/`SWING_CLEAR` 属性）",
        "",
        "| 编号 `ID` | 天正代号 | 类型 | 连接两侧 | 目标净宽(mm) | 互锁要求 | 标准图层 | 定位 `(x,y)` / 转向 |",
        "|---|---|---|---|---:|---|---|---|",
    ]
    for o in model.get("openings") or []:
        cw = (o.get("clear_width_target") or {}).get("value")
        cad = o.get("cad") or {}
        ins = cad.get("insert")
        pos = f"({ins[0]}, {ins[1]}) / {cad.get('rotation', 0)}°" if ins else "-"
        btw = " ↔ ".join(o.get("between") or [])
        lines.append(
            f"| `{o['id']}` | `{format_tangent_door_code(o)}` | `{o.get('type')}` | `{btw}` | "
            f"{cw if cw is not None else '待定'} | {o.get('interlock') or '-'} | "
            f"`{resolve_opening_layer(o)}` | {pos} |"
        )

    lines += [
        "",
        "## 4. 7 类参数化设备清单（自动按真实 `W×D` 动态绘形 + 虚线操作检修区）",
        "",
        "| 编号 `ID` | 名称 | 所在房间 | 参数化原型 | 目标尺寸 W×D×H (mm) | 标准图层 | 定位 `(x,y)` |",
        "|---|---|---|---|---|---|---|",
    ]
    for e in model.get("equipment") or []:
        sv = (e.get("size_target") or {}).get("value")
        sz = f"{sv.get('w')}×{sv.get('d')}×{sv.get('h')}" if isinstance(sv, dict) else "-"
        cad = e.get("cad") or {}
        ins = cad.get("insert")
        lines.append(
            f"| `{e['id']}` | {e.get('name','')} | `{e.get('room')}` | `{detect_equip_archetype(e)}` | "
            f"{sz} | `{resolve_equip_layer(e)}` | {f'({ins[0]}, {ins[1]})' if ins else '-'} |"
        )

    lines += [
        "",
        "## 5. 圆角分道流线与图面箭头清单（写入 `EDC_ARROW` 隐藏 `ID` 与 `ROUTE`）",
        "",
        "| 路线编号 | 类别 | 标准图层 | 节点序列 | 箭头对象 `(ID @ 坐标 / 转向)` |",
        "|---|---|---|---|---|",
    ]
    for rt in model.get("routes") or []:
        rlayer = resolve_route_layer(rt.get("category", ""))
        marks = rt.get("cad_marks") or []
        m_str = "；".join(
            f"`{m['id']}`({m['insert'][0]},{m['insert'][1]})/{m.get('rotation',0)}°"
            for m in marks if m.get("insert")
        ) or "（无图面箭头）"
        lines.append(
            f"| `{rt['id']}` | `{rt.get('category')}` | `{rlayer}` | "
            f"`{' → '.join(rt.get('nodes') or [])}` | {m_str} |"
        )

    lines += [
        "",
        "## 6. 一键出图、保存顺序与回读验收硬性要求",
        "",
        "1. **直接生成标准底图与 含按需详图的彩色 PDF**：`python scripts/render_cad.py model/model.json -o cad/out/plan.dxf --pdf cad/out/plan.pdf`（可选 `--base-dxf` 与 `--autocad-com`）。",
        "2. **绘制与转换**：模型生成 DXF 与矢量 PDF，随后用本机 CAD 转换 DWG。人工精修后重新生成对应回执并核对交付文件（`FA-01 平面设备尺寸图` + `FA-02 人物污流线压差图`）。",
        "3. **属性与图层洁净**：全图保持默认细线（`const_width=0`），按需建中文分类层；门块带 `ID/SWING_CLEAR`、房标带 `ID/NAME/PHASE`、箭头带 `ID/ROUTE`。",
        "4. **交付前自检**：执行 `readback_dxf.py` 确保 `R01–R14` 无 `FAIL`/`ERROR`。",
        "",
    ]
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="生成 CAD 任务书 handoff_brief.md")
    ap.add_argument("model")
    ap.add_argument("-o", "--out", required=True)
    a = ap.parse_args(argv)
    model = load_json(a.model)
    text = render_handoff(model, canonical_hash(model))
    out_p = Path(a.out)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(text, encoding="utf-8")
    print(f"[build_handoff_brief] 已生成：{out_p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
