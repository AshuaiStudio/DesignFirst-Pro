"""支持真 TrueType 字体子集内嵌的 A3 横版白底彩色工程矢量 PDF 1.4 渲染器。

核心特性：
  1. 自动调取系统微软雅黑（msyh.ttc）/ 黑体（simhei.ttf）经 fontTools 内存子集化内嵌至 /FontFile2，
     彻底杜绝任何 PDF 阅读器/浏览器中文空白不显示问题；
  2. 基于真实 hmtx 字形推进宽度计算水平居中/右对齐，彻底解决 m²、℃、± 中英混排叠字与错位；
  3. 附带标准 /ToUnicode CMap，支持 PDF 全文复制与检索；
  4. 输出标准 A3 横版（420 × 297 mm）两页成套工程图（FA-01 平面设备尺寸图 + FA-02 人物污流线压差图）。
"""
from __future__ import annotations

import io
import logging
import math
import zlib
from dataclasses import dataclass, field
from pathlib import Path

logging.getLogger("fontTools").setLevel(logging.ERROR)

MM_TO_PT = 72.0 / 25.4
A3_W_MM = 420.0
A3_H_MM = 297.0
A3_W_PT = A3_W_MM * MM_TO_PT
A3_H_PT = A3_H_MM * MM_TO_PT

_CANDIDATE_FONTS = [
    ("C:/Windows/Fonts/msyh.ttc", 0, "MicrosoftYaHei"),
    ("C:/Windows/Fonts/msyh.ttf", None, "MicrosoftYaHei"),
    ("C:/Windows/Fonts/simhei.ttf", None, "SimHei"),
    ("C:/Windows/Fonts/simsun.ttc", 0, "SimSun"),
    ("/System/Library/Fonts/PingFang.ttc", 0, "PingFangSC"),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0, "NotoSansCJK"),
]


@dataclass
class VectorScene:
    """跨 DXF 与 PDF 的单源矢量图元集合（世界坐标，单位 mm）。"""
    primitives: list[dict] = field(default_factory=list)
    used_layers: set[str] = field(default_factory=set)

    def add_line(self, layer: str, x1: float, y1: float, x2: float, y2: float,
                 rgb: tuple[float, float, float] | None = None,
                 dashed: bool = False, dash: tuple[float, ...] | None = None,
                 width_pt: float = 0.40, pages: tuple[int, ...] = (1, 2)) -> None:
        self.used_layers.add(layer)
        self.primitives.append({
            "kind": "line", "layer": layer, "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "rgb": rgb, "dashed": dashed, "dash": dash, "width_pt": width_pt, "pages": pages,
        })

    def add_polyline(self, layer: str, pts: list[tuple[float, float]], closed: bool = False,
                     rgb: tuple[float, float, float] | None = None,
                     fill_rgb: tuple[float, float, float] | None = None,
                     dashed: bool = False, dash: tuple[float, ...] | None = None,
                     width_pt: float = 0.40, pages: tuple[int, ...] = (1, 2)) -> None:
        if len(pts) < 2:
            return
        self.used_layers.add(layer)
        self.primitives.append({
            "kind": "polyline", "layer": layer, "pts": [(p[0], p[1]) for p in pts],
            "closed": closed, "rgb": rgb, "fill_rgb": fill_rgb,
            "dashed": dashed, "dash": dash, "width_pt": width_pt, "pages": pages,
        })

    def add_circle(self, layer: str, cx: float, cy: float, r: float,
                   rgb: tuple[float, float, float] | None = None,
                   fill_rgb: tuple[float, float, float] | None = None,
                   dashed: bool = False, width_pt: float = 0.40,
                   pages: tuple[int, ...] = (1, 2)) -> None:
        self.used_layers.add(layer)
        self.primitives.append({
            "kind": "circle", "layer": layer, "cx": cx, "cy": cy, "r": r,
            "rgb": rgb, "fill_rgb": fill_rgb, "dashed": dashed, "width_pt": width_pt, "pages": pages,
        })

    def add_arc(self, layer: str, cx: float, cy: float, r: float,
                start_deg: float, end_deg: float,
                rgb: tuple[float, float, float] | None = None,
                dashed: bool = False, width_pt: float = 0.35,
                pages: tuple[int, ...] = (1, 2)) -> None:
        self.used_layers.add(layer)
        self.primitives.append({
            "kind": "arc", "layer": layer, "cx": cx, "cy": cy, "r": r,
            "start_deg": start_deg, "end_deg": end_deg,
            "rgb": rgb, "dashed": dashed, "width_pt": width_pt, "pages": pages,
        })

    def add_text(self, layer: str, text: str, x: float, y: float, height_mm: float,
                 rotation_deg: float = 0.0, align: str = "center",
                 rgb: tuple[float, float, float] | None = None,
                 narrow: bool = False, pages: tuple[int, ...] = (1, 2)) -> None:
        if not text:
            return
        self.used_layers.add(layer)
        self.primitives.append({
            "kind": "text", "layer": layer, "text": str(text), "x": x, "y": y,
            "height_mm": height_mm, "rotation_deg": rotation_deg, "align": align,
            "rgb": rgb, "narrow": narrow, "pages": pages,
        })


class _SubsetFontPack:
    """用 fontTools 构建内嵌 TrueType 子集字库与精确字宽查询器。"""

    def __init__(self, all_text: str):
        self.embedded = False
        self.char_to_gid: dict[str, int] = {}
        self.gid_widths: dict[int, int] = {}
        self.gid_to_uni: dict[int, int] = {}
        self.ttf_bytes: bytes = b""
        self.base_font_name = "SWSubsetYaHei"
        self.ascent = 860
        self.descent = -140
        self.cap_height = 750
        self.bbox = (-200, -160, 1050, 920)
        self._build(all_text)

    def _build(self, all_text: str) -> None:
        import os
        from fontTools.subset import Options, Subsetter
        from fontTools.ttLib import TTFont, TTLibError

        candidates = list(_CANDIDATE_FONTS)
        if os.getenv("EDCAD_FONT"):
            candidates.insert(0, (os.environ["EDCAD_FONT"], 0, "EDCADFont"))
        for fp in sorted(Path("/usr/share/fonts").rglob("*")):
            if fp.suffix.lower() in {".ttf", ".ttc", ".otf"}:
                candidates.append((str(fp), 0, "EDCADFont"))
        required = {ord(ch) for ch in all_text if ch.isprintable()}
        for fp, fnum, bname in candidates:
            if not Path(fp).is_file():
                continue
            try:
                tt = TTFont(fp, fontNumber=fnum or 0)
            except TTLibError:
                continue
            if "glyf" in tt and required.issubset(tt.getBestCmap() or {}):
                break
            tt.close()
        else:
            raise ValueError("PDF_FONT_UNAVAILABLE 需要覆盖图纸全部字符的 TrueType glyf 字库，可设置 EDCAD_FONT")
        try:
            opt = Options()
            opt.retain_gids = False
            opt.notdef_outline = True
            opt.drop_tables += ["GSUB", "GPOS", "GDEF"]
            sub = Subsetter(options=opt)
            chars = "".join(sorted(set(all_text + "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz+-.:/|()×m²℃± ")))
            sub.populate(text=chars)
            sub.subset(tt)

            upm = float(tt["head"].unitsPerEm)
            cmap = tt.getBestCmap() or {}
            hmtx = tt["hmtx"].metrics
            for code_pt, gname in cmap.items():
                gid = tt.getGlyphID(gname)
                adv = hmtx.get(gname, (int(upm), 0))[0]
                w1000 = int(round(adv * 1000.0 / upm))
                ch = chr(code_pt)
                self.char_to_gid[ch] = gid
                self.gid_widths[gid] = w1000
                self.gid_to_uni[gid] = code_pt

            if "hhea" in tt:
                self.ascent = int(round(tt["hhea"].ascent * 1000.0 / upm))
                self.descent = int(round(tt["hhea"].descent * 1000.0 / upm))
            head = tt["head"]
            self.bbox = (
                int(round(head.xMin * 1000.0 / upm)),
                int(round(head.yMin * 1000.0 / upm)),
                int(round(head.xMax * 1000.0 / upm)),
                int(round(head.yMax * 1000.0 / upm)),
            )
            self.base_font_name = f"EDCAD+{bname}"
            buf = io.BytesIO()
            tt.save(buf)
            self.ttf_bytes = buf.getvalue()
            self.embedded = True
        finally:
            tt.close()

    def encode_hex(self, text: str) -> str:
        if not self.embedded:
            return "<" + text.encode("utf-16-be").hex().upper() + ">"
        gids = [self.char_to_gid.get(ch, 0) for ch in text]
        return "<" + "".join(f"{g:04X}" for g in gids) + ">"

    def text_width_pt(self, text: str, font_pt: float, narrow: bool = False) -> float:
        scale = 0.82 if narrow else 1.0
        if not self.embedded:
            w = sum(0.50 if ord(ch) < 128 else 1.0 for ch in text)
            return w * font_pt * scale
        total_1000 = sum(self.gid_widths.get(self.char_to_gid.get(ch, 0), 600) for ch in text)
        return (total_1000 / 1000.0) * font_pt * scale

    def build_tounicode_cmap(self) -> bytes:
        lines = [
            "/CIDInit /ProcSet findresource begin",
            "12 dict begin",
            "begincmap",
            "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
            "/CMapName /Adobe-Identity-UCS def",
            "/CMapType 2 def",
            "1 begincodespacerange",
            "<0000> <FFFF>",
            "endcodespacerange",
        ]
        items = sorted(self.gid_to_uni.items())
        for i in range(0, len(items), 100):
            chunk = items[i: i + 100]
            lines.append(f"{len(chunk)} beginbfchar")
            for gid, uni in chunk:
                uhex = chr(uni).encode("utf-16-be").hex().upper()
                lines.append(f"<{gid:04X}> <{uhex}>")
            lines.append("endbfchar")
        lines += [
            "endcmap",
            "CMapName currentdict /CMap defineresource pop",
            "end",
            "end",
        ]
        return "\n".join(lines).encode("ascii")


def _arc_points(cx: float, cy: float, r: float, start_deg: float, end_deg: float, segs: int = 18):
    d = (end_deg - start_deg) % 360.0
    if d == 0:
        d = 360.0
    pts = []
    for i in range(segs + 1):
        ang = math.radians(start_deg + d * i / segs)
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    return pts


def _page_layer_style(layer: str, page_no: int, layer_catalog: dict) -> tuple[bool, tuple[float, float, float], float]:
    if layer == "校验-净面积边界":
        return False, (0.5, 0.5, 0.5), 1.0

    meta = layer_catalog.get(layer) or {}
    base_rgb = meta.get("pdf_rgb", (0.15, 0.15, 0.18))

    if page_no == 1:
        if layer.startswith("流线-") or layer == "标注-洁净分区":
            return False, base_rgb, 1.0
        return True, base_rgb, 1.0

    if layer in ("标注-尺寸", "设备-操作检修区"):
        return False, base_rgb, 1.0
    if layer.startswith("流线-") or layer == "标注-压差梯度" or layer == "标注-洁净分区":
        return True, base_rgb, 1.22
    if layer in ("图框-图签图例",):
        return True, base_rgb, 1.0
    if layer.startswith("原建-"):
        return True, (0.82, 0.84, 0.86), 0.75
    if layer.startswith("隔墙-") or layer.startswith("门窗-") or layer.startswith("设备-"):
        return True, (0.66, 0.69, 0.74), 0.78
    if layer == "标注-房间信息":
        return True, (0.26, 0.28, 0.32), 0.90
    return True, base_rgb, 0.90


def _render_page_stream(
    scene: VectorScene,
    page_no: int,
    origin_x_mm: float,
    origin_y_mm: float,
    scale_denom: int,
    layer_catalog: dict,
    font_pack: _SubsetFontPack,
) -> bytes:
    k = MM_TO_PT / float(scale_denom)

    def tx(x_mm: float) -> float:
        return (x_mm - origin_x_mm) * k

    def ty(y_mm: float) -> float:
        return (y_mm - origin_y_mm) * k

    ops: list[str] = []
    ops.append("1 1 1 rg")
    ops.append(f"0 0 {A3_W_PT:.2f} {A3_H_PT:.2f} re f")
    ops.append("1 J 1 j")

    for pr in scene.primitives:
        if page_no not in pr.get("pages", (1, 2)):
            continue
        layer = pr["layer"]
        vis, default_rgb, w_mult = _page_layer_style(layer, 1 if pr.get("clip_detail") else page_no, layer_catalog)
        if not vis:
            continue
        rgb = pr.get("rgb") or default_rgb
        if page_no == 2 and (layer.startswith("隔墙-") or layer.startswith("门窗-") or layer.startswith("设备-") or layer.startswith("原建-")):
            rgb = default_rgb

        if pr.get("clip_detail"):
            ops.append(f"q {3*MM_TO_PT:.3f} {14*MM_TO_PT:.3f} {250*MM_TO_PT:.3f} {246*MM_TO_PT:.3f} re W n")
        kind = pr["kind"]
        r, g, b = rgb
        lw = max(0.18, float(pr.get("width_pt", 0.40)) * w_mult)

        if kind == "line":
            ops.append(f"{r:.3f} {g:.3f} {b:.3f} RG {lw:.2f} w")
            if pr.get("dash"):
                d_str = " ".join(f"{x:.2f}" for x in pr["dash"])
                ops.append(f"[{d_str}] 0 d")
            elif pr.get("dashed"):
                ops.append("[3.0 2.0] 0 d")
            else:
                ops.append("[] 0 d")
            ops.append(f"{tx(pr['x1']):.2f} {ty(pr['y1']):.2f} m {tx(pr['x2']):.2f} {ty(pr['y2']):.2f} l S")

        elif kind == "polyline":
            pts = pr["pts"]
            fill_rgb = pr.get("fill_rgb")
            if fill_rgb is not None:
                fr, fg, fb = fill_rgb
                ops.append(f"{fr:.3f} {fg:.3f} {fb:.3f} rg")
            ops.append(f"{r:.3f} {g:.3f} {b:.3f} RG {lw:.2f} w")
            if pr.get("dash"):
                d_str = " ".join(f"{x:.2f}" for x in pr["dash"])
                ops.append(f"[{d_str}] 0 d")
            elif pr.get("dashed"):
                ops.append("[3.0 2.0] 0 d")
            else:
                ops.append("[] 0 d")
            ops.append(f"{tx(pts[0][0]):.2f} {ty(pts[0][1]):.2f} m")
            for px, py in pts[1:]:
                ops.append(f"{tx(px):.2f} {ty(py):.2f} l")
            if pr.get("closed"):
                ops.append("h")
            if fill_rgb is not None and pr.get("closed"):
                ops.append("B" if lw > 0 else "f")
            else:
                ops.append("S")

        elif kind == "circle":
            pts = _arc_points(pr["cx"], pr["cy"], pr["r"], 0.0, 360.0, segs=24)
            fill_rgb = pr.get("fill_rgb")
            if fill_rgb is not None:
                fr, fg, fb = fill_rgb
                ops.append(f"{fr:.3f} {fg:.3f} {fb:.3f} rg")
            ops.append(f"{r:.3f} {g:.3f} {b:.3f} RG {lw:.2f} w")
            ops.append("[2.4 1.6] 0 d" if pr.get("dashed") else "[] 0 d")
            ops.append(f"{tx(pts[0][0]):.2f} {ty(pts[0][1]):.2f} m")
            for px, py in pts[1:]:
                ops.append(f"{tx(px):.2f} {ty(py):.2f} l")
            ops.append("h")
            ops.append("B" if fill_rgb is not None else "S")

        elif kind == "arc":
            pts = _arc_points(pr["cx"], pr["cy"], pr["r"], pr["start_deg"], pr["end_deg"], segs=18)
            ops.append(f"{r:.3f} {g:.3f} {b:.3f} RG {lw:.2f} w")
            ops.append("[2.2 1.6] 0 d" if pr.get("dashed") else "[] 0 d")
            ops.append(f"{tx(pts[0][0]):.2f} {ty(pts[0][1]):.2f} m")
            for px, py in pts[1:]:
                ops.append(f"{tx(px):.2f} {ty(py):.2f} l")
            ops.append("S")

        elif kind == "text":
            txt = pr["text"]
            font_pt = max(3.2, pr["height_mm"] * k * 1.02)
            x_pt, y_pt = tx(pr["x"]), ty(pr["y"])
            rot_rad = math.radians(pr.get("rotation_deg", 0.0))
            cos_a, sin_a = math.cos(rot_rad), math.sin(rot_rad)
            narrow = bool(pr.get("narrow", False))
            tw = font_pack.text_width_pt(txt, font_pt, narrow=narrow)
            align = pr.get("align", "center")
            dx_local = -tw / 2.0 if align == "center" else (-tw if align == "right" else 0.0)
            dy_local = -font_pt * 0.34
            ox = x_pt + dx_local * cos_a - dy_local * sin_a
            oy = y_pt + dx_local * sin_a + dy_local * cos_a

            ops.append("BT")
            ops.append(f"{r:.3f} {g:.3f} {b:.3f} rg")
            tz = "82 Tz" if narrow else "100 Tz"
            ops.append(f"/F2 {font_pt:.2f} Tf {tz}")
            ops.append(f"{cos_a:.4f} {sin_a:.4f} {-sin_a:.4f} {cos_a:.4f} {ox:.2f} {oy:.2f} Tm")
            ops.append(f"{font_pack.encode_hex(txt)} Tj")
            ops.append("ET")

        if pr.get("clip_detail"):
            ops.append("Q")

    return "\n".join(ops).encode("latin-1", errors="replace")


def page_font_pack(page_specs):
    all_chars = []
    for spec in page_specs:
        for pr in spec["scene"].primitives:
            if pr.get("kind") == "text":
                all_chars.append(pr.get("text", ""))
    return _SubsetFontPack("".join(all_chars))


def write_vector_pdf(
    out_pdf: str | Path,
    page_specs: list[dict],
    layer_catalog: dict,
) -> Path:
    """将多个 VectorScene 页规格打包写入内嵌真中文字体的 2 页 PDF 1.4 矢量文件。"""
    font_pack = page_font_pack(page_specs)

    objects: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    cat_id = add_obj(b"")
    pages_id = add_obj(b"")

    if font_pack.embedded:
        ttf_comp = zlib.compress(font_pack.ttf_bytes, level=6)
        ff2_id = add_obj(
            f"<< /Length {len(ttf_comp)} /Length1 {len(font_pack.ttf_bytes)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
            + ttf_comp + b"\nendstream"
        )
        bx0, by0, bx1, by1 = font_pack.bbox
        fdesc_id = add_obj(
            f"<< /Type /FontDescriptor /FontName /{font_pack.base_font_name} /Flags 4 "
            f"/FontBBox [ {bx0} {by0} {bx1} {by1} ] /ItalicAngle 0 "
            f"/Ascent {font_pack.ascent} /Descent {font_pack.descent} /CapHeight {font_pack.cap_height} "
            f"/StemV 80 /FontFile2 {ff2_id} 0 R >>".encode("ascii")
        )
        w_entries = " ".join(f"{gid} [ {w} ]" for gid, w in sorted(font_pack.gid_widths.items()))
        cid_id = add_obj(
            f"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /{font_pack.base_font_name} "
            f"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
            f"/FontDescriptor {fdesc_id} 0 R /CIDToGIDMap /Identity /DW 1000 /W [ {w_entries} ] >>".encode("ascii")
        )
        cmap_raw = font_pack.build_tounicode_cmap()
        cmap_comp = zlib.compress(cmap_raw, level=6)
        tuni_id = add_obj(
            f"<< /Length {len(cmap_comp)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
            + cmap_comp + b"\nendstream"
        )
        f2_id = add_obj(
            f"<< /Type /Font /Subtype /Type0 /BaseFont /{font_pack.base_font_name} "
            f"/Encoding /Identity-H /DescendantFonts [ {cid_id} 0 R ] /ToUnicode {tuni_id} 0 R >>".encode("ascii")
        )
    else:
        fdesc_id = add_obj(
            b"<< /Type /FontDescriptor /FontName /STSong-Light /Flags 4 "
            b"/FontBBox [ -250 -143 600 857 ] /ItalicAngle 0 /Ascent 857 /Descent -143 /CapHeight 857 /StemV 80 >>"
        )
        cid_id = add_obj(
            f"<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light "
            f"/CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 4 >> "
            f"/FontDescriptor {fdesc_id} 0 R /DW 1000 /W [ 1 [ 500 ] 2 95 500 ] >>".encode("ascii")
        )
        f2_id = add_obj(
            f"<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light /Encoding /UniGB-UTF16-H "
            f"/DescendantFonts [ {cid_id} 0 R ] >>".encode("ascii")
        )

    res_id = add_obj(f"<< /Font << /F2 {f2_id} 0 R >> >>".encode("ascii"))

    page_ids: list[int] = []
    for spec in page_specs:
        raw_stream = _render_page_stream(
            spec["scene"], spec["page_no"],
            spec["origin_x_mm"], spec["origin_y_mm"], spec["scale_denom"],
            layer_catalog, font_pack,
        )
        comp = zlib.compress(raw_stream, level=6)
        cont_id = add_obj(
            f"<< /Length {len(comp)} /Filter /FlateDecode >>\nstream\n".encode("ascii") + comp + b"\nendstream"
        )
        pg_id = add_obj(
            f"<< /Type /Page /Parent {pages_id} 0 R "
            f"/MediaBox [ 0 0 {A3_W_PT:.2f} {A3_H_PT:.2f} ] "
            f"/Resources {res_id} 0 R /Contents {cont_id} 0 R >>".encode("ascii")
        )
        page_ids.append(pg_id)

    kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[cat_id - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii")
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [ {kids_str} ] /Count {len(page_ids)} >>".encode("ascii")

    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for idx, body in enumerate(objects, start=1):
        offsets.append(len(buf))
        buf.extend(f"{idx} 0 obj\n".encode("ascii"))
        buf.extend(body)
        buf.extend(b"\nendobj\n")

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root {cat_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )

    out_p = Path(out_pdf)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_bytes(bytes(buf))
    return out_p
