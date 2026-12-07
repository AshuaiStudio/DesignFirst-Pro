"""准入闸口判定：gate.py。仅依赖标准库。

检查项：
  G01 必需回执齐全且与当前 model.json / DXF 指纹一致（非 STALE）
  G02 各规则按准入矩阵（block / allow_review）判定
  G03 文件格式与转换回执绑定源 DXF 和最终 DWG
  G04 人工签核（G1/G2）齐全，且与当前 model_sha256 及交付文件 sha256 绑定
  G05 模型中无阻断本闸口的未关闭问题（issues.blocks_gates）

用法：
  python gate.py model.json --files out/a.dwg out/a.dxf out/a.pdf --print-hashes
  python gate.py model.json --gate design_confirm --receipts qa/validate.json qa/readback.json \
      --files out/a.dwg out/a.dxf out/a.pdf --signoff signoff.json -o qa/gate.json
退出码：0 = PASS；2 = BLOCKED；3 = 参数或输入读取错误
"""
from __future__ import annotations

import argparse
from datetime import datetime
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from edcad_common import (  # noqa: E402
    TOOL_VERSION, canonical_hash, dump_json, file_sha256, load_json, now_iso,
)

SKILL_ROOT = Path(__file__).resolve().parent.parent


def _resolve_gate_def(gate_arg: str) -> dict:
    p = Path(gate_arg)
    if p.is_file():
        return load_json(p)
    cand = SKILL_ROOT / "gates" / f"{gate_arg}.json"
    if cand.is_file():
        return load_json(cand)
    raise FileNotFoundError(f"未找到准入定义：{gate_arg}（已查找 {cand}）")


def _classify_files(file_paths: list[str]) -> dict[str, dict]:
    by_ext: dict[str, dict] = {}
    for fp in file_paths or []:
        p = Path(fp)
        ext = p.suffix.lower().lstrip(".")
        if not p.is_file():
            by_ext[ext or fp] = {"path": str(p.resolve()), "exists": False}
            continue
        st = p.stat()
        by_ext[ext] = {
            "path": str(p.resolve()),
            "exists": True,
            "size": st.st_size,
            "mtime": round(st.st_mtime, 3),
            "sha256": file_sha256(p),
        }
    return by_ext


def valid_artifact(kind, path, test_mode=False):
    if kind in ("model","calc"):
        try:
            return isinstance(load_json(path),dict)
        except (ValueError,UnicodeError):
            return False
    with Path(path).open("rb") as stream:
        head = stream.read(256)
    if kind == "dwg":
        if test_mode and head.startswith(b"AC1032_EDCAD_V32:"):
            return True
        return (head[:6] in (b"AC1009",b"AC1012",b"AC1014",b"AC1015",b"AC1018",b"AC1021",b"AC1024",b"AC1027",b"AC1032")
                and not head.startswith(b"AC1032_EDCAD") and path.stat().st_size > 1024)
    if kind == "pdf":
        return head.startswith(b"%PDF-")
    return head.startswith(b"AutoCAD Binary DXF") or b"SECTION" in head


def evaluate_gate(
    model: dict,
    model_sha: str,
    model_path: str,
    gate_def: dict,
    receipts: list[dict],
    files_info: dict[str, dict],
    signoff_data: dict | None,
    mtime_tol_sec: float = 0.5, *, calc_path=None, conversion_path=None, test_mode=False, review_report=None,
) -> dict:
    gate_name = gate_def["gate"]
    blockers: list[dict] = []
    review_items: list[dict] = []
    checks: dict[str, dict] = {}

    def block(code: str, obj: str, msg: str, evidence=None):
        blockers.append({"code": code, "object": obj, "message": msg, "evidence": evidence})

    from edcad_common import runtime_identity
    identity = runtime_identity()
    for receipt in receipts:
        if receipt.get("source_sha256") != identity["source_sha256"]:
            block("G01", receipt.get("receipt_type"), "STALE 工具源码指纹已变，须重跑下游回执")
    sizing_input_path = None
    sizing_input_hash = None
    closures = []
    for issue in model.get("issues",[]):
        if issue.get("status")=="closed":
            evidence = issue.get("closure_evidence") or (issue.get("closure") or {}).get("evidence")
            if not evidence:
                block("G01", issue["id"], "已关闭问题缺少关闭依据")
            closures.append({"id":issue["id"],"evidence":evidence})
    if review_report and not Path(review_report).is_file():
        block("G01","review_report","独立审查文件缺失")
    # ---------- G03 交付文件与转换回执 ----------
    req_files = gate_def.get("required_files") or []
    file_errs = []
    for ext in req_files:
        info = files_info.get(ext)
        if not info or not info.get("exists"):
            file_errs.append(f"缺少必需交付文件 .{ext}")
            block("G03", f"file:{ext}", f"缺少必需交付文件 .{ext}")
        elif info.get("size", 0) <= 0:
            file_errs.append(f"交付文件 .{ext} 为空（0 字节）")
            block("G03", f"file:{ext}", f"交付文件 .{ext} 为空（0 字节）")

    dwg_i, dxf_i, pdf_i = files_info.get("dwg"), files_info.get("dxf"), files_info.get("pdf")
    artifacts = {"model": Path(model_path)} if model_path else {}
    for ext in ("dwg","dxf","pdf"):
        if files_info.get(ext,{}).get("exists"):
            artifacts[ext] = Path(files_info[ext]["path"])
    if calc_path:
        artifacts["calc"] = Path(calc_path)
    def invalid(key, msg):
        file_errs.append(msg)
        block("G03",key,msg)
    for key in ("model","calc","dwg","dxf","pdf"):
        if key not in artifacts or not artifacts[key].is_file():
            invalid(key,"ARTIFACT_MISSING " + key)
        elif not valid_artifact(key,artifacts[key],test_mode):
            invalid(key,"ARTIFACT_FORMAT " + key)
    conversion = {}
    if "dwg" in artifacts:
        cp = Path(conversion_path) if conversion_path else artifacts["dwg"].with_suffix(".conversion.json")
        if cp.is_file():
            try:
                conversion = load_json(cp)
                datetime.fromisoformat(conversion["created_at"])
            except (ValueError, KeyError, TypeError):
                conversion = {}
        if (not conversion or conversion.get("receipt_type") != "cad_conversion" or
            not conversion.get("converter") or conversion.get("dwg_sha256") != dwg_i["sha256"] or
            conversion.get("dxf_sha256") != (dxf_i or {}).get("sha256") or
            (not test_mode and (conversion.get("test_mode") is not False or conversion.get("not_for_release") is not False or conversion.get("converter")=="fixture"))):
            invalid("conversion","CONVERSION_MISSING_OR_STALE")
    checks["G03_files"] = {"status": "FAIL" if file_errs else "PASS", "errors": file_errs}

    # ---------- G01 回执齐全与指纹绑定 ----------
    rec_by_type: dict[str, dict] = {}
    for r in receipts:
        rt = r.get("receipt_type")
        if rt:
            rec_by_type[rt] = r

    rec_errs = []
    for rt in gate_def.get("required_receipts") or []:
        r = rec_by_type.get(rt)
        if not r:
            msg = f"缺少必需回执：{rt}"
            rec_errs.append(msg)
            block("G01", rt, msg)
            continue
        inp = r.get("inputs") or {}
        if inp.get("model_sha256") != model_sha:
            msg = (f"回执 {rt} 已过期（STALE）：回执 model_sha256={str(inp.get('model_sha256'))[:12]}… "
                   f"≠ 当前模型 {model_sha[:12]}…")
            rec_errs.append(msg)
            block("G01", rt, msg)
        if rt == "readback_dxf" and dxf_i and dxf_i.get("exists"):
            if inp.get("dxf_sha256") != dxf_i["sha256"]:
                msg = (f"回执 readback_dxf 已过期（STALE）：回执 dxf_sha256={str(inp.get('dxf_sha256'))[:12]}… "
                       f"≠ 当前 DXF {dxf_i['sha256'][:12]}…")
                rec_errs.append(msg)
                block("G01", rt, msg)
    calc = artifacts.get("calc")
    if calc and calc.is_file() and valid_artifact("calc",calc,test_mode):
        checked = (rec_by_type.get("validate_model") or {}).get("inputs",{})
        calculation = load_json(calc)
        if calculation.get("source_sha256")!=identity["source_sha256"]:
            block("G01","calc","STALE 测算工具源码已变")
        sizing_input_path = checked.get("sizing_input_path")
        if sizing_input_path:
            if Path(sizing_input_path).is_file():
                sizing_input_hash = canonical_hash(load_json(sizing_input_path))
            if sizing_input_hash!=calculation.get("input_sha256"):
                block("G01","sizing_input","STALE 原始测算输入已变或缺失")
        calc_digest = canonical_hash(calculation)
        if checked.get("calc_sha256") != calc_digest or rec_by_type.get("readback_dxf",{}).get("inputs",{}).get("calc_sha256") != calc_digest:
            rec_errs.append("CALC_HASH_MISMATCH")
            block("G01","calc","CALC_HASH_MISMATCH")
        if checked.get("calc_file_sha256") and checked["calc_file_sha256"] != file_sha256(calc):
            rec_errs.append("CALC_FILE_HASH_MISMATCH")
            block("G01","calc","CALC_FILE_HASH_MISMATCH")
    rb_inputs = rec_by_type.get("readback_dxf",{}).get("inputs",{})
    if pdf_i and rb_inputs.get("pdf_sha256") != pdf_i.get("sha256"):
        rec_errs.append("PDF_READBACK_STALE")
        block("G01","pdf","PDF_READBACK_STALE")
    if artifacts.get("model") and artifacts["model"].is_file() and valid_artifact("model",artifacts["model"],test_mode) and canonical_hash(load_json(artifacts["model"])) != model_sha:
        rec_errs.append("MODEL_FILE_STALE")
        block("G01","model","MODEL_FILE_STALE")
    checks["G01_receipts"] = {"status": "FAIL" if rec_errs else "PASS", "errors": rec_errs}

    # ---------- G02 规则策略判定 ----------
    merged_rules: dict[str, dict] = {}
    merged_findings: list[dict] = []
    for rt in gate_def.get("required_receipts") or []:
        r = rec_by_type.get(rt)
        if not r:
            continue
        for rid, rinfo in (r.get("rules") or {}).items():
            merged_rules[rid] = rinfo
        for f in r.get("findings") or []:
            merged_findings.append(f)

    rule_errs = []
    rule_decisions = {}
    for rid, policy in (gate_def.get("rules") or {}).items():
        rinfo = merged_rules.get(rid)
        if not rinfo:
            msg = f"规则 {rid} 未在回执中找到（未执行）"
            rule_errs.append(msg)
            block("G02", rid, msg)
            rule_decisions[rid] = {"policy": policy, "rule_status": "NOT_RUN", "gate_effect": "BLOCK"}
            continue
        st = rinfo.get("status", "NOT_RUN")
        if policy == "block":
            allowed = {"PASS", "NOT_APPLICABLE"}
        elif policy == "allow_review":
            allowed = {"PASS", "NOT_APPLICABLE", "REVIEW_REQUIRED"}
        else:
            allowed = {"PASS", "NOT_APPLICABLE"}

        if st not in allowed:
            msg = f"规则 {rid}（{rinfo.get('title','')}）状态为 {st}，违反策略 {policy}"
            rule_errs.append(msg)
            block("G02", rid, msg, rinfo)
            rule_decisions[rid] = {"policy": policy, "rule_status": st, "gate_effect": "BLOCK"}
        elif st == "REVIEW_REQUIRED":
            rule_decisions[rid] = {"policy": policy, "rule_status": st, "gate_effect": "ALLOW_WITH_CONFIRM"}
            for f in merged_findings:
                if f.get("rule") == rid and f.get("status") == "REVIEW_REQUIRED":
                    review_items.append({
                        "source": rid,
                        "object": f.get("object"),
                        "message": f.get("message"),
                        "evidence": f.get("evidence"),
                    })
        else:
            rule_decisions[rid] = {"policy": policy, "rule_status": st, "gate_effect": "PASS"}
    checks["G02_rules"] = {
        "status": "FAIL" if rule_errs else ("REVIEW_REQUIRED" if review_items else "PASS"),
        "decisions": rule_decisions,
        "errors": rule_errs,
    }

    # ---------- G04 人工闸口签核 ----------
    sign_errs = []
    sign_map: dict[str, dict] = {}
    if signoff_data and isinstance(signoff_data.get("signoffs"), list):
        for s in signoff_data["signoffs"]:
            if isinstance(s, dict) and s.get("gate_point"):
                sign_map[s["gate_point"]] = s

    for gp in gate_def.get("required_signoffs") or []:
        s = sign_map.get(gp)
        if not s:
            msg = f"缺少人工闸口签核：{gp}"
            sign_errs.append(msg)
            block("G04", gp, msg)
            continue
        if s.get("decision") != "approved" or not (s.get("name") or "").strip():
            msg = f"人工闸口 {gp} 未批准或缺少签核人姓名（decision={s.get('decision')!r}）"
            sign_errs.append(msg)
            block("G04", gp, msg)
            continue
        if s.get("model_sha256") != model_sha:
            msg = (f"人工闸口 {gp} 绑定的 model_sha256={str(s.get('model_sha256'))[:12]}… "
                   f"与当前模型 {model_sha[:12]}… 不一致（模型修改后须重签）")
            sign_errs.append(msg)
            block("G04", gp, msg)
        if gp == "G2":
            sfiles = s.get("files") or {}
            for ext in gate_def.get("g2_must_bind_files") or []:
                finfo = files_info.get(ext)
                if finfo and finfo.get("exists"):
                    if sfiles.get(ext) != finfo["sha256"]:
                        msg = (f"人工闸口 G2 绑定的 .{ext} 指纹（{str(sfiles.get(ext))[:12]}…）"
                               f"与当前文件（{finfo['sha256'][:12]}…）不一致")
                        sign_errs.append(msg)
                        block("G04", f"G2:{ext}", msg)
    checks["G04_signoffs"] = {"status": "FAIL" if sign_errs else "PASS", "errors": sign_errs}

    # ---------- G05 问题单阻断与待确认收集 ----------
    iss_errs = []
    open_issues = []
    for it in model.get("issues") or []:
        if not isinstance(it, dict):
            continue
        st = it.get("status")
        if st == "closed":
            continue
        blocks = it.get("blocks_gates") or []
        if gate_name in blocks:
            msg = f"问题 {it.get('id')}（{it.get('title','')}）状态为 {st}，标记阻断 {gate_name}"
            iss_errs.append(msg)
            block("G05", it.get("id", "ISSUE"), msg)
        else:
            open_issues.append({
                "id": it.get("id"),
                "type": it.get("type"),
                "title": it.get("title"),
                "objects": it.get("objects", []),
                "handling": it.get("handling", ""),
                "close_condition": it.get("close_condition", ""),
                "status": st,
            })
    checks["G05_issues"] = {"status": "FAIL" if iss_errs else "PASS", "errors": iss_errs}

    gate_status = "BLOCKED" if blockers else "PASS"
    stage_banner = (
        f"{gate_def.get('label', gate_name)}·不作施工用"
        if gate_status == "PASS"
        else "内部讨论稿（未通过准入，不得作为正式确认包外发）"
    )
    rb = rec_by_type.get("readback_dxf") or {}
    val = rec_by_type.get("validate_model") or {}
    return {
        **identity,
        "review_report_sha256":file_sha256(review_report) if review_report and Path(review_report).is_file() else None,
        "sizing_input_path":sizing_input_path, "sizing_input_sha256":sizing_input_hash,
        "closed_issues":closures,
        "review_report_path":str(Path(review_report).resolve()) if review_report else None,
        "receipt_type": "gate",
        "test_mode": test_mode, "not_for_release": test_mode or gate_status != "PASS",
        "approved_artifacts": {k+"_sha256":file_sha256(p) for k,p in artifacts.items()} if not blockers else {},
        "artifact_paths": {k:str(p.resolve()) for k,p in artifacts.items()},
        "conversion": conversion,
        "tool_version": TOOL_VERSION,
        "created_at": now_iso(),
        "gate": gate_name,
        "gate_label": gate_def.get("label", gate_name),
        "status": gate_status,
        "stage_banner": "测试夹具·不得对外发布" if test_mode else stage_banner,
        "inputs": {
            "model_file": model_path,
            "model_sha256": model_sha,
            "model_revision": (model.get("project") or {}).get("revision"),
            "files": files_info,
        },
        "checks": checks,
        "blockers": blockers,
        "review_items": review_items,
        "open_issues": open_issues,
        "measurements": {
            "validate": val.get("measurements") or {},
            "readback": rb.get("measurements") or {},
        },
        "out_of_scope": gate_def.get("out_of_scope") or [],
    }


def print_gate(res: dict) -> None:
    print(f"[gate:{res['gate']}] status = {res['status']}  |  {res['stage_banner']}")
    for k, v in res["checks"].items():
        print(f"  {k:<16} {v['status']}")
    if res["blockers"]:
        print(f"  阻断项（共 {len(res['blockers'])} 条）：")
        for b in res["blockers"]:
            print(f"   - [{b['code']}] {b['object']}: {b['message']}")
    if res["review_items"] or res["open_issues"]:
        print(f"  随包披露的待确认事项：规则待核 {len(res['review_items'])} 条，未决问题 {len(res['open_issues'])} 条")


def main(argv=None):
    ap = argparse.ArgumentParser(description="edcad 准入闸口判定")
    ap.add_argument("model")
    ap.add_argument("--gate", default="design_confirm")
    ap.add_argument("--receipts", nargs="*", default=[])
    ap.add_argument("--files", nargs="*", default=[])
    ap.add_argument("--signoff")
    ap.add_argument("--review-report")
    ap.add_argument("--calc")
    ap.add_argument("--conversion-receipt")
    ap.add_argument("--test-mode", action="store_true")
    ap.add_argument("--print-hashes", action="store_true", help="输出模型与交付文件的 sha256，供填写 signoff.json")
    ap.add_argument("-o", "--out")
    ap.add_argument("-q", "--quiet", action="store_true")
    a = ap.parse_args(argv)

    try:
        model = load_json(a.model)
    except Exception as e:  # noqa: BLE001
        print(f"ERROR 无法读取模型：{e}")
        return 3

    m_sha = canonical_hash(model)
    f_info = _classify_files(a.files)

    if a.print_hashes:
        out = {"model_sha256": m_sha, "files": {k: v.get("sha256") for k, v in f_info.items() if v.get("exists")}}
        import json
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    try:
        gate_def = _resolve_gate_def(a.gate)
        recs = [load_json(p) for p in a.receipts]
        signoff_data = load_json(a.signoff) if a.signoff else None
    except Exception as e:  # noqa: BLE001
        print(f"ERROR 读取回执/准入/签核文件失败：{e}")
        return 3

    res = evaluate_gate(model, m_sha, str(Path(a.model)), gate_def, recs, f_info, signoff_data, calc_path=a.calc, conversion_path=a.conversion_receipt, test_mode=a.test_mode,review_report=a.review_report)
    if a.out:
        dump_json(res, a.out)
    if not a.quiet:
        print_gate(res)
    return 0 if res["status"] == "PASS" else 2


if __name__ == "__main__":
    sys.exit(main())
