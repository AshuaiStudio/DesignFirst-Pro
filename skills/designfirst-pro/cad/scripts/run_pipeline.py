"""DesignFirst Pro 一键出图流水线：测算 -> 校验 -> 渲染 -> 回读 -> 预览图 -> 客户包，并按三类分级汇总。"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from edcad_common import dump_json, load_json, now_iso  # noqa: E402

# ① 自己修、不汇报（仅 FAIL / ERROR；R04 的 FAIL 也属此类）
CLASS1_RULES = {
    "V01", "V02", "V03", "V11",
    "R01", "R02", "R03", "R05", "R06", "R07", "R08", "R10", "R13", "R14",
}

# ② 退回去改设计（FAIL / ERROR；另含 R04 实测比目标小 15% 以上）
CLASS2_RULES = {
    "V04", "V05", "V06", "V07", "V08", "V09", "V12", "V16", "V20", "V21",
    "R09", "R11", "R12",
}

CLASS2_ADVICE = {
    "V04": "核对流线连通与门洞配置（P3 方案推演）",
    "V05": "核对角色准入与分区边界（P3 方案推演）",
    "V06": "核对禁行与防穿越动线（P3 方案推演）",
    "V07": "核对房间可达与走廊连接（P3 方案推演）",
    "V08": "核对疏散路径与安全出口（P3 方案推演）",
    "V09": "核对必需路线与废物外运（P3 方案推演）",
    "V12": "核对设备尺寸与房间容纳空间（P3 方案推演）",
    "V16": "核对面积下限、机房预留与搬运门宽（P3 方案推演）",
    "V20": "核对设备需求台数与图面实例（P3 方案推演）",
    "V21": "补齐在用房间可通行出入口（P3 方案推演）",
    "R04": "核对墙厚扣减与房间面积分配（P3 方案推演）",
    "R09": "消除构件骑墙或门扇/设备硬碰撞（P3 方案推演）",
    "R11": "修复断开的可见实体或流线连续性（P3 方案推演）",
    "R12": "修复墙体开洞或缺失的房间出入口（P3 方案推演）",
}


def _run_step(cmd: list[str], cwd: Path, log_path: Path) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    log_path.write_text(proc.stdout or "", encoding="utf-8")
    return proc.returncode


def _tail_lines(log_path: Path, n: int = 40) -> str:
    if not log_path.is_file():
        return ""
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-n:])


def _render_previews(pdf_path: Path, preview_dir: Path, stem: str, dpi: int = 110) -> list[str]:
    import pymupdf

    preview_dir.mkdir(parents=True, exist_ok=True)
    for old in preview_dir.glob(f"{stem}_p*.png"):
        old.unlink(missing_ok=True)
    out_paths: list[str] = []
    doc = pymupdf.open(str(pdf_path))
    try:
        for i, page in enumerate(doc, 1):
            pix = page.get_pixmap(dpi=dpi)
            png_p = preview_dir / f"{stem}_p{i}.png"
            pix.save(str(png_p))
            out_paths.append(png_p.relative_to(preview_dir.parent.parent).as_posix())
    finally:
        doc.close()
    return out_paths


def _check_target_baseline(model: dict, baseline_path: Path) -> list[dict]:
    current: dict[str, dict] = {}
    for room in model.get("rooms") or []:
        if not isinstance(room, dict) or room.get("kind") == "external":
            continue
        rid = room.get("id")
        if not rid:
            continue
        at = (room.get("area_target") or {}).get("value")
        req = room.get("requested_area_m2")
        current[rid] = {
            "area_target": float(at) if isinstance(at, (int, float)) else None,
            "requested_area_m2": float(req) if isinstance(req, (int, float)) else None,
        }
    if not baseline_path.is_file():
        dump_json({"created_at": now_iso(), "rooms": current}, baseline_path)
        return []
    base = (load_json(baseline_path) or {}).get("rooms") or {}
    lowered: list[dict] = []
    for rid, bvals in base.items():
        cvals = current.get(rid)
        if not cvals:
            continue
        for field in ("area_target", "requested_area_m2"):
            bv = bvals.get(field)
            cv = cvals.get(field)
            if isinstance(bv, (int, float)) and bv > 0 and isinstance(cv, (int, float)):
                if cv < bv * 0.99:
                    pct = (cv - bv) / bv * 100.0
                    lowered.append({
                        "room": rid,
                        "field": field,
                        "baseline": bv,
                        "current": cv,
                        "delta_pct": round(pct, 1),
                    })
    return lowered


def _classify_findings(
    model: dict,
    validate_rec: dict | None,
    readback_rec: dict | None,
    extra_notes: list[dict],
) -> tuple[list[dict], list[dict], list[dict]]:
    tier1: list[dict] = []
    tier2: list[dict] = []
    tier3: list[dict] = list(extra_notes)

    room_targets: dict[str, float] = {}
    for room in model.get("rooms") or []:
        if isinstance(room, dict) and room.get("id"):
            tv = (room.get("area_target") or {}).get("value")
            if isinstance(tv, (int, float)) and tv > 0:
                room_targets[room["id"]] = float(tv)

    actual_map = (((readback_rec or {}).get("measurements") or {}).get("area_actual_m2") or {})

    all_findings = []
    for rec in (validate_rec, readback_rec):
        if rec:
            all_findings.extend(rec.get("findings") or [])

    for item in all_findings:
        rule = str(item.get("rule") or "UNKNOWN")
        status = str(item.get("status") or "")
        obj = str(item.get("object") or "")
        msg = str(item.get("message") or "")
        if status == "PASS":
            continue
        entry = {"rule": rule, "status": status, "object": obj, "message": msg}
        if rule == "R04":
            if status in ("FAIL", "ERROR"):
                tier1.append(entry)
            elif status == "REVIEW_REQUIRED":
                act = (actual_map.get(obj) or {}).get("value")
                tgt = room_targets.get(obj)
                if isinstance(act, (int, float)) and isinstance(tgt, (int, float)) and tgt > 0:
                    if (act - tgt) / tgt < -0.15:
                        entry["advice"] = CLASS2_ADVICE["R04"]
                        tier2.append(entry)
                        continue
                tier3.append(entry)
            else:
                tier3.append(entry)
        elif rule in CLASS1_RULES and status in ("FAIL", "ERROR"):
            tier1.append(entry)
        elif rule in CLASS2_RULES and status in ("FAIL", "ERROR"):
            entry["advice"] = CLASS2_ADVICE.get(rule, "回到 P3 方案推演复核设计")
            tier2.append(entry)
        else:
            tier3.append(entry)
    return tier1, tier2, tier3


def _next_round(qa_dir: Path, forced_round: int | None) -> int:
    rf = qa_dir / "round.txt"
    if forced_round is not None:
        rnd = int(forced_round)
    else:
        prev = 0
        if rf.is_file():
            try:
                prev = int(rf.read_text(encoding="utf-8").strip())
            except ValueError:
                prev = 0
        rnd = prev + 1
    rf.write_text(str(rnd), encoding="utf-8")
    return rnd


def _write_error_report(floor_dir: Path, floor_name: str, rnd: int, step: str, log_path: Path) -> None:
    qa_dir = floor_dir / "qa"
    qa_dir.mkdir(parents=True, exist_ok=True)
    tail = _tail_lines(log_path, 40)
    md = [
        f"# 出图流水线报告 · {floor_name}（第 {rnd}/3 轮）",
        "",
        f"- **状态**：`ENGINE_ERROR`（步骤 `{step}` 失败）",
        f"- **日志文件**：`{log_path.relative_to(floor_dir).as_posix()}`",
        "",
        "## 日志末尾（最多 40 行）",
        "",
        "```text",
        tail or "(无输出)",
        "```",
        "",
    ]
    (qa_dir / "pipeline_report.md").write_text("\n".join(md), encoding="utf-8")
    dump_json(
        {
            "status": "ENGINE_ERROR",
            "floor": floor_name,
            "round": rnd,
            "failed_step": step,
            "log": log_path.relative_to(floor_dir).as_posix(),
            "created_at": now_iso(),
        },
        qa_dir / "pipeline_report.json",
    )


def run_floor(
    floor_dir: Path,
    base_dxf: Path | None = None,
    company: str = "",
    no_dwg: bool = False,
    stem: str | None = None,
    forced_round: int | None = None,
) -> int:
    floor_dir = floor_dir.resolve()
    floor_name = floor_dir.name
    model_path = floor_dir / "model" / "model.json"
    if not model_path.is_file():
        print(f"[run_pipeline] 找不到模型文件: {model_path}")
        return 2

    qa_dir = floor_dir / "qa"
    log_dir = qa_dir / "logs"
    qa_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    rnd = _next_round(qa_dir, forced_round)
    stem = stem or f"plan_{floor_name}"

    model = load_json(model_path)
    rev = str((model.get("project") or {}).get("revision") or "A")
    lowered_targets = _check_target_baseline(model, qa_dir / "targets_baseline.json")

    if base_dxf is None:
        auto_base = floor_dir / "base.dxf"
        if auto_base.is_file():
            base_dxf = auto_base
    else:
        base_dxf = base_dxf.resolve()

    extra_notes: list[dict] = []
    calc_in = floor_dir / "design" / "01_sizing_calc_input.json"
    calc_out = floor_dir / "design" / "01_sizing_calc.json"
    calc_md = floor_dir / "design" / "01_sizing_calc.md"

    # 1. 测算
    has_calc = False
    if calc_in.is_file():
        rc = _run_step(
            [sys.executable, str(SCRIPT_DIR / "run_sizing_calc.py"),
             str(calc_in), "-o", str(calc_out), "--md", str(calc_md)],
            floor_dir,
            log_dir / "01_sizing_calc.log",
        )
        if rc != 0:
            _write_error_report(floor_dir, floor_name, rnd, "run_sizing_calc", log_dir / "01_sizing_calc.log")
            print(f"[{floor_name}] ENGINE_ERROR: run_sizing_calc 失败，详见 qa/pipeline_report.md")
            return 2
        has_calc = True
    else:
        extra_notes.append({
            "rule": "CALC",
            "status": "NOT_RUN",
            "object": "design/01_sizing_calc_input.json",
            "message": "未提供定量测算输入文件，已跳过测算",
        })

    # 2. 校验
    val_out = qa_dir / "validate.json"
    val_cmd = [sys.executable, str(SCRIPT_DIR / "validate_model.py"), str(model_path), "-o", str(val_out)]
    if has_calc:
        val_cmd += ["--calc", str(calc_out)]
    rc = _run_step(val_cmd, floor_dir, log_dir / "02_validate.log")
    # validate_model 返回码：0=无FAIL，2=检出FAIL/ERROR/NOT_RUN（已正常写出validate.json），3=无法读取输入
    if rc not in (0, 1, 2) or not val_out.is_file():
        _write_error_report(floor_dir, floor_name, rnd, "validate_model", log_dir / "02_validate.log")
        print(f"[{floor_name}] ENGINE_ERROR: validate_model 失败，详见 qa/pipeline_report.md")
        return 2
    validate_rec = load_json(val_out)

    # 3. 渲染 CAD + PDF
    dxf_out = floor_dir / "cad" / "out" / f"{stem}.dxf"
    pdf_out = floor_dir / "cad" / "out" / f"{stem}.pdf"
    dwg_out = floor_dir / "cad" / "out" / f"{stem}.dwg"
    # 清理旧 DWG，避免禁用 AutoCAD 时残留上次产物
    dwg_out.unlink(missing_ok=True)
    dwg_out.with_suffix(".conversion.json").unlink(missing_ok=True)

    def _build_render_cmd(force_no_dwg: bool) -> list[str]:
        c = [
            sys.executable, str(SCRIPT_DIR / "render_cad.py"),
            str(model_path), "-o", str(dxf_out), "--pdf", str(pdf_out),
        ]
        if base_dxf:
            c += ["--base-dxf", str(base_dxf)]
        if company:
            c += ["--company", company]
        if force_no_dwg:
            c += ["--no-dwg"]
        return c

    render_log = log_dir / "03_render_cad.log"
    rc = _run_step(_build_render_cmd(no_dwg), floor_dir, render_log)
    dwg_note = ""
    if rc != 0 and not no_dwg:
        extra_notes.append({
            "rule": "AUTOCAD",
            "status": "REVIEW_REQUIRED",
            "object": stem,
            "message": "AutoCAD 发布失败，已改为 DXF+PDF",
        })
        dwg_note = "AutoCAD 发布失败，已改为 DXF+PDF"
        dwg_out.unlink(missing_ok=True)
        render_log = log_dir / "03_render_cad_fallback.log"
        rc = _run_step(_build_render_cmd(True), floor_dir, render_log)
    if rc != 0 or not dxf_out.is_file() or not pdf_out.is_file():
        _write_error_report(floor_dir, floor_name, rnd, "render_cad", render_log)
        print(f"[{floor_name}] ENGINE_ERROR: render_cad 失败，详见 qa/pipeline_report.md")
        return 2

    if dwg_out.is_file():
        dwg_mode = "native_autocad"
    else:
        dwg_mode = "none"
        if not dwg_note:
            dwg_note = "手动跳过 DWG（--no-dwg）" if no_dwg else "未检测到 AutoCAD，已输出 DXF 与 PDF"

    # 4. 回读
    rb_out = qa_dir / "readback.json"
    rb_cmd = [
        sys.executable, str(SCRIPT_DIR / "readback_dxf.py"),
        str(model_path), str(dxf_out), "--pdf", str(pdf_out), "-o", str(rb_out),
    ]
    if has_calc:
        rb_cmd += ["--calc", str(calc_out)]
    rc = _run_step(rb_cmd, floor_dir, log_dir / "04_readback.log")
    # readback_dxf 返回码：0=无FAIL，2=检出回读FAIL/NOT_RUN（已正常写出readback.json），3=整体ERROR
    if rc not in (0, 1, 2) or not rb_out.is_file():
        _write_error_report(floor_dir, floor_name, rnd, "readback_dxf", log_dir / "04_readback.log")
        print(f"[{floor_name}] ENGINE_ERROR: readback_dxf 失败，详见 qa/pipeline_report.md")
        return 2
    readback_rec = load_json(rb_out)

    # 5. PNG 预览图
    previews = _render_previews(pdf_out, qa_dir / "previews", stem, dpi=110)

    # 6. 分级统计
    tier1, tier2, tier3 = _classify_findings(model, validate_rec, readback_rec, extra_notes)

    # 7. 导出客户包
    pack_dir = floor_dir / "client_pack" / f"Rev{rev}"
    if pack_dir.exists():
        shutil.rmtree(pack_dir)
    if len(tier2) == 0:
        banner = "方案确认稿（待客户签认·不作施工详图用）"
    else:
        banner = f"方案讨论稿（含 {len(tier2)} 项待核设计问题，见问题清单）"
    pack_cmd = [
        sys.executable, str(SCRIPT_DIR / "export_client_pack.py"),
        str(model_path), "--pdf", str(pdf_out), "--banner", banner,
        "-o", str(pack_dir), "--docx",
    ]
    if has_calc:
        pack_cmd += ["--calc", str(calc_out)]
    if dwg_out.is_file():
        pack_cmd += ["--dwg", str(dwg_out)]
    rc = _run_step(pack_cmd, floor_dir, log_dir / "05_export_pack.log")
    if rc != 0:
        _write_error_report(floor_dir, floor_name, rnd, "export_client_pack", log_dir / "05_export_pack.log")
        print(f"[{floor_name}] ENGINE_ERROR: export_client_pack 失败，详见 qa/pipeline_report.md")
        return 2

    # 8. 记录轮次历史与报告
    hist_path = qa_dir / "round_history.json"
    hist = load_json(hist_path) if hist_path.is_file() else []
    hist.append({
        "round": rnd,
        "created_at": now_iso(),
        "tier1": len(tier1),
        "tier2": len(tier2),
        "tier3": len(tier3),
        "dwg_mode": dwg_mode,
    })
    dump_json(hist, hist_path)

    dwg_desc = f"`cad/out/{dwg_out.name}`（native_autocad）" if dwg_mode == "native_autocad" else f"无（{dwg_note}）"
    md = [
        f"# 出图流水线报告 · {floor_name}（第 {rnd}/3 轮）",
        "",
        f"- **DXF**：`cad/out/{dxf_out.name}`",
        f"- **PDF**：`cad/out/{pdf_out.name}`",
        f"- **DWG**：{dwg_desc}",
        f"- **客户包**：`client_pack/Rev{rev}/`（{banner}）",
        f"- **分级计数**：② 类需改设计 `{len(tier2)}` 项 ｜ ① 类自修 `{len(tier1)}` 项 ｜ ③ 类记录 `{len(tier3)}` 项",
        "",
        "## ② 类：需退回核对的设计问题",
        "",
    ]
    if tier2:
        md += ["| 编号 | 规则 | 对象 | 问题 | 建议回到哪一步 |", "|---|---|---|---|---|"]
        for idx, it in enumerate(tier2, 1):
            msg_clean = it["message"].replace("|", "/").replace("\n", " ")
            md.append(f"| D-{idx:02d} | `{it['rule']}` | `{it['object']}` | {msg_clean} | {it.get('advice', '')} |")
    else:
        md.append("无 ② 类设计问题。")

    md += ["", "## 目标下调记录（须写入决策台账说明理由）", ""]
    if lowered_targets:
        md += ["| 房间 | 字段 | 基线值 | 当前值 | 变化 |", "|---|---|---:|---:|---:|"]
        for row in lowered_targets:
            md.append(f"| `{row['room']}` | `{row['field']}` | {row['baseline']} | {row['current']} | {row['delta_pct']:+.1f}% |")
    else:
        md.append("无目标面积下调。")

    md += ["", "## ③ 类：记录提示（不挡出图）", ""]
    if tier3:
        cnt3 = Counter(it["rule"] for it in tier3)
        md.append("按规则计数：" + "，".join(f"`{k}`×{v}" for k, v in sorted(cnt3.items())))
        md.append("")
        for it in tier3[:10]:
            md.append(f"- `{it['rule']}`（{it['object']}）：{it['message']}")
        if len(tier3) > 10:
            md.append(f"- *（另有 {len(tier3) - 10} 条，见 `qa/pipeline_report.json`）*")
    else:
        md.append("无 ③ 类提示。")

    md += [
        "",
        "## ① 类：图纸表达自修项",
        "",
        f"共 `{len(tier1)}` 项（详见 `qa/pipeline_report.json`；按规则直接自修，不汇报给甲方）。",
        "",
        "## 预览图（请务必打开目视核查）",
        "",
    ]
    for p in previews:
        md.append(f"- `{p}`")

    md += ["", "## 下一步提示", ""]
    if len(tier2) == 0 and len(tier1) == 0:
        md.append("② 类与 ① 类均为 0。打开上方预览图完成看图自查 8 项，确认无误即可交付。")
    elif len(tier2) == 0:
        md.append(f"② 类为 0，仍有 {len(tier1)} 项 ① 类图纸自修项。修完或看图确认无碍后即可交付。")
    elif rnd >= 3:
        md.append("已达每层 3 轮上限。照样出图交付，把上方未解决的 ② 类问题写入待确认清单并在图面标注“待核”，汇报给甲方。")
    else:
        md.append("存在 ② 类设计问题。请按 `references/cad/问题分级.md` 回到方案推演重新选择，**禁止改数字凑过关**，改动记入决策台账后重跑本流水线。")

    (qa_dir / "pipeline_report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    dump_json(
        {
            "status": "OK",
            "floor": floor_name,
            "round": rnd,
            "created_at": now_iso(),
            "dwg_mode": dwg_mode,
            "dwg_note": dwg_note,
            "banner": banner,
            "outputs": {
                "dxf": f"cad/out/{dxf_out.name}",
                "pdf": f"cad/out/{pdf_out.name}",
                "dwg": f"cad/out/{dwg_out.name}" if dwg_out.is_file() else None,
                "previews": previews,
                "client_pack": f"client_pack/Rev{rev}",
            },
            "counts": {"tier1": len(tier1), "tier2": len(tier2), "tier3": len(tier3)},
            "tier1": tier1,
            "tier2": tier2,
            "tier3": tier3,
            "lowered_targets": lowered_targets,
        },
        qa_dir / "pipeline_report.json",
    )

    print(
        f"[{floor_name}] 第 {rnd}/3 轮完成 | DWG={dwg_mode} | "
        f"②={len(tier2)} ①={len(tier1)} ③={len(tier3)} | 预览={len(previews)} 页"
    )
    print(f"  报告: {qa_dir / 'pipeline_report.md'}")
    if lowered_targets:
        print(f"  注意: 检测到 {len(lowered_targets)} 项房间目标面积下调，须写入决策台账说明理由")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="DesignFirst Pro 一键出图与三类分级流水线")
    ap.add_argument("target", help="单层目录；配合 --all 时为包含各层子目录的总目录")
    ap.add_argument("--all", action="store_true", dest="run_all", help="批量运行目标目录下所有含 model/model.json 的子目录")
    ap.add_argument("--base-dxf", help="可选：原建筑底图 DXF（单层模式）")
    ap.add_argument("--company", default="", help="设计单位名称")
    ap.add_argument("--no-dwg", action="store_true", help="跳过 AutoCAD 原生 DWG 发布")
    ap.add_argument("--name", help="输出文件名前缀（默认 plan_<层目录名>）")
    ap.add_argument("--round", type=int, help="手动指定轮次号")
    a = ap.parse_args(argv)

    target = Path(a.target).resolve()
    if a.run_all:
        floors = sorted(
            p for p in target.iterdir()
            if p.is_dir() and (p / "model" / "model.json").is_file()
        )
        if not floors:
            print(f"[run_pipeline] 在 {target} 下未找到任何包含 model/model.json 的层目录")
            return 2
        worst_rc = 0
        for fl in floors:
            rc = run_floor(fl, base_dxf=None, company=a.company, no_dwg=a.no_dwg, forced_round=a.round)
            if rc != 0:
                worst_rc = rc
        return worst_rc

    return run_floor(
        target,
        base_dxf=Path(a.base_dxf) if a.base_dxf else None,
        company=a.company,
        no_dwg=a.no_dwg,
        stem=a.name,
        forced_round=a.round,
    )


if __name__ == "__main__":
    sys.exit(main())
