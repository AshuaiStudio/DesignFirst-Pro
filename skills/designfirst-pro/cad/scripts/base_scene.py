"""Map visible base drawing entities into printable vector paths in world coordinates."""

from collections import Counter

from ezdxf import bbox
from ezdxf.path import make_path


def visible(entity, doc):
    layer = doc.layers.get(entity.dxf.layer)
    return not (
        entity.dxf.get("invisible", 0) or layer.is_off() or layer.is_frozen() or not layer.dxf.get("plot", 1)
    )


def import_base(doc, scene):
    layer = "原建-轴网"
    gray = (0.76, 0.78, 0.80)
    counts, ignored = Counter(), Counter()
    source_points, scene_points = [], []
    mapped = Counter()
    expected_primitives = 0

    def walk(entities):
        nonlocal expected_primitives
        for e in entities:
            if not visible(e, doc):
                continue
            kind = e.dxftype()
            if kind == "INSERT":
                walk(e.virtual_entities())
                continue
            before = len(scene.primitives)
            if kind in ("MTEXT", "TEXT"):
                lines = e.plain_text().splitlines()
                pos = e.dxf.insert
                h = e.dxf.char_height if kind == "MTEXT" else e.dxf.height
                angle = e.get_rotation() if kind == "MTEXT" else e.dxf.get("rotation", 0)
                if kind == "TEXT":
                    align, p1, p2 = e.get_placement()
                    pos = p1
                expected_primitives += sum(bool(line) for line in lines)
                for i, line in enumerate(lines):
                    if line:
                        scene.add_text(
                            layer, line, pos.x, pos.y - 1.3 * i * h, h, angle, align="left", rgb=gray
                        )
                        scene_points.append((scene.primitives[-1]["x"], scene.primitives[-1]["y"]))
                        source_points.append((pos.x, pos.y - 1.3 * i * h))
                if not any(lines):
                    continue
            elif kind in ("LINE", "LWPOLYLINE", "POLYLINE", "ARC", "CIRCLE", "ELLIPSE", "SPLINE"):
                path = make_path(e)
                pts = [(v.x, v.y) for v in path.flattening(0.2)]
                if len(pts) < 2:
                    continue
                expected_primitives += 1
                box = bbox.extents([e])
                source_points.extend([tuple(box.extmin)[:2], tuple(box.extmax)[:2]])
                scene.add_polyline(layer, pts, closed=path.is_closed, rgb=gray, width_pt=0.26)
                scene_points.extend(scene.primitives[-1]["pts"])
            else:
                ignored[kind] += 1
                continue
            counts[kind] += 1
            if len(scene.primitives) > before:
                mapped[kind] += 1

    walk(doc.modelspace())

    def limits(pts):
        return (
            [min(x for x, y in pts), min(y for x, y in pts), max(x for x, y in pts), max(y for x, y in pts)]
            if pts
            else []
        )

    a, b = limits(source_points), limits(scene_points)
    delta = max((abs(x - y) for x, y in zip(a, b)), default=0)
    return {
        "source_counts": dict(counts),
        "source_count": sum(counts.values()),
        "scene_primitives": len(scene.primitives),
        "scene_counts": dict(mapped),
        "expected_primitives": expected_primitives,
        "source_bbox": a,
        "scene_bbox": b,
        "max_bbox_delta_mm": delta,
        "ignored_types": dict(ignored),
        "equivalent": not ignored
        and delta <= 1
        and counts == mapped
        and len(scene.primitives) == expected_primitives,
    }
