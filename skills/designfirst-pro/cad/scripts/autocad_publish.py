"""AutoCAD 原生发布：保存 DWG，重开同一成品，导出 DXF 和逐布局 PDF。"""
import argparse
import hashlib
import locale
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


def find_accoreconsole():
    """自动探测 AutoCAD 无界面命令行 accoreconsole.exe。

    顺序：环境变量 AUTOCAD_CONSOLE -> PATH -> 各盘 Program Files\\Autodesk -> 各盘根目录下的 *CAD* 文件夹。
    设置 EDCAD_DISABLE_AUTOCAD=1 可强制视为未安装。
    """
    if os.environ.get("EDCAD_DISABLE_AUTOCAD") == "1":
        return None
    for candidate in (os.environ.get("AUTOCAD_CONSOLE"), shutil.which("accoreconsole.exe")):
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    if os.name != "nt":
        return None
    drives = [f"{d}:/" for d in "CDEFGH" if Path(f"{d}:/").is_dir()]
    roots = []
    for d in drives:
        roots += [
            Path(d) / "Program Files" / "Autodesk",
            Path(d) / "Program Files (x86)" / "Autodesk",
            Path(d),
        ]
    for root in roots:
        if root.is_dir():
            try:
                matches = sorted(
                    (x for x in root.glob("*/accoreconsole.exe") if "CAD" in x.parent.name.upper()),
                    reverse=True,
                )
            except OSError:
                continue
            if matches:
                return matches[0]
    return None


def publish(source, target, sheets, *, paper="A3", monochrome=False, view=None,
            combined_pdf=None, com_save=False, plot_at_paper_scale=False):
    source, target = Path(source).resolve(), Path(target).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    dxf = target.with_suffix(".dxf")
    pdfs = [target.parent / (s["name"] + ".pdf") for s in sheets]
    republish = source == target and source.suffix.lower() == ".dwg"
    outputs = ([] if republish else [target]) + [dxf, *pdfs]
    if combined_pdf:
        combined_pdf = Path(combined_pdf).resolve()
        outputs.append(combined_pdf)
    if not source.is_file() or target.suffix.lower() != ".dwg" or not sheets:
        raise ValueError("需要有效的输入图纸、输出 DWG 路径和打印布局")
    if len(set(outputs)) != len(outputs) or any(p.exists() for p in outputs):
        raise FileExistsError("请使用全新的输出文件名")
    engine = find_accoreconsole()
    if engine is None:
        raise FileNotFoundError("找不到 accoreconsole.exe，可通过 AUTOCAD_CONSOLE 指定")
    sizes = {"A0": (1189,841), "A1": (841,594), "A2": (594,420), "A3": (420,297)}
    width, height = sizes[paper]
    series = "ISO full bleed" if plot_at_paper_scale else "ISO"
    medias = [
        f"{series} {paper} ({width}.00 x {height}.00 毫米)",
        f"{series} {paper} ({width}.00 x {height}.00 MM)",
    ]
    # Windows 下 AutoCAD accoreconsole 按系统 ANSI 代码页（mbcs，中文版即 cp936）读取 .scr，不受 PYTHONUTF8 影响
    script_encoding = "mbcs" if os.name == "nt" else (locale.getpreferredencoding(False) or "utf-8")
    plot_scale = "1=1" if plot_at_paper_scale else "_F"
    init = ["FILEDIA","0","CMDDIA","0","BACKGROUNDPLOT","0","OSMODE","0","UCSFOLLOW","0",
            "TILEMODE","1","_.UCS","_W","_.PLAN","_W"]

    with TemporaryDirectory(prefix="cad_publish_") as folder:
        def run(step, drawing, commands, expected):
            script = Path(folder) / (step + ".scr")
            script.write_text("\n".join([*commands, "_.QUIT", "_Y", ""]), encoding=script_encoding, errors="replace")
            result = subprocess.run([engine, "/i", drawing, "/s", script], cwd=target.parent,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    timeout=360, creationflags=subprocess.CREATE_NO_WINDOW)
            if result.returncode or not all(p.is_file() and p.stat().st_size for p in expected):
                raise RuntimeError(step + "\n" + result.stdout.decode("utf-16le", "replace")[-6500:])

        if not republish:
            if com_save:
                import win32com.client
                acad = win32com.client.Dispatch("AutoCAD.Application")
                doc = acad.Documents.Open(str(source))
                try:
                    doc.SaveAs(str(target))
                finally:
                    doc.Close(False)
            else:
                zoom = ["_.ZOOM", "_W", *view] if view else ["_.ZOOM", "_E"]
                run("save", source, init + zoom + ["_.SAVEAS", "_2018", f'"{target}"'], [target])
        dwg_hash = hashlib.sha256(target.read_bytes()).digest()
        # The file opened in the second CAD process is the final saved DWG.
        last_error = None
        for attempt, media in enumerate(medias):
            commands = init + ["_.DXFOUT", f'"{dxf}"', "16"]
            for sheet, pdf in zip(sheets, pdfs):
                x1,y1,x2,y2 = sheet["bounds"]
                if not (x1 < x2 and y1 < y2):
                    raise ValueError(f"无效窗口 {sheet}")
                pdf.parent.mkdir(parents=True,exist_ok=True)
                if sheet.get("layout"):
                    commands += ["CTAB", sheet["layout"]]
                commands += ["_.-PLOT","_Y","","DWG To PDF.pc3",media,"_M","_L","_N","_W",
                             f"{x1},{y1}",f"{x2},{y2}",plot_scale,"_C","_Y" if monochrome else "_N",
                             "monochrome.ctb" if monochrome else ".","_Y",
                             *(["_N","_N","_N"] if sheet.get("layout") else ["_W"]),
                             f'"{pdf}"',"_N","_Y"]
            try:
                run(f"publish_{attempt}", target, commands, [dxf,*pdfs])
                last_error = None
                break
            except RuntimeError as exc:
                last_error = exc
                for p in [dxf, *pdfs]:
                    p.unlink(missing_ok=True)
        if last_error is not None:
            raise last_error
        if hashlib.sha256(target.read_bytes()).digest() != dwg_hash:
            raise RuntimeError("DWG 在发布时被改写，需重新发布")
    if combined_pdf:
        from pypdf import PdfReader, PdfWriter
        writer = PdfWriter()
        for pdf in pdfs:
            reader = PdfReader(pdf)
            if len(reader.pages) != 1:
                raise ValueError(f"单布局 PDF 页数错误：{pdf}")
            writer.add_page(reader.pages[0])
        with combined_pdf.open("wb") as out:
            writer.write(out)
    return [target,dxf,*pdfs]


def main(default_view=None):
    import json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("windows", type=Path)
    parser.add_argument("--paper", choices=["A0","A1","A2","A3"], default="A3")
    parser.add_argument("--monochrome", action="store_true")
    parser.add_argument("--pdf", type=Path, help="合并发布的逐页 PDF")
    args = parser.parse_args()
    sheets = json.loads(args.windows.read_text("utf-8-sig"))
    for path in publish(args.source,args.target,sheets,paper=args.paper,monochrome=args.monochrome,
                        view=default_view,combined_pdf=args.pdf):
        print(f"{path}  {path.stat().st_size:,}")


if __name__ == "__main__":
    main()
