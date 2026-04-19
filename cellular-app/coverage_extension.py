"""
Extend graph routes to exact click coordinates off the OSM extract.

When W > 0, picks among a few candidate off-graph polylines (straight + mild
doglegs) using the trained length-based coverage model to score each segment,
mirroring router cost: lower is better for sum(seg_m * (1 + W * (1 - p))).

Torch is optional: if missing or no checkpoint, falls back to straight segments.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from router_core import haversine_m

try:
    import torch
    import torch.nn as nn
except ImportError:  # pragma: no cover
    torch = None
    nn = None


if nn is not None:

    class CoverageModel(nn.Module):
        """Must match models/train_coverage_model.py."""

        def __init__(self, input_size: int):
            super().__init__()
            self.fc = nn.Sequential(
                nn.Linear(input_size, 128),
                nn.ReLU(),
                nn.Linear(128, 64),
                nn.ReLU(),
                nn.Linear(64, 1),
                nn.Sigmoid(),
            )

        def forward(self, x):
            return self.fc(x)

else:  # pragma: no cover

    class CoverageModel:  # type: ignore
        pass


_MODEL: Optional[CoverageModel] = None
_INPUT_SIZE: Optional[int] = None
_LOAD_ATTEMPTED = False


def _default_checkpoint() -> Path:
    return Path(__file__).resolve().parent.parent / "models" / "trained_model.pth"


def is_coverage_model_loaded() -> bool:
    ensure_coverage_model_loaded()
    return _MODEL is not None


def ensure_coverage_model_loaded() -> None:
    global _MODEL, _INPUT_SIZE, _LOAD_ATTEMPTED
    if _LOAD_ATTEMPTED:
        return
    _LOAD_ATTEMPTED = True
    if torch is None or nn is None:
        return
    path = os.getenv("COVERAGE_MODEL_PATH", "")
    ckpt = Path(path) if path else _default_checkpoint()
    if not ckpt.is_file():
        return
    try:
        try:
            data = torch.load(ckpt, map_location="cpu", weights_only=False)
        except TypeError:
            data = torch.load(ckpt, map_location="cpu")
        inp = int(data.get("input_size", 1))
        m = CoverageModel(inp)
        m.load_state_dict(data["model_state_dict"])
        m.eval()
        _MODEL = m
        _INPUT_SIZE = inp
    except Exception:
        _MODEL = None
        _INPUT_SIZE = None


def _model_scores_for_deg_lengths(lengths_deg: List[float]) -> List[float]:
    if not lengths_deg or _MODEL is None or _INPUT_SIZE is None or torch is None:
        return [0.5] * len(lengths_deg)
    feats = []
    for L in lengths_deg:
        row = [L] * _INPUT_SIZE
        feats.append(row)
    with torch.no_grad():
        t = torch.tensor(feats, dtype=torch.float32)
        out = _MODEL(t).squeeze(-1).tolist()
    if isinstance(out, float):
        return [float(out)]
    return [float(x) for x in out]


def _densify_segment(
    lon1: float, lat1: float, lon2: float, lat2: float, step_m: float
) -> List[List[float]]:
    d = haversine_m(lon1, lat1, lon2, lat2)
    if d < 1.0:
        return [[lon1, lat1], [lon2, lat2]]
    n = max(1, int(math.ceil(d / max(step_m, 5.0))))
    out: List[List[float]] = []
    for i in range(n + 1):
        t = i / n
        out.append([lon1 + t * (lon2 - lon1), lat1 + t * (lat2 - lat1)])
    return out


def _polyline_from_waypoints(waypoints: Sequence[Tuple[float, float]], step_m: float) -> List[List[float]]:
    pts: List[List[float]] = []
    for i in range(len(waypoints) - 1):
        lon1, lat1 = waypoints[i]
        lon2, lat2 = waypoints[i + 1]
        seg = _densify_segment(lon1, lat1, lon2, lat2, step_m)
        if pts:
            pts.extend(seg[1:])
        else:
            pts.extend(seg)
    return pts


def _segment_lengths_deg(coords: List[List[float]]) -> List[float]:
    lengths: List[float] = []
    for i in range(len(coords) - 1):
        lon1, lat1 = coords[i]
        lon2, lat2 = coords[i + 1]
        lengths.append(math.hypot(lon2 - lon1, lat2 - lat1))
    return lengths


def _extension_cost(coords: List[List[float]], w: float) -> float:
    if len(coords) < 2:
        return 0.0
    lengths_deg = _segment_lengths_deg(coords)
    ps = _model_scores_for_deg_lengths(lengths_deg)
    cost = 0.0
    for i in range(len(coords) - 1):
        lon1, lat1 = coords[i]
        lon2, lat2 = coords[i + 1]
        seg_m = haversine_m(lon1, lat1, lon2, lat2)
        p = ps[i] if i < len(ps) else 0.5
        cost += seg_m * (1.0 + w * (1.0 - p))
    return cost


def _dogleg_waypoint(
    sx: float, sy: float, ex: float, ey: float, offset_m: float, sign: float
) -> Tuple[float, float]:
    """sign +1 or -1 for left/right relative to chord direction (approximate)."""
    mx = sx + 0.35 * (ex - sx)
    my = sy + 0.35 * (ey - sy)
    vx, vy = (ex - sx), (ey - sy)
    h = math.hypot(vx, vy)
    if h < 1e-8:
        return mx, my
    px, py = -vy / h, vx / h
    cos_lat = max(math.cos(math.radians(my)), 1e-6)
    mx2 = mx + sign * offset_m * px / (111320.0 * cos_lat)
    my2 = my + sign * offset_m * py / 111320.0
    return mx2, my2


def _candidate_chains(
    sx: float, sy: float, ex: float, ey: float, offset_m: float
) -> List[List[Tuple[float, float]]]:
    return [
        [(sx, sy), (ex, ey)],
        [(sx, sy), _dogleg_waypoint(sx, sy, ex, ey, offset_m, +1.0), (ex, ey)],
        [(sx, sy), _dogleg_waypoint(sx, sy, ex, ey, offset_m, -1.0), (ex, ey)],
    ]


def _best_offgraph_chain(
    sx: float, sy: float, ex: float, ey: float, w: float, step_m: float, offset_m: float = 85.0
) -> List[List[float]]:
    if haversine_m(sx, sy, ex, ey) < 2.0:
        return [[sx, sy], [ex, ey]]
    best_cost = float("inf")
    best_coords: List[List[float]] = []
    for waypoints in _candidate_chains(sx, sy, ex, ey, offset_m):
        coords = _polyline_from_waypoints(waypoints, step_m)
        c = _extension_cost(coords, w)
        if c < best_cost:
            best_cost = c
            best_coords = coords
    return best_coords


def _merge_prepend(main: List[List[float]], prepend: List[List[float]]) -> List[List[float]]:
    if not prepend:
        return main
    if not main:
        return prepend
    if haversine_m(prepend[-1][0], prepend[-1][1], main[0][0], main[0][1]) < 3.0:
        return prepend[:-1] + main
    return prepend + main


def _merge_append(main: List[List[float]], append: List[List[float]]) -> List[List[float]]:
    if not append:
        return main
    if not main:
        return append
    if haversine_m(main[-1][0], main[-1][1], append[0][0], append[0][1]) < 3.0:
        return main + append[1:]
    return main + append


def extend_route_geojson(
    feature: dict,
    ox: float,
    oy: float,
    dx: float,
    dy: float,
    w: float,
    join_threshold_m: float = 22.0,
    step_m: float = 45.0,
) -> Tuple[dict, float]:
    """
    Mutates a copy of the route Feature to reach (ox,oy) and (dx,dy) when snaps
    miss those clicks. Returns (feature, extra_length_m beyond graph geometry).
    """
    ensure_coverage_model_loaded()
    geom = feature.get("geometry") or {}
    coords = [list(c) for c in geom.get("coordinates") or []]
    if len(coords) < 2:
        return feature, 0.0

    orig_len_m = _polyline_length_m(coords)
    fx, fy = coords[0][0], coords[0][1]
    lx, ly = coords[-1][0], coords[-1][1]

    if haversine_m(ox, oy, fx, fy) > join_threshold_m:
        pre = _best_offgraph_chain(ox, oy, fx, fy, w, step_m)
        coords = _merge_prepend(coords, pre)

    lx, ly = coords[-1][0], coords[-1][1]
    if haversine_m(lx, ly, dx, dy) > join_threshold_m:
        app = _best_offgraph_chain(lx, ly, dx, dy, w, step_m)
        coords = _merge_append(coords, app)

    out = dict(feature)
    out["geometry"] = {"type": "LineString", "coordinates": coords}
    out.setdefault("properties", {})
    new_len_m = _polyline_length_m(coords)
    return out, max(0.0, round(new_len_m - orig_len_m, 2))


def _polyline_length_m(coords: List[List[float]]) -> float:
    if len(coords) < 2:
        return 0.0
    s = 0.0
    for i in range(len(coords) - 1):
        s += haversine_m(coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1])
    return round(s, 2)
