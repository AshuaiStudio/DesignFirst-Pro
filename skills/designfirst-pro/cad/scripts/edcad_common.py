"""edcad 公共函数：哈希、回执结构、状态汇总。仅依赖标准库。"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
from pathlib import Path

TOOL_VERSION = "designfirst-pro-2.0.0"
SCHEMA_VERSION = "edcad-0.1"

STATUSES = ["PASS", "FAIL", "NOT_RUN", "REVIEW_REQUIRED", "ERROR", "STALE", "NOT_APPLICABLE"]
# 汇总优先级：越靠前越"坏"
_SEVERITY = ["ERROR", "FAIL", "NOT_RUN", "STALE", "REVIEW_REQUIRED", "PASS", "NOT_APPLICABLE"]

PERSON_CATEGORIES = {"staff", "visitor", "maintenance", "equipment", "evacuation"}
ITEM_CATEGORIES = {"sample", "material", "product", "waste"}
ROUTE_CATEGORIES = PERSON_CATEGORIES | ITEM_CATEGORIES
PERSON_OPENINGS = {"door", "double_door", "roller_door", "opening"}
ITEM_OPENINGS = PERSON_OPENINGS | {"passbox"}
OPENING_TYPES = ITEM_OPENINGS | {"window"}

DEFAULT_CONFLICT_PAIRS = [
    ["waste", "staff"], ["waste", "visitor"], ["waste", "sample"], ["waste", "material"],
    ["waste", "product"], ["visitor", "sample"], ["visitor", "material"], ["visitor", "product"],
    ["sample", "material"],
]


def now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def load_json(path: str | Path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def dump_json(obj, path: str | Path) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def canonical_hash(obj) -> str:
    """对 JSON 对象做规范化哈希：仅格式变化（缩进、键顺序）不改变指纹。"""
    data = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def model_hash(path: str | Path) -> str:
    return canonical_hash(load_json(path))


def file_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def worst(statuses) -> str:
    statuses = list(statuses)
    if not statuses:
        return "NOT_APPLICABLE"
    return min(statuses, key=_SEVERITY.index)


def runtime_identity():
    import platform
    paths = sorted(Path(__file__).parent.glob("*.py"))
    return {"source_sha256": canonical_hash({p.name:file_sha256(p) for p in paths}),
            "platform": platform.platform(), "python": platform.python_version()}


class Receipt:
    """检查回执。每条规则记录适用数、已检数、缺测数，及对象级发现。"""

    def __init__(self, receipt_type: str, inputs: dict):
        self.receipt_type = receipt_type
        self.inputs = inputs
        self.rules: dict[str, dict] = {}
        self.findings: list[dict] = []
        self.measurements: dict = {}

    def rule(self, rid: str, title: str):
        self.rules.setdefault(rid, {"title": title, "applicable": 0, "checked": 0, "missing": 0,
                                    "statuses": [], "note": ""})
        return self.rules[rid]

    def applicable(self, rid: str, n: int = 1):
        self.rules[rid]["applicable"] += n

    def add(self, rid: str, obj: str, status: str, message: str, evidence=None, checked: bool = True):
        assert status in STATUSES, status
        r = self.rules[rid]
        if checked and status not in ("NOT_RUN", "ERROR"):
            r["checked"] += 1
        if status in ("NOT_RUN",):
            r["missing"] += 1
        r["statuses"].append(status)
        if status != "PASS":
            self.findings.append({"rule": rid, "object": obj, "status": status,
                                  "message": message, "evidence": evidence})

    def ok(self, rid: str, obj: str):
        self.add(rid, obj, "PASS", "")

    def note(self, rid: str, text: str):
        self.rules[rid]["note"] = (self.rules[rid]["note"] + " " + text).strip()

    def finalize(self) -> dict:
        rules_out = {}
        for rid, r in self.rules.items():
            sts = r["statuses"]
            if r["applicable"] == 0 and not sts:
                status = "NOT_APPLICABLE"
                if not r["note"]:
                    r["note"] = f"本模型未声明触发“{r['title']}”的对象。"
            else:
                status = worst(sts) if sts else "NOT_RUN"
                # 覆盖不完整不得 PASS
                if status == "PASS" and r["checked"] < r["applicable"]:
                    status = "REVIEW_REQUIRED"
                    r["note"] = (r["note"] + f" 覆盖不完整：适用 {r['applicable']}，已检 {r['checked']}。").strip()
            rules_out[rid] = {"title": r["title"], "status": status, "applicable": r["applicable"],
                              "checked": r["checked"], "missing": r["missing"],
                              "fail": sts.count("FAIL"), "review": sts.count("REVIEW_REQUIRED"),
                              "note": r["note"]}
        summary = {s: 0 for s in STATUSES}
        for v in rules_out.values():
            summary[v["status"]] += 1
        return {
            **runtime_identity(),
            "receipt_type": self.receipt_type,
            "tool_version": TOOL_VERSION,
            "created_at": now_iso(),
            "inputs": self.inputs,
            "overall": worst(v["status"] for v in rules_out.values()),
            "rules": rules_out,
            "summary": summary,
            "findings": self.findings,
            "measurements": self.measurements,
        }


def print_receipt(rec: dict, max_findings: int = 40) -> None:
    print(f"[{rec['receipt_type']}] overall = {rec['overall']}")
    for rid, r in rec["rules"].items():
        extra = f"  ({r['note']})" if r.get("note") else ""
        print(f"  {rid:<4} {r['status']:<16} 适用 {r['applicable']:>3} 已检 {r['checked']:>3}  {r['title']}{extra}")
    shown = [f for f in rec["findings"] if f["status"] != "PASS"][:max_findings]
    if shown:
        print("  发现：")
        for f in shown:
            print(f"   - {f['rule']} {f['status']:<16} {f['object']}: {f['message']}")
