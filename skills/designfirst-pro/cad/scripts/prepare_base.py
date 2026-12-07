"""将原始 DWG/DXF 底图转为纯净、只含 LINE/LWPOLYLINE/TEXT 的 base.dxf，并支持按窗口裁切。"""
from __future__ import annotations

import argparse
import locale
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

import ezdxf
from ezdxf import path as ezpath
from ezdxf import recover

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from autocad_publish import find_accoreconsole  # noqa: E402
from edcad_common import dump_json  # noqa: E402

PROBE_RE = re.compile(r"平面|层|FLOOR|PLAN", re.IGNORECASE)


def find_oda_converter() -> Path | None:
    for cand in (os.environ.get("ODA_FILE_CONVERTER"), shutil.which("ODAFileConverter.exe")):
        if cand and Path(cand).is_file():
            return Path(cand)
    if os.name != "nt":
        return None
    for d in "CDEFGH":
        for base in (Path(f"{d}:/Program Files/ODA"), Path(f"{d}:/Program Files (x86)/ODA")):
            if base.is_dir():
                try:
                    hits = sorted(base.glob("*/ODAFileConverter.exe"), reverse=True)
                except OSError:
                    continue
                if hits:
                    return hits[0]
    return None


def dwg_to_dxf(dwg_path: Path, work_dir: Path) -> Path:
    dwg_path = dwg_path.resolve()
    out_dxf = work_dir / (dwg_path.stem + ".dxf")

    accore = find_accoreconsole()
    if accore is not None:
        scr = work_dir / "to_dxf.scr"
        enc = "mbcs" if os.name == "nt" else (locale.getpreferredencoding(False) or "utf-8")
        cmds = ["FILEDIA", "0", "_.DXFOUT", f'"{out_dxf}"', "16", "_.QUIT", "_Y", ""]
        scr.write_text("\n".join(cmds), encoding=enc, errors="replace")
        res = subprocess.run(
            [str(accore), "/i", str(dwg_path), "/s", str(scr)],
            cwd=str(work_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=240,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode == 0 and out_dxf.is_file() and out_dxf.stat().st_size > 0:
            return out_dxf

    oda = find_oda_converter()
    if oda is not None:
        in_dir = work_dir / "oda_in"
        out_dir = work_dir / "oda_out"
        in_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dwg_path, in_dir / dwg_path.name)
        subprocess.run(
            [str(oda), str(in_dir), str(out_dir), "ACAD2018", "DXF", "0", "1", "*.DWG"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=240,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        cand = out_dir / (dwg_path.stem + ".dxf")
        if cand.is_file() and cand.stat().st_size > 0:
            return cand

    raise RuntimeError(
        "无法将 DWG 转为 DXF：未检测到 AutoCAD（accoreconsole.exe）或 ODA File Converter。\n"
        "请安装 AutoCAD 或免费的 ODA File Converter，或先在 CAD 软件中另存为 DXF 后提供。"
    )


def load_dxf(path: Path):
    try:
        return ezdxf.readfile(str(path))
    except Exception:
        doc, _auditor = recover.readfile(str(path))
        return doc


def _is_visible(entity, doc, inherited_layer: str | None = None) -> tuple[bool, str]:
    try:
        if entity.dxf.get("invisible", 0):
            return False, "0"
    except Exception:
        pass
    lname = entity.dxf.get("layer", "0") if hasattr(entity, "dxf") else "0"
    if lname == "0" and inherited_layer:
        lname = inherited_layer
    if doc.layers.has_entry(lname):
        layer = doc.layers.get(lname)
        if layer.is_off() or layer.is_frozen() or not layer.dxf.get("plot", 1):
            return False, lname
    return True, lname


def _dedup_pts(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for x, y in pts:
        if not (math.isfinite(x) and math.isfinite(y)):
            continue
        if not out or math.hypot(x - out[-1][0], y - out[-1][1]) > 1e-3:
            out.append((x, y))
    return out


def _intersects(bbox: tuple[float, float, float, float], win: tuple[float, float, float, float] | None) -> bool:
    if win is None:
        return True
    x1, y1, x2, y2 = bbox
    wx1, wy1, wx2, wy2 = win
    return not (x2 < wx1 or x1 > wx2 or y2 < wy1 or y1 > wy2)


def _clip_to_window(pts: list[tuple[float, float]], closed: bool, win_box) -> list[tuple[list[tuple[float, float]], bool]]:
    """按窗口多边形裁切线段/多段线，剔除仅外包但不相交的图框并截断越界长线。"""
    from shapely.geometry import LineString, Polygon

    if closed and len(pts) >= 3:
        geom = LineString(pts + [pts[0]])
    else:
        geom = LineString(pts)
    if not geom.intersects(win_box):
        return []
    if win_box.covers(geom):
        return [(pts, closed)]
    clipped = geom.intersection(win_box)
    results: list[tuple[list[tuple[float, float]], bool]] = []

    def collect(g):
        gtype = g.geom_type
        if gtype == "LineString":
            cpts = _dedup_pts([(float(x), float(y)) for x, y in g.coords])
            if len(cpts) >= 2:
                is_c = len(cpts) >= 3 and math.hypot(cpts[0][0] - cpts[-1][0], cpts[0][1] - cpts[-1][1]) <= 1e-3
                if is_c:
                    cpts = cpts[:-1]
                if len(cpts) >= 2:
                    results.append((cpts, is_c))
        elif gtype in ("MultiLineString", "GeometryCollection"):
            for sub in g.geoms:
                collect(sub)

    collect(clipped)
    return results


def _extract_primitives(doc, window: tuple[float, float, float, float] | None):
    src_counts: Counter = Counter()
    skipped: Counter = Counter()
    lines: list[tuple[str, tuple[float, float], tuple[float, float]]] = []
    polys: list[tuple[str, list[tuple[float, float]], bool]] = []
    texts: list[tuple[str, str, float, float, float, float]] = []
    win_box = None
    if window is not None:
        from shapely.geometry import box as shapely_box
        win_box = shapely_box(*window)

    def emit_poly(layer: str, pts: list[tuple[float, float]], closed: bool):
        pts = _dedup_pts(pts)
        if closed and len(pts) >= 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 1e-3:
            pts = pts[:-1]
        if len(pts) < 2:
            return
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        if not _intersects((min(xs), min(ys), max(xs), max(ys)), window):
            return
        pieces = _clip_to_window(pts, closed, win_box) if win_box is not None else [(pts, closed)]
        for cpts, is_closed in pieces:
            if len(cpts) == 2 and not is_closed:
                lines.append((layer, cpts[0], cpts[1]))
            elif len(cpts) >= 2:
                polys.append((layer, cpts, is_closed))

    def emit_text(layer: str, content: str, x: float, y: float, h: float, rot: float):
        content = content.strip()
        if not content or not (math.isfinite(x) and math.isfinite(y)):
            return
        h = float(h) if (isinstance(h, (int, float)) and math.isfinite(h) and h > 0) else 250.0
        rot = float(rot) if (isinstance(rot, (int, float)) and math.isfinite(rot)) else 0.0
        if not _intersects((x, y, x, y), window):
            return
        texts.append((layer, content, x, y, h, rot))

    def walk(entities, inherited_layer: str | None = None, depth: int = 0):
        if depth > 12:
            return
        for e in entities:
            vis, layer = _is_visible(e, doc, inherited_layer)
            if not vis:
                continue
            kind = e.dxftype()
            src_counts[kind] += 1

            if kind == "INSERT":
                try:
                    walk(e.virtual_entities(), inherited_layer=layer, depth=depth + 1)
                except Exception:
                    skipped["INSERT_ERR"] += 1
                try:
                    for att in e.attribs:
                        avis, alayer = _is_visible(att, doc, layer)
                        if not avis:
                            continue
                        _align, p1, _p2 = att.get_placement()
                        emit_text(alayer, att.dxf.text or "", p1.x, p1.y, att.dxf.height, att.dxf.get("rotation", 0.0))
                except Exception:
                    pass
                continue

            if kind in ("DIMENSION", "LEADER", "MULTILEADER"):
                try:
                    walk(e.virtual_entities(), inherited_layer=layer, depth=depth + 1)
                except Exception:
                    skipped[kind] += 1
                continue

            if kind == "LINE":
                try:
                    s, t = e.dxf.start, e.dxf.end
                    emit_poly(layer, [(s.x, s.y), (t.x, t.y)], closed=False)
                except Exception:
                    skipped["LINE_ERR"] += 1
                continue

            if kind in ("LWPOLYLINE", "POLYLINE", "ARC", "CIRCLE", "ELLIPSE", "SPLINE"):
                try:
                    p = ezpath.make_path(e)
                    pts = [(v.x, v.y) for v in p.flattening(1.0)]
                    emit_poly(layer, pts, closed=bool(p.is_closed))
                except Exception:
                    skipped[kind] += 1
                continue

            if kind == "HATCH":
                try:
                    for hp in ezpath.from_hatch(e):
                        pts = [(v.x, v.y) for v in hp.flattening(1.0)]
                        emit_poly(layer, pts, closed=True)
                except Exception:
                    skipped["HATCH"] += 1
                continue

            if kind in ("SOLID", "TRACE", "3DFACE"):
                try:
                    verts = e.wcs_vertices() if hasattr(e, "wcs_vertices") else []
                    pts = [(v.x, v.y) for v in verts]
                    emit_poly(layer, pts, closed=True)
                except Exception:
                    skipped[kind] += 1
                continue

            if kind == "TEXT":
                try:
                    _align, p1, _p2 = e.get_placement()
                    emit_text(layer, e.dxf.text or "", p1.x, p1.y, e.dxf.height, e.dxf.get("rotation", 0.0))
                except Exception:
                    skipped["TEXT"] += 1
                continue

            if kind == "MTEXT":
                try:
                    raw = e.plain_text()
                    pos = e.dxf.insert
                    h = float(e.dxf.char_height or 250.0)
                    rot = float(e.get_rotation() or 0.0)
                    for i, line in enumerate(raw.splitlines()):
                        if line.strip():
                            emit_text(layer, line, pos.x, pos.y - 1.3 * i * h, h, rot)
                except Exception:
                    skipped["MTEXT"] += 1
                continue

            skipped[kind] += 1

    walk(doc.modelspace())
    return lines, polys, texts, src_counts, skipped


def _calc_bbox(lines, polys, texts) -> list[float]:
    xs: list[float] = []
    ys: list[float] = []
    for _l, p1, p2 in lines:
        xs += [p1[0], p2[0]]
        ys += [p1[1], p2[1]]
    for _l, pts, _c in polys:
        xs += [p[0] for p in pts]
        ys += [p[1] for p in pts]
    for _l, _t, x, y, _h, _r in texts:
        xs.append(x)
        ys.append(y)
    if not xs:
        return []
    return [round(min(xs), 2), round(min(ys), 2), round(max(xs), 2), round(max(ys), 2)]


def probe_file(inp: Path) -> int:
    with tempfile.TemporaryDirectory(prefix="prep_probe_") as tmp:
        dxf_p = dwg_to_dxf(inp, Path(tmp)) if inp.suffix.lower() == ".dwg" else inp
        doc = load_dxf(dxf_p)
        lines, polys, texts, _src, _skip = _extract_primitives(doc, None)
    bb = _calc_bbox(lines, polys, texts)
    print(f"[probe] 文件: {inp.name} | 总范围(mm): {bb} | LINE={len(lines)} POLY={len(polys)} TEXT={len(texts)}")
    hits = [t for t in texts if PROBE_RE.search(t[1])]
    hits.sort(key=lambda t: (round(t[2] / 1000.0), round(t[3] / 1000.0)))
    if hits:
        print(f"关键词文字（共命中 {len(hits)} 条，显示前 {min(40, len(hits))} 条）：")
        for _layer, txt, x, y, _h, _r in hits[:40]:
            print(f"  ({x:.0f}, {y:.0f})  {txt}")
    else:
        print("未命中含 平面/层/FLOOR/PLAN 的文字。")
    return 0


def convert_base(
    inp: Path,
    out_dxf: Path,
    window: tuple[float, float, float, float] | None = None,
    shift: tuple[float, float] = (0.0, 0.0),
) -> dict:
    with tempfile.TemporaryDirectory(prefix="prep_base_") as tmp:
        dxf_p = dwg_to_dxf(inp, Path(tmp)) if inp.suffix.lower() == ".dwg" else inp
        doc = load_dxf(dxf_p)
        lines, polys, texts, src_counts, skipped = _extract_primitives(doc, window)

    dx, dy = shift
    out_doc = ezdxf.new("R2018")
    out_doc.header["$INSUNITS"] = 4
    msp = out_doc.modelspace()

    def ensure_layer(name: str) -> str:
        safe = re.sub(r'[<>/?":;*|=,`]', "_", name or "0").strip() or "0"
        if not out_doc.layers.has_entry(safe):
            out_doc.layers.add(safe)
        return safe

    if dx or dy:
        lines = [(l, (p1[0] + dx, p1[1] + dy), (p2[0] + dx, p2[1] + dy)) for l, p1, p2 in lines]
        polys = [(l, [(p[0] + dx, p[1] + dy) for p in pts], c) for l, pts, c in polys]
        texts = [(l, t, x + dx, y + dy, h, r) for l, t, x, y, h, r in texts]

    for layer, p1, p2 in lines:
        msp.add_line(p1, p2, dxfattribs={"layer": ensure_layer(layer)})
    for layer, pts, closed in polys:
        msp.add_lwpolyline(pts, close=closed, dxfattribs={"layer": ensure_layer(layer)})
    for layer, txt, x, y, h, rot in texts:
        msp.add_text(
            txt,
            dxfattribs={
                "layer": ensure_layer(layer),
                "height": h,
                "rotation": rot,
                "insert": (x, y),
            },
        )

    out_dxf.parent.mkdir(parents=True, exist_ok=True)
    out_doc.saveas(str(out_dxf))
    report = {
        "source": str(inp.resolve()),
        "output": str(out_dxf.resolve()),
        "window": list(window) if window else None,
        "shift": [dx, dy],
        "source_counts": dict(src_counts),
        "output_counts": {"LINE": len(lines), "LWPOLYLINE": len(polys), "TEXT": len(texts)},
        "skipped_types": dict(skipped),
        "bbox": _calc_bbox(lines, polys, texts),
    }
    dump_json(report, out_dxf.with_suffix(".prep.json"))
    return report


def _parse_nums(raw: str, count: int) -> tuple[float, ...]:
    vals = [float(x.strip()) for x in raw.split(",")]
    if len(vals) != count:
        raise argparse.ArgumentTypeError(f"需要 {count} 个逗号分隔数字，实际收到: {raw}")
    return tuple(vals)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="将 DWG/DXF 原底图清洗为可供叠画的纯净 base.dxf")
    ap.add_argument("input", help="原始 DWG 或 DXF 路径")
    ap.add_argument("-o", "--out", help="输出 DXF 路径")
    ap.add_argument("--window", help="按窗口裁切: x1,y1,x2,y2 (mm)")
    ap.add_argument("--shift", default="0,0", help="可选平移: dx,dy (mm)，默认 0,0 保持世界坐标")
    ap.add_argument("--probe", action="store_true", help="探测图纸总范围及含 平面/层/FLOOR/PLAN 的文字坐标")
    a = ap.parse_args(argv)

    inp = Path(a.input).resolve()
    if not inp.is_file():
        print(f"[prepare_base] 找不到输入文件: {inp}")
        return 2
    if a.probe:
        return probe_file(inp)
    if not a.out:
        ap.error("非 --probe 模式必须提供 -o/--out")
    win = _parse_nums(a.window, 4) if a.window else None
    shift = _parse_nums(a.shift, 2)
    rep = convert_base(inp, Path(a.out), window=win, shift=shift)
    oc = rep["output_counts"]
    print(
        f"[prepare_base] -> {a.out} | LINE={oc['LINE']} POLY={oc['LWPOLYLINE']} TEXT={oc['TEXT']} | "
        f"跳过={sum(rep['skipped_types'].values())} | bbox={rep['bbox']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
