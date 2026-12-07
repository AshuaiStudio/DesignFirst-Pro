"""导出客户确认包：export_client_pack.py。

直接读取 S1-S4 建模时顺手贴好的四类出身标签（origin）：
  - client_specified（贵方原始给定）
  - engineer_derived（我方专业推算与补充完善）
  - client_tbd      （我方代拟业务基准·待贵方拍板）
  - site_assumed    （现场/物业待核工程前提）
自动分栏生成三份客户交付文档（Markdown + Word .docx），无需二次调研改写。
"""
from __future__ import annotations

import argparse
from tempfile import TemporaryDirectory
from gate import valid_artifact
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from edcad_common import TOOL_VERSION, canonical_hash, dump_json, file_sha256, load_json, now_iso  # noqa: E402

ORIGIN_LABELS = {
    "client_specified": "贵方提供",
    "engineer_derived": "我方推算完善",
    "client_tbd": "我方代拟待确认",
    "site_assumed": "现场待核前提",
}


def _collect_tentatives(model: dict) -> list[dict]:
    items = []
    for r in model.get("rooms") or []:
        if r.get("kind") == "external":
            continue
        for field, label in [("area_target", "目标面积"), ("cleanliness", "洁净/环境要求")]:
            v = r.get(field)
            if isinstance(v, dict) and v.get("status") in ("tentative", "pending"):
                org = v.get("origin") or r.get("origin") or "engineer_derived"
                items.append({
                    "object": f"{r['id']} {r.get('name','')}",
                    "item": label,
                    "origin": ORIGIN_LABELS.get(org, org),
                    "current": f"{v.get('value')} {v.get('unit','')}".strip() if v.get("value") is not None else "待确认",
                    "note": v.get("note") or v.get("source") or "",
                })
    for e in model.get("equipment") or []:
        if e.get("model_status") in ("placeholder", "pending"):
            sv = (e.get("size_target") or {}).get("value")
            sz = f"{sv.get('w')}×{sv.get('d')}×{sv.get('h')} mm" if isinstance(sv, dict) else "待提供设备资料"
            items.append({
                "object": f"{e['id']} {e.get('name','')}（{e.get('room')}）",
                "item": "设备型号与外形占位",
                "origin": ORIGIN_LABELS.get(e.get("origin", "engineer_derived"), "我方推算完善"),
                "current": sz,
                "note": (e.get("size_target") or {}).get("note") or e.get("source") or "按同类设备基准包络占位",
            })
    return items


def build_pack_docs(
    model: dict,
    model_sha: str,
    gate_rec: dict | None,
    calc_data: dict | None = None,
    banner_override: str | None = None,
) -> dict[str, str]:
    proj = model.get("project") or {}
    dp = model.get("domain_profile") or {}
    passed = bool(gate_rec and gate_rec.get("status") == "PASS")
    if passed:
        banner = f"方案设计·供客户确认（建设档位 {proj.get('tier','L2')} · 不作施工详图用）"
    elif banner_override:
        banner = banner_override
    else:
        banner = "【内部讨论稿 · 未通过正式准入 · 请勿作为客户确认包外发】"
    axis_areas = ((gate_rec or {}).get("measurements",{}).get("readback") or {}).get("axis_area_m2",{})
    area_actual = (((gate_rec or {}).get("measurements") or {}).get("readback") or {}).get("area_actual_m2") or {}
    calc_min = (calc_data or {}).get("room_min_areas") or {}
    review_items = (gate_rec or {}).get("review_items") or []
    open_issues = (gate_rec or {}).get("open_issues") or [
        it for it in (model.get("issues") or []) if it.get("status") != "closed"
    ]
    out_of_scope = (gate_rec or {}).get("out_of_scope") or proj.get("out_of_scope") or []

    ledger = model.get("input_ledger") or []
    client_given = [x for x in ledger if x.get("origin") == "client_specified"]
    eng_derived = [x for x in ledger if x.get("origin") == "engineer_derived"]
    client_tbd = [x for x in ledger if x.get("origin") == "client_tbd"]
    site_assumed = [x for x in ledger if x.get("origin") == "site_assumed"]

    # 同时汇总房间级“我方主动增补/纠偏”项
    derived_rooms = [
        r for r in (model.get("rooms") or [])
        if r.get("kind") != "external" and r.get("origin") == "engineer_derived"
    ]

    # ---------- 01 工艺方案与专业完善说明 ----------
    s1 = [
        f"# 工艺方案与专业完善说明：{proj.get('name', '')}",
        "",
        f"> **文档状态**：{banner}  ",
        f"> **版本号**：`{proj.get('revision', 'A')}` ｜ **生成日期**：{now_iso()[:10]} ｜ **模型校验码**：`{model_sha[:12]}`",
        "",
        "## 一、行业定位、建设档位与阶段边界",
        "",
        f"- **所属行业领域**：{dp.get('industry', '详见项目范围')}",
        f"- **锚定建设档位**：`{proj.get('tier', 'L2')}`（兼顾法规合规底线与高得房率，杜绝盲目堆料过度设计）",
        f"- **参考监管与标准框架**：{'；'.join(dp.get('regulatory_bodies') or ['详见依据登记表'])}",
        f"- **机电与污染控制策略**：{dp.get('mep_strategy', '-')}",
        "- **客户签认后下一阶段（深化设计）开展事项**：" + ("；".join(out_of_scope) if out_of_scope else "逐房间负荷精算、管网综合与施工详图") + "。",
        "",
        "## 二、贵方原始需求与我方专业完善对照说明",
        "",
        "### 2.1 贵方已明确提供的设计输入（设计基准）",
        "",
        "| 编号 | 事项类别 | 贵方给定内容 | 对应资料出处 |",
        "|---|---|---|---|",
    ]
    if client_given:
        for x in client_given:
            s1.append(f"| `{x.get('id')}` | {x.get('category','')} | {x.get('content','')} | `{x.get('source','')}` |")
    else:
        s1.append("| - | 基础边界 | 详见原始底图与需求任务书 | `inputs/` |")

    s1 += [
        "",
        "### 2.2 基于贵方目标，我方为您专业推算与补充完善的内容",
        "",
        "| 编号/空间 | 补充或定量纠偏内容 | 工艺、规范与定量测算依据 |",
        "|---|---|---|",
    ]
    has_derived = False
    for x in eng_derived:
        has_derived = True
        s1.append(f"| `{x.get('id')}` | {x.get('content','')} | {x.get('basis_or_impact','')} |")
    for r in derived_rooms:
        has_derived = True
        at = (r.get("area_target") or {}).get("value")
        reason = r.get("origin_note") or (r.get("area_target") or {}).get("note") or r.get("function", "")
        s1.append(f"| `{r['id']}` {r.get('name','')} | 配置面积 `{at} m²`（{r.get('function','')}） | {reason} |")
    if not has_derived:
        s1.append("| - | 详见下表各工序与测算配置 | - |")

    s1 += [
        "",
        "## 三、全链条单元工序与空间承接（主工艺 + 质控 + 辅房 + 三废 + 机电支撑）",
        "",
        "| 工序编号 | 类别 | 工序名称 | 承接房间或集约方案 | 控制说明 |",
        "|---|---|---|---|---|",
    ]
    for ps in model.get("process_steps") or []:
        if ps.get("rooms"):
            loc = ", ".join(ps["rooms"])
        elif ps.get("compact_integrated"):
            ci = ps["compact_integrated"]
            loc = f"集约于 {','.join(ci.get('host_rooms',[]))}（{ci.get('note','')}）"
        else:
            loc = f"外部依托：{ps.get('external_facility','-')}"
        s1.append(f"| `{ps.get('id')}` | `{ps.get('kind')}` | {ps.get('name','')} | `{loc}` | {ps.get('note','')} |")

    if calc_data:
        hv = calc_data.get("hvac_allowance") or {}
        sb = calc_data.get("site_balance") or {}
        s1 += [
            "",
            "## 四、方案级工程定量测算摘要",
            "",
            f"- **净化/受控总估算风量**：`{hv.get('total_airflow_m3h', 0)} m³/h` → 建议独立空调机房参考 `{hv.get('recommended_ahu_plant_m2', 0)} m²`、竖向风井 `{hv.get('recommended_shaft_area_m2', 0)} m²`。",
            f"- **场地总面积平衡**：功能与机房最小净面积合计 `{sb.get('functional_and_mep_min_net_m2')} m²`，乘公摊系数 `{sb.get('corridor_grossing_factor')}` 后预计需建筑面积 `{sb.get('estimated_total_floor_needed_m2')} m²`（场地可用 `{sb.get('available_floor_area_m2')} m²`，余量 `{sb.get('margin_m2')} m²`）。",
        ]
        if calc_data.get("throughput"):
            s1 += [
                "",
                "| 通量测算项 | 所在房间 | 日需求规模 | 单批容量 / 周期(h) | **测算配置台数** |",
                "|---|---|---|---|---:|",
            ]
            for t in calc_data["throughput"]:
                s1.append(
                    f"| {t['name']} | `{t['room']}` | {t['daily_demand']} {t['demand_unit']} | "
                    f"{t['batch_capacity']} / {t['cycle_hours']}h | **{t['required_units']} 台** |"
                )

    s1 += [
        "",
        "## 五、人员与物品流线组织",
        "",
        "| 路线编号 | 类别 | 适用对象/状态 | 路径走向 | 业务场景说明 |",
        "|---|---|---|---|---|",
    ]
    for rt in model.get("routes") or []:
        who = ",".join(rt.get("roles") or [])
        if rt.get("item_state"):
            who += f"（{rt['item_state']}）"
        s1.append(
            f"| `{rt.get('id')}` | `{rt.get('category')}` | {who} | "
            f"{' → '.join(rt.get('nodes') or [])} | {rt.get('scenario','')} |"
        )

    decisions = [d for d in (model.get("decisions") or []) if d.get("status") != "superseded"]
    if decisions:
        s1 += [
            "",
            "## 六、关键工程权衡与方案比选",
            "",
            "| 编号 | 议题 | 比较选项 | 本版推荐选择 | 选择理由与代价影响 |",
            "|---|---|---|---|---|",
        ]
        for d in decisions:
            opts = "；".join(d.get("options") or []) if isinstance(d.get("options"), list) else str(d.get("options", ""))
            s1.append(
                f"| `{d.get('id')}` | {d.get('topic','')} | {opts} | {d.get('chosen','')} | "
                f"{d.get('reason','')}（影响：{d.get('impact','-')}） |"
            )

    # ---------- 02 房间功能与面积对照表 ----------
    s2 = [
        f"# 房间功能与三栏面积对照表：{proj.get('name', '')}（版本 {proj.get('revision', 'A')}）",
        "",
        f"> **文档状态**：{banner}  ",
        "> 说明：并列展示 **工程测算最小包络面积**、**本版设计目标面积**、**CAD 图面回读实测净面积** 及 **需求来源归属**。",
        "",
        "| 房号 | 房间名称 | 阶段 | 来源归属 | 测算最小(m²) | 原需 / 设计目标(m²) | 轴线面积 / 图面实测净面积(m²) | 洁净/环境 | 压差梯度示意 |",
        "|---|---|---|---|---:|---:|---:|---|---|",
    ]
    for r in model.get("rooms") or []:
        if r.get("kind") == "external":
            continue
        rid = r["id"]
        cmin = (calc_min.get(rid) or {}).get("min_area_m2")
        tv = (r.get("area_target") or {}).get("value")
        act = f"{axis_areas.get(rid, '待测')} / {(area_actual.get(rid) or {}).get('value', '待测')}"
        cl = (r.get("cleanliness") or {}).get("value") or "-"
        pr = r.get("pressure_regime")
        pr_s = f"{pr:+d} Pa档" if isinstance(pr, int) else "-"
        org_lbl = ORIGIN_LABELS.get(r.get("origin", "client_specified"), "贵方提供/常规配置")
        s2.append(
            f"| `{rid}` | {r.get('name','')} | "
            f"{'本期' if r.get('phase') == 'current' else '预留'} | {org_lbl} | "
            f"{cmin if cmin is not None else '-'} | "
            f"{r.get('requested_area_m2','未给定')} / {tv if tv is not None else '待定'} | {act if act is not None else '未回读'} | "
            f"{cl} | {pr_s} |"
        )

    # ---------- 03 待客户确认事项与现场核实签认单 ----------
    tentatives = _collect_tentatives(model)
    s3 = [
        f"# 待客户确认事项与现场条件核实签认单：{proj.get('name', '')}（版本 {proj.get('revision', 'A')}）",
        "",
        f"> **文档状态**：{banner}",
        "",
        "## 一、待贵方拍板确认的业务方向（前期未明确，本版已按我方推算基准先行绘入）",
        "",
        "| 序号 | 编号 | 涉及空间/系统 | 我方当前代拟基准与推荐做法 | 若前提改变对方案的影响 | 贵方确认意见（同意 / 调整说明） |",
        "|---:|---|---|---|---|---|",
    ]
    idx = 1
    for x in client_tbd:
        s3.append(f"| {idx} | `{x.get('id')}` | {x.get('category','')} | {x.get('content','')} | {x.get('basis_or_impact','')} |  |")
        idx += 1
    for it in open_issues:
        objs = ", ".join(it.get("objects") or [])
        s3.append(
            f"| {idx} | `{it.get('id')}` | `{objs}` | {it.get('title','')}（当前处理：{it.get('handling','')}） | "
            f"需确认：{it.get('close_condition','')} |  |"
        )
        idx += 1
    if idx == 1:
        s3.append("| 1 | - | - | （业务方向均已明确） | - |  |")

    s3 += [
        "",
        "## 二、进入深化前需物业/现场配合核实的工程硬条件（现场待核前提）",
        "",
        "| 序号 | 编号/来源 | 核实项与本版暂定设计前提 | 现场实测不符时的调整预案 | 物业/现场复核结果填写 |",
        "|---:|---|---|---|---|",
    ]
    s_idx = 1
    for x in site_assumed:
        s3.append(f"| {s_idx} | `{x.get('id')}` | {x.get('content','')} | {x.get('basis_or_impact','')} |  |")
        s_idx += 1
    for rv in review_items:
        s3.append(f"| {s_idx} | `{rv.get('source')}` | `{rv.get('object')}`：{rv.get('message','')} | 按现场及深化专业复核调整 |  |")
        s_idx += 1
    if s_idx == 1:
        s3.append("| 1 | - | （现场条件均已核实） | - |  |")

    s3 += [
        "",
        "## 三、本版方案暂定工程参数一览（含来源归属）",
        "",
        "| 涉及对象 | 参数项 | 来源归属 | 当前取值 | 测算或暂定依据 |",
        "|---|---|---|---|---|",
    ]
    if tentatives:
        for t in tentatives:
            s3.append(f"| {t['object']} | {t['item']} | {t['origin']} | {t['current']} | {t['note']} |")
    else:
        s3.append("| - | - | - | （无暂定项） | - |")

    s3 += [
        "",
        "## 四、客户确认签署栏",
        "",
        "- [ ] **同意本版平面分区、我方补充完善空间及代拟基准，进入下一阶段深化设计**",
        "- [ ] **原则同意，按上表勾选意见局部调整后进入深化设计**",
        "- [ ] **需调整业务产能规模或总体分区后再审**",
        "",
        "| 项目 | 内容 |",
        "|---|---|",
        f"| 对应图纸与模型版本 | 版本 `{proj.get('revision', 'A')}`（档位 `{proj.get('tier','L2')}`，模型指纹 `{model_sha[:16]}…`） |",
        "| 客户确认人（签字/盖章） |  |",
        "| 确认日期 |  |",
        "",
    ]

    return {
        "01_工艺方案与专业完善说明.md": "\n".join(s1) + "\n",
        "02_房间功能与面积对照表.md": "\n".join(s2) + "\n",
        "03_待客户确认与现场核实签认单.md": "\n".join(s3) + "\n",
    }


def _md_to_docx(md_text: str, out_path: Path) -> None:
    from docx import Document

    doc = Document()
    lines = md_text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].rstrip()
        if not line:
            i += 1
            continue
        if line.startswith("# "):
            doc.add_heading(line[2:].strip(), level=1)
        elif line.startswith("## "):
            doc.add_heading(line[3:].strip(), level=2)
        elif line.startswith("### "):
            doc.add_heading(line[4:].strip(), level=3)
        elif line.startswith("> "):
            doc.add_paragraph(line[2:].strip())
        elif line.startswith("|") and i + 1 < len(lines) and lines[i + 1].lstrip().startswith("|---"):
            header = [c.strip() for c in line.strip("|").split("|")]
            i += 2
            rows = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            tbl = doc.add_table(rows=1 + len(rows), cols=len(header))
            tbl.style = "Table Grid"
            for c_idx, h in enumerate(header):
                tbl.cell(0, c_idx).text = h.replace("`", "").replace("**", "")
            for r_idx, r in enumerate(rows, start=1):
                for c_idx in range(min(len(header), len(r))):
                    tbl.cell(r_idx, c_idx).text = r[c_idx].replace("`", "").replace("**", "")
            continue
        elif line.startswith("- "):
            doc.add_paragraph(line[2:].strip().replace("`", "").replace("**", ""), style="List Bullet")
        else:
            doc.add_paragraph(line.replace("`", "").replace("**", ""))
        i += 1
    doc.save(str(out_path))


def export_pack(
    model_path: str | Path,
    out_dir: str | Path,
    gate_receipt_path: str | Path | None = None,
    pdf_path: str | Path | None = None,
    calc_path: str | Path | None = None,
    with_docx: bool = False,
    banner_override: str | None = None,
    dwg_path: str | Path | None = None,
) -> dict:
    gate_rec = load_json(gate_receipt_path) if gate_receipt_path and Path(gate_receipt_path).is_file() else {}
    test = gate_rec.get("test_mode") is True
    approved = gate_rec.get("approved_artifacts",{})
    paths = {**gate_rec.get("artifact_paths",{}), "model":model_path, "pdf":pdf_path,"calc":calc_path}
    failure = {"ready_for_client":False,"test_mode":test,"not_for_release":True,
               "pack_type":"internal_discussion_draft","files":[],"pdf":None}
    if gate_receipt_path and gate_rec.get("status") != "PASS":
        return {**failure,"reason":"GATE_NOT_PASSED"}
    if gate_rec:
        from edcad_common import runtime_identity
        if gate_rec.get("source_sha256")!=runtime_identity()["source_sha256"]:
            return {**failure,"reason":"GATE_SOURCE_STALE"}
        sizing_input=gate_rec.get("sizing_input_path")
        if sizing_input and (not Path(sizing_input).is_file() or canonical_hash(load_json(sizing_input))!=gate_rec.get("sizing_input_sha256")):
            return {**failure,"reason":"SIZING_INPUT_STALE"}
        report=gate_rec.get("review_report_path")
        if report and (not Path(report).is_file() or file_sha256(report)!=gate_rec.get("review_report_sha256")):
            return {**failure,"reason":"REVIEW_REPORT_STALE"}
        for key in ("model","calc","dwg","dxf","pdf"):
            path = Path(paths[key]) if paths.get(key) else None
            if not path or not path.is_file() or file_sha256(path)!=approved.get(key+"_sha256") or not valid_artifact(key,path,test):
                return {**failure,"reason":"ARTIFACT_MISSING_OR_CHANGED","object":key}
        if gate_rec.get("receipt_type") != "gate" or (not test and gate_rec.get("not_for_release") is not False):
            return {**failure,"reason":"GATE_NOT_RELEASABLE"}
    target=Path(out_dir)
    if target.exists() and any(target.iterdir()):
        return {**failure,"reason":"TARGET_VERSION_EXISTS"}
    target.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(prefix=".edcad-", dir=target.parent) as tmp:
        stage = Path(tmp)/"pack"
        stage.mkdir()
        model = load_json(model_path)
        m_sha = canonical_hash(model)
        calc_data = load_json(calc_path) if calc_path else None
        manifest = _assemble(
            stage,
            model,
            m_sha,
            gate_rec,
            calc_data,
            pdf_path,
            with_docx,
            banner_override=banner_override,
            dwg_path=dwg_path,
        )
        if gate_rec:
            for key in ("model","calc","dwg","dxf","pdf"):
                if file_sha256(paths[key]) != approved[key+"_sha256"]:
                    return {**failure,"reason":"ARTIFACT_CHANGED_DURING_EXPORT","object":key}
            if manifest["pdf"]["sha256"] != approved["pdf_sha256"]:
                return {**failure,"reason":"COPIED_PDF_CHANGED"}
        if target.is_dir():
            target.rmdir()
        stage.rename(target)
    return manifest


def _assemble(
    out_p,
    model,
    m_sha,
    effective_gate,
    calc_data,
    pdf_path,
    with_docx,
    banner_override=None,
    dwg_path=None,
):
    test = effective_gate.get("test_mode") is True
    if test:
        effective_gate = {**effective_gate,"status":"TEST_ONLY","stage_banner":"内部测试夹具·不得对外发布"}
    docs = build_pack_docs(
        model,
        m_sha,
        effective_gate,
        calc_data=calc_data,
        banner_override=banner_override,
    )

    generated = []
    for fname, content in docs.items():
        fp = out_p / fname
        fp.write_text(content, encoding="utf-8")
        generated.append(fname)
        if with_docx:
            docx_name = fname[:-3] + ".docx"
            _md_to_docx(content, out_p / docx_name)
            generated.append(docx_name)

    copied_pdf = None
    if pdf_path and Path(pdf_path).is_file():
        dst = out_p / Path(pdf_path).name
        shutil.copy2(pdf_path, dst)
        copied_pdf = {"file": dst.name, "sha256": file_sha256(dst)}
        generated.append(dst.name)

    if effective_gate.get("conversion",{}).get("test_mode") is False and effective_gate.get("artifact_paths",{}).get("dwg"):
        src = Path(effective_gate["artifact_paths"]["dwg"])
        dst = out_p / src.name
        shutil.copy2(src,dst)
        generated.append(dst.name)
    elif dwg_path and Path(dwg_path).is_file():
        src = Path(dwg_path)
        dst = out_p / src.name
        if dst.name not in generated:
            shutil.copy2(src, dst)
            generated.append(dst.name)
    passed = bool(effective_gate and effective_gate.get("status") == "PASS")
    if passed:
        pack_type = "client_confirm_pack"
    elif banner_override:
        pack_type = "confirm_draft"
    else:
        pack_type = "internal_discussion_draft"
    manifest = {
        "pack_type": pack_type,
        "tool_version": TOOL_VERSION,
        "created_at": now_iso(),
        "ready_for_client": passed,
        "test_mode": test, "not_for_release": not passed,
        "stale_warning": None,
        "model_sha256": m_sha,
        "calc_sha256": canonical_hash(calc_data) if calc_data else None,
        "revision": (model.get("project") or {}).get("revision"),
        "tier": (model.get("project") or {}).get("tier", "L2"),
        "gate_status": effective_gate.get("status") if effective_gate else "NO_VALID_GATE_RECEIPT",
        "pdf": copied_pdf,
        "files": generated,
    }
    dump_json(manifest, out_p / "pack_manifest.json")
    return manifest


def main(argv=None):
    ap = argparse.ArgumentParser(description="导出方案设计客户确认包")
    ap.add_argument("model")
    ap.add_argument("--calc", help="方案级工程定量测算结果 01_sizing_calc.json")
    ap.add_argument("--gate-receipt")
    ap.add_argument("--pdf")
    ap.add_argument("--dwg", help="可选：将原生 DWG 同步复制进确认包")
    ap.add_argument("--banner", help="可选：自定义未过正式闸门时的文档状态横幅")
    ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--docx", action="store_true", help="同时生成 Word (.docx) 文件")
    a = ap.parse_args(argv)

    manifest = export_pack(
        a.model,
        a.out,
        a.gate_receipt,
        a.pdf,
        calc_path=a.calc,
        with_docx=a.docx,
        banner_override=a.banner,
        dwg_path=a.dwg,
    )
    if manifest.get("reason"):
        import json
        print(json.dumps(manifest, ensure_ascii=False))
        return 2
    if manifest["ready_for_client"]:
        tag = "客户确认包（已通过准入）"
    elif a.banner:
        tag = a.banner
    else:
        tag = "内部讨论稿（未通过准入）"
    print(f"[export_client_pack] {tag} -> {a.out}（共 {len(manifest['files'])} 个文件）")
    if a.banner:
        return 0
    return 0 if manifest["ready_for_client"] or not a.gate_receipt and not manifest.get("reason") else 2


if __name__ == "__main__":
    sys.exit(main())
