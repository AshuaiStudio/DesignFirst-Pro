"""合并多层方案 PDF 为一本带封面、目录和书签的总图册（A3 横向）。"""
from __future__ import annotations

import argparse
import datetime as _dt
import os
import sys
from pathlib import Path

import pymupdf

A3_W, A3_H = 1190.55, 841.89


def _find_cn_fontfile() -> str | None:
    env_font = os.environ.get("EDCAD_FONT")
    if env_font and Path(env_font).is_file():
        return env_font
    for cand in (
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        Path(r"C:\Windows\Fonts\msyh.ttf"),
        Path(r"C:\Windows\Fonts\simhei.ttf"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
    ):
        if cand.is_file():
            return str(cand)
    return None


def _draw_text(page, pos: tuple[float, float], text: str, fontsize: float, color=(0.12, 0.14, 0.18), fontfile: str | None = None):
    if fontfile:
        page.insert_text(pos, text, fontsize=fontsize, fontname="cn", fontfile=fontfile, color=color)
    else:
        try:
            page.insert_text(pos, text, fontsize=fontsize, fontname="china-s", color=color)
        except Exception:
            ff = _find_cn_fontfile()
            if not ff:
                raise
            page.insert_text(pos, text, fontsize=fontsize, fontname="cn", fontfile=ff, color=color)


def _draw_frame(page) -> None:
    outer = pymupdf.Rect(28, 28, A3_W - 28, A3_H - 28)
    inner = pymupdf.Rect(36, 36, A3_W - 36, A3_H - 36)
    page.draw_rect(outer, color=(0.2, 0.25, 0.32), width=1.6)
    page.draw_rect(inner, color=(0.55, 0.6, 0.66), width=0.6)


def merge_album(
    pdf_paths: list[Path],
    out_pdf: Path,
    title: str,
    company: str = "",
    labels: list[str] | None = None,
) -> int:
    if not pdf_paths:
        raise ValueError("至少需要 1 个输入 PDF")
    labels = labels or [p.stem for p in pdf_paths]
    if len(labels) != len(pdf_paths):
        raise ValueError(f"--labels 数量（{len(labels)}）必须与 PDF 数量（{len(pdf_paths)}）一致")

    fontfile = None
    # 先测试 china-s 是否可用，否则回退到本地中文字体
    test_doc = pymupdf.open()
    try:
        tp = test_doc.new_page(width=200, height=100)
        try:
            tp.insert_text((10, 40), "测试中文", fontsize=12, fontname="china-s")
        except Exception:
            fontfile = _find_cn_fontfile()
    finally:
        test_doc.close()

    # 预先统计每个 PDF 页数
    entries: list[dict] = []
    cur_page = 3  # 1=封面, 2=目录
    for idx, (pdf_p, label) in enumerate(zip(pdf_paths, labels), 1):
        if not pdf_p.is_file():
            raise FileNotFoundError(f"找不到 PDF: {pdf_p}")
        src = pymupdf.open(str(pdf_p))
        n_pages = len(src)
        src.close()
        entries.append({
            "index": idx,
            "label": label,
            "path": pdf_p,
            "pages": n_pages,
            "start_page": cur_page,
        })
        cur_page += n_pages

    album = pymupdf.open()
    today = _dt.date.today().isoformat()

    # 第 1 页：封面
    p_cover = album.new_page(width=A3_W, height=A3_H)
    _draw_frame(p_cover)
    p_cover.draw_line((110, 360), (A3_W - 110, 360), color=(0.18, 0.38, 0.62), width=2.2)
    _draw_text(p_cover, (110, 325), title, fontsize=34, color=(0.10, 0.14, 0.22), fontfile=fontfile)
    _draw_text(p_cover, (110, 415), "方案设计 · 供客户确认 · 不作施工用", fontsize=18, color=(0.35, 0.38, 0.44), fontfile=fontfile)
    if company:
        _draw_text(p_cover, (110, 560), f"编制单位：{company}", fontsize=16, fontfile=fontfile)
    _draw_text(p_cover, (110, 598), f"编制日期：{today}", fontsize=16, fontfile=fontfile)
    _draw_text(p_cover, (110, 636), f"图纸册数：{len(entries)} 部分 ｜ 总页数：{cur_page - 1} 页（含封面与目录）", fontsize=15, fontfile=fontfile)

    # 第 2 页：目录
    p_toc = album.new_page(width=A3_W, height=A3_H)
    _draw_frame(p_toc)
    _draw_text(p_toc, (90, 105), "图册目录", fontsize=26, color=(0.10, 0.14, 0.22), fontfile=fontfile)
    _draw_text(p_toc, (90, 138), f"{title}（{today}）", fontsize=13, color=(0.40, 0.44, 0.50), fontfile=fontfile)

    cols = [(90, "序号"), (180, "楼层 / 分册标签"), (660, "页数"), (790, "起始页"), (930, "源文件名")]
    y = 195
    p_toc.draw_rect(pymupdf.Rect(80, y - 24, A3_W - 80, y + 10), color=(0.82, 0.86, 0.90), fill=(0.93, 0.95, 0.97), width=0.8)
    for cx, head in cols:
        _draw_text(p_toc, (cx, y), head, fontsize=14, color=(0.12, 0.18, 0.28), fontfile=fontfile)
    y += 42
    for e in entries:
        _draw_text(p_toc, (90, y), f"{e['index']:02d}", fontsize=13, fontfile=fontfile)
        _draw_text(p_toc, (180, y), e["label"], fontsize=13, fontfile=fontfile)
        _draw_text(p_toc, (660, y), f"{e['pages']} 页", fontsize=13, fontfile=fontfile)
        _draw_text(p_toc, (790, y), f"第 {e['start_page']} 页", fontsize=13, fontfile=fontfile)
        _draw_text(p_toc, (930, y), e["path"].name, fontsize=11, color=(0.35, 0.38, 0.44), fontfile=fontfile)
        p_toc.draw_line((80, y + 12), (A3_W - 80, y + 12), color=(0.86, 0.88, 0.90), width=0.5)
        y += 36

    # 插入各层 PDF 并建立书签
    toc_bookmarks = [[1, "封面", 1], [1, "目录", 2]]
    for e in entries:
        src = pymupdf.open(str(e["path"]))
        album.insert_pdf(src)
        src.close()
        toc_bookmarks.append([1, f"{e['label']}（{e['pages']} 页）", e["start_page"]])
    album.set_toc(toc_bookmarks)

    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    album.save(str(out_pdf), deflate=True)
    total_pages = len(album)
    album.close()
    return total_pages


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="将各层 PDF 合并为带封面、目录和书签的总图册")
    ap.add_argument("pdfs", nargs="*", help="按顺序排列的各层 PDF 文件")
    ap.add_argument("-o", "--out", required=True, help="输出总图册 PDF 路径")
    ap.add_argument("--title", required=True, help="图册封面标题")
    ap.add_argument("--company", default="", help="设计单位名称")
    ap.add_argument("--labels", nargs="*", help="与各 PDF 对应的楼层/分册标签（支持空格或逗号分隔）")
    a = ap.parse_args(argv)

    pdfs = list(a.pdfs or [])
    labels: list[str] = []
    if a.labels:
        raw_labels = list(a.labels)
        if not pdfs:
            # 当 --labels 写在 pdfs 前面时，argparse 会把末尾的 .pdf 路径吃进 --labels
            split_idx = len(raw_labels)
            while split_idx > 0 and raw_labels[split_idx - 1].lower().endswith(".pdf"):
                split_idx -= 1
            pdfs = raw_labels[split_idx:]
            raw_labels = raw_labels[:split_idx]
        for item in raw_labels:
            labels.extend(x.strip() for x in item.split(",") if x.strip())

    if not pdfs:
        ap.error("至少需要 1 个输入 PDF 文件")

    total = merge_album(
        [Path(p) for p in pdfs],
        Path(a.out),
        title=a.title,
        company=a.company,
        labels=labels if labels else None,
    )
    print(f"[merge_album] -> {a.out} | 共 {total} 页（含封面 1 页 + 目录 1 页 + 图纸 {total - 2} 页）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
