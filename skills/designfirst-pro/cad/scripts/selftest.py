"""DesignFirst Pro 自测脚本：验证有/无 AutoCAD 双模式出图、FAIL 返回码回归、预览图、客户包与总图册合并。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pymupdf

SCRIPT_DIR = Path(__file__).resolve().parent
CAD_DIR = SCRIPT_DIR.parent
EXAMPLES_DIR = CAD_DIR / "examples"
sys.path.insert(0, str(SCRIPT_DIR))

from autocad_publish import find_accoreconsole  # noqa: E402


def _stage_example(src: Path, dst: Path) -> None:
    (dst / "model").mkdir(parents=True, exist_ok=True)
    (dst / "design").mkdir(parents=True, exist_ok=True)
    shutil.copy2(src / "model.json", dst / "model" / "model.json")
    sz = src / "sizing_input.json"
    if sz.is_file():
        shutil.copy2(sz, dst / "design" / "01_sizing_calc_input.json")


def _run_mode(examples: list[Path], mode_name: str, disable_autocad: bool) -> int:
    has_ac = (find_accoreconsole() is not None) and (not disable_autocad)
    env = dict(os.environ)
    if disable_autocad:
        env["EDCAD_DISABLE_AUTOCAD"] = "1"
    else:
        env.pop("EDCAD_DISABLE_AUTOCAD", None)

    with tempfile.TemporaryDirectory(prefix=f"dfp_selftest_{mode_name}_") as tmp:
        root = Path(tmp)
        pdfs: list[Path] = []
        labels: list[str] = []
        expected_pdf_pages = 0

        for ex in examples:
            fl_dir = root / ex.name
            _stage_example(ex, fl_dir)
            cmd = [sys.executable, str(SCRIPT_DIR / "run_pipeline.py"), str(fl_dir), "--company", "DesignFirst Pro 自测"]
            proc = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
            if proc.returncode != 0:
                print(f"[FAIL] mode={mode_name} example={ex.name} rc={proc.returncode}\n{proc.stdout}")
                return 1

            stem = f"plan_{ex.name}"
            dxf = fl_dir / "cad" / "out" / f"{stem}.dxf"
            pdf = fl_dir / "cad" / "out" / f"{stem}.pdf"
            dwg = fl_dir / "cad" / "out" / f"{stem}.dwg"
            report = fl_dir / "qa" / "pipeline_report.md"
            previews = list((fl_dir / "qa" / "previews").glob(f"{stem}_p*.png"))
            pack_dirs = list((fl_dir / "client_pack").glob("Rev*"))

            assert dxf.is_file() and dxf.stat().st_size > 0, f"缺少 DXF: {dxf}"
            assert pdf.is_file() and pdf.stat().st_size > 0, f"缺少 PDF: {pdf}"
            assert report.is_file() and report.stat().st_size > 0, f"缺少报告: {report}"
            assert len(previews) >= 1, f"缺少预览 PNG: {fl_dir}"
            assert pack_dirs and list(pack_dirs[0].glob("*.docx")), f"缺少客户包 Word: {fl_dir}"

            if has_ac:
                assert dwg.is_file() and dwg.stat().st_size > 0, f"检测到 AutoCAD 但未生成 DWG: {dwg}"
            else:
                assert not dwg.exists(), f"禁用 AutoCAD 时不应存在 DWG: {dwg}"

            doc = pymupdf.open(str(pdf))
            expected_pdf_pages += len(doc)
            doc.close()
            pdfs.append(pdf)
            labels.append(ex.name)
            print(f"  OK [{mode_name}] {ex.name}: dxf={dxf.stat().st_size}B pdf={pdf.stat().st_size}B dwg={'YES' if dwg.is_file() else 'NO'} previews={len(previews)}")

        album = root / f"album_{mode_name}.pdf"
        mcmd = [
            sys.executable, str(SCRIPT_DIR / "merge_album.py"),
            "-o", str(album),
            "--title", f"自测总图册（{mode_name}）",
            "--company", "DesignFirst Pro",
            "--labels", *labels,
            *[str(p) for p in pdfs],
        ]
        mproc = subprocess.run(mcmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        if mproc.returncode != 0 or not album.is_file():
            print(f"[FAIL] merge_album mode={mode_name}\n{mproc.stdout}")
            return 1
        adoc = pymupdf.open(str(album))
        got_pages = len(adoc)
        adoc.close()
        want_pages = 2 + expected_pdf_pages
        assert got_pages == want_pages, f"总图册页数不符: got={got_pages}, want={want_pages}"
        print(f"  OK [{mode_name}] merge_album: {got_pages} 页（2 + {expected_pdf_pages}）")
    return 0


def _run_fail_regression() -> int:
    """回归验证：当 validate_model 与 readback_dxf 均检出 FAIL（返回码 2）时，run_pipeline 不得误报 ENGINE_ERROR。"""
    src_ex = EXAMPLES_DIR / "workshop_1f"
    env = dict(os.environ)
    env["EDCAD_DISABLE_AUTOCAD"] = "1"

    with tempfile.TemporaryDirectory(prefix="dfp_selftest_fail_rc2_") as tmp:
        root = Path(tmp)

        # 用例 A：故意注入校验 FAIL（删疏散路线 -> V08/V09 FAIL）与回读 FAIL（门移离共享墙 -> R12 FAIL + 标签出界 -> R04 FAIL）
        fl_dir = root / "faulty_1f"
        _stage_example(src_ex, fl_dir)
        m_path = fl_dir / "model" / "model.json"
        model = json.loads(m_path.read_text(encoding="utf-8"))
        model["routes"] = [r for r in model["routes"] if r.get("category") != "evacuation"]
        for o in model["openings"]:
            if o.get("id") == "D-W02":
                o["cad"]["insert"] = [3000, 5500]  # 偏离共享墙 y=3000，触发回读 R12 FAIL
        for r in model["rooms"]:
            if r.get("id") == "W-LOCK":
                r["cad"]["insert"] = [-2000, -2000]  # 移出闭合房间边界，触发回读 R04 FAIL
        m_path.write_text(json.dumps(model, ensure_ascii=False, indent=2), encoding="utf-8")

        proc = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "run_pipeline.py"), str(fl_dir), "--no-dwg"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
        )
        if proc.returncode != 0:
            print(f"[FAIL] fail_rc2 regression unexpected rc={proc.returncode}\n{proc.stdout}")
            return 1

        val_rec = json.loads((fl_dir / "qa" / "validate.json").read_text(encoding="utf-8"))
        rb_rec = json.loads((fl_dir / "qa" / "readback.json").read_text(encoding="utf-8"))
        rep_json = json.loads((fl_dir / "qa" / "pipeline_report.json").read_text(encoding="utf-8"))
        rep_md = (fl_dir / "qa" / "pipeline_report.md").read_text(encoding="utf-8")
        val_log = (fl_dir / "qa" / "logs" / "02_validate.log").read_text(encoding="utf-8")
        rb_log = (fl_dir / "qa" / "logs" / "04_readback.log").read_text(encoding="utf-8")

        assert any(v["status"] == "FAIL" for v in val_rec["rules"].values()), "预期 validate 产生 FAIL（退出码 2）"
        assert any(v["status"] == "FAIL" for v in rb_rec["rules"].values()), "预期 readback 产生 FAIL（退出码 2）"
        assert len(val_log.strip()) > 0 and len(rb_log.strip()) > 0, "校验/回读日志不应为空"
        assert rep_json["status"] == "OK" and "ENGINE_ERROR" not in rep_md, "不应误报 ENGINE_ERROR"
        assert rep_json["counts"]["tier2"] >= 1 and rep_json["counts"]["tier1"] >= 1, f"预期同时识别 ①/② 类问题: {rep_json['counts']}"

        previews = list((fl_dir / "qa" / "previews").glob("plan_faulty_1f_p*.png"))
        pack_dir = fl_dir / "client_pack" / "RevA"
        doc01 = (pack_dir / "01_工艺方案与专业完善说明.md").read_text(encoding="utf-8")
        assert len(previews) >= 1, "有 FAIL 时仍须生成 PNG 预览"
        assert list(pack_dir.glob("*.docx")) and "方案讨论稿" in doc01, "有 ② 类问题时客户包须带“方案讨论稿”横幅"
        print(
            f"  OK [fail_rc2] 校验+回读双 FAIL 正常跑通全程: "
            f"②={rep_json['counts']['tier2']} ①={rep_json['counts']['tier1']} ③={rep_json['counts']['tier3']} | 预览={len(previews)}"
        )

        # 用例 B：真正的引擎输入损坏（返回码非 0）仍须正确报 ENGINE_ERROR
        bad_dir = root / "corrupt_calc"
        _stage_example(src_ex, bad_dir)
        (bad_dir / "design" / "01_sizing_calc_input.json").write_text("{corrupt_json", encoding="utf-8")
        bproc = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "run_pipeline.py"), str(bad_dir), "--no-dwg"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
        )
        assert bproc.returncode == 2, f"损坏输入预期返回 2，实际 {bproc.returncode}"
        brep = (bad_dir / "qa" / "pipeline_report.md").read_text(encoding="utf-8")
        assert "ENGINE_ERROR" in brep, "损坏输入应写入 ENGINE_ERROR 报告"
        print("  OK [engine_error_guard] 损坏输入正确拦截并生成 ENGINE_ERROR 报告")
    return 0


def main() -> int:
    examples = sorted(p for p in EXAMPLES_DIR.iterdir() if p.is_dir() and (p / "model.json").is_file())
    if not examples:
        print(f"[FAIL] 未找到示例目录: {EXAMPLES_DIR}")
        return 1
    ac = find_accoreconsole()
    print(f"[selftest] 示例={[e.name for e in examples]} | 本机 AutoCAD={ac or '未检测到'}")
    rc1 = _run_mode(examples, "auto", disable_autocad=False)
    rc2 = _run_mode(examples, "no_autocad", disable_autocad=True)
    rc3 = _run_fail_regression()
    if rc1 == 0 and rc2 == 0 and rc3 == 0:
        print("[selftest] ALL OK")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
