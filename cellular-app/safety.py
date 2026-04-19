"""
safety.py — Teardrop Safety Bubble
====================================
Inspired by Harman US patent on coverage-aware speed actuation.

The teardrop shape extends further ahead of the vehicle than behind,
scanning for coverage degradation on the upcoming route.

Logic:
  1. Build teardrop polygon around current position + heading
  2. Find all edges whose midpoint falls inside the teardrop
  3. Score the teardrop: worst coverage class touching the boundary
  4. Map score → tick interval multiplier (speed actuation)
  5. Return: teardrop GeoJSON, worst class, recommended tick interval

Tick interval actuation:
  good boundary  → fast ticks  (base interval, e.g. 2s)
  fair boundary  → medium ticks (base × 1.5)
  poor boundary  → slow ticks  (base × 2.5)
  none boundary  → very slow   (base × 4.0)
"""

import math
from typing import List, Tuple, Optional, Dict

from router_core import (
    EDGE_GEOM,
    EDGE_COVERAGE,
)

# ── constants ─────────────────────────────────────────────────────────────────

# How far ahead the teardrop extends (metres)
TEARDROP_FRONT_M = 120.0

# How far behind the teardrop extends (metres)
TEARDROP_REAR_M  = 40.0

# Width of teardrop at its widest point (metres)
TEARDROP_WIDTH_M = 60.0

# Tick multipliers per worst coverage class touching teardrop boundary
TICK_MULTIPLIERS: Dict[str, float] = {
    "good": 1.0,
    "fair": 1.5,
    "poor": 2.5,
    "none": 4.0,
}

COVERAGE_PENALTIES: Dict[str, float] = {
    "good": 0.0,
    "fair": 1.0,
    "poor": 2.5,
    "none": 6.0,
}

# Coverage penalty order (worst = highest index)
COVERAGE_ORDER = ["good", "fair", "poor", "none"]


# ── geometry ──────────────────────────────────────────────────────────────────

def _offset_point(lon: float, lat: float,
                  bearing_deg: float,
                  distance_m: float) -> Tuple[float, float]:
    """
    Move from (lon, lat) by distance_m in bearing_deg direction.
    Returns new (lon, lat).
    """
    R = 6_371_000
    bearing = math.radians(bearing_deg)
    lat1 = math.radians(lat)
    lon1 = math.radians(lon)
    d_over_r = distance_m / R

    lat2 = math.asin(
        math.sin(lat1) * math.cos(d_over_r) +
        math.cos(lat1) * math.sin(d_over_r) * math.cos(bearing)
    )
    lon2 = lon1 + math.atan2(
        math.sin(bearing) * math.sin(d_over_r) * math.cos(lat1),
        math.cos(d_over_r) - math.sin(lat1) * math.sin(lat2)
    )
    return math.degrees(lon2), math.degrees(lat2)


def build_teardrop(lon: float, lat: float,
                   heading_deg: float,
                   front_m: float  = TEARDROP_FRONT_M,
                   rear_m: float   = TEARDROP_REAR_M,
                   width_m: float  = TEARDROP_WIDTH_M,
                   steps: int      = 32) -> List[List[float]]:
    """
    Build a teardrop polygon around (lon, lat) pointing in heading_deg.

    The teardrop is an ellipse that is:
      - elongated in the forward direction (front_m)
      - compressed in the rear direction (rear_m)
      - width_m wide at the midpoint

    Returns list of [lon, lat] coordinates (closed ring).
    """
    coords = []
    for i in range(steps):
        angle_deg = (360 / steps) * i
        angle_rad = math.radians(angle_deg)

        # Parametric teardrop: sin curve controls front/rear asymmetry
        # forward half (cos > 0) uses front_m, rear half uses rear_m
        cos_a = math.cos(angle_rad)
        sin_a = math.sin(angle_rad)

        if cos_a >= 0:
            radial = front_m * cos_a
        else:
            radial = rear_m * abs(cos_a)

        lateral = (width_m / 2) * sin_a

        # Convert radial (forward) + lateral (sideways) to bearing + distance
        fwd_bearing  = heading_deg
        side_bearing = heading_deg + 90

        fwd_lon, fwd_lat   = _offset_point(lon, lat, fwd_bearing,  radial)
        final_lon, final_lat = _offset_point(fwd_lon, fwd_lat, side_bearing, lateral)

        coords.append([final_lon, final_lat])

    coords.append(coords[0])  # close ring
    return coords


def point_in_teardrop_ring(px: float, py: float,
                            ring: List[List[float]]) -> bool:
    """
    Ray-casting point-in-polygon test.
    """
    n = len(ring)
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def distance_to_ring_m(px: float, py: float, ring: List[List[float]]) -> float:
    """
    Cheap local planar approximation of point-to-ring distance in metres.
    Good enough for the small teardrop dimensions we use.
    """
    lat_scale = 111320.0
    lon_scale = lat_scale * max(math.cos(math.radians(py)), 1e-6)
    x = px * lon_scale
    y = py * lat_scale
    best = float("inf")

    for i in range(1, len(ring)):
        x1 = ring[i - 1][0] * lon_scale
        y1 = ring[i - 1][1] * lat_scale
        x2 = ring[i][0] * lon_scale
        y2 = ring[i][1] * lat_scale
        dx = x2 - x1
        dy = y2 - y1
        seg_len_sq = dx * dx + dy * dy
        if seg_len_sq == 0:
            proj_x, proj_y = x1, y1
        else:
            t = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / seg_len_sq))
            proj_x = x1 + t * dx
            proj_y = y1 + t * dy
        dist = math.hypot(x - proj_x, y - proj_y)
        if dist < best:
            best = dist

    return best


# ── edge scanning ─────────────────────────────────────────────────────────────

def edges_in_teardrop(
    teardrop_ring: List[List[float]],
    edge_class_overrides: Optional[Dict[int, str]] = None,
) -> List[Tuple[int, str, bool]]:
    """
    Find all edges whose midpoint falls inside the teardrop.
    Returns list of (edge_id, coverage_class, touches_boundary).
    """
    edge_class_overrides = edge_class_overrides or {}
    results = []
    for eid, coords in EDGE_GEOM.items():
        if not coords:
            continue
        mid = coords[len(coords) // 2]
        if point_in_teardrop_ring(mid[0], mid[1], teardrop_ring):
            cc = edge_class_overrides.get(eid, EDGE_COVERAGE.get(eid, "none"))
            touches_boundary = distance_to_ring_m(mid[0], mid[1], teardrop_ring) <= 18.0
            results.append((eid, cc, touches_boundary))
    return results


def worst_coverage(edge_classes: List[Tuple[int, str, bool]]) -> str:
    """Return the worst coverage class, prioritizing edges touching the boundary."""
    if not edge_classes:
        return "good"

    boundary_edges = [entry for entry in edge_classes if entry[2]]
    if boundary_edges:
        edge_classes = boundary_edges

    worst_idx = 0
    for _, cc, _ in edge_classes:
        idx = COVERAGE_ORDER.index(cc) if cc in COVERAGE_ORDER else 0
        if idx > worst_idx:
            worst_idx = idx
    return COVERAGE_ORDER[worst_idx]


def edge_penalty_overrides(dynamic_edges: List[dict]) -> Dict[int, float]:
    overrides: Dict[int, float] = {}
    for edge in dynamic_edges:
        if "edge_id" not in edge:
            continue
        eid = int(edge["edge_id"])
        if "coverage_class" in edge:
            overrides[eid] = COVERAGE_PENALTIES.get(str(edge["coverage_class"]), 6.0)
        elif "penalty" in edge:
            overrides[eid] = float(edge["penalty"])
    return overrides


def edge_class_overrides(dynamic_edges: List[dict]) -> Dict[int, str]:
    overrides: Dict[int, str] = {}
    for edge in dynamic_edges:
        if "edge_id" in edge and "coverage_class" in edge:
            overrides[int(edge["edge_id"])] = str(edge["coverage_class"])
    return overrides


# ── heading estimation ────────────────────────────────────────────────────────

def estimate_heading(prev: Optional[List[float]],
                     current: List[float]) -> float:
    """
    Estimate heading in degrees from prev to current position.
    Falls back to 0 (north) if no previous position.
    """
    if prev is None:
        return 0.0
    dlon = current[0] - prev[0]
    dlat = current[1] - prev[1]
    if abs(dlon) < 1e-9 and abs(dlat) < 1e-9:
        return 0.0
    heading = math.degrees(math.atan2(dlon, dlat)) % 360
    return heading


# ── main API ──────────────────────────────────────────────────────────────────

def evaluate_safety_bubble(
    lon: float,
    lat: float,
    heading_deg: float,
    base_tick_s: float,
    dynamic_edges: Optional[List[dict]] = None,
    front_m: float  = TEARDROP_FRONT_M,
    rear_m: float   = TEARDROP_REAR_M,
    width_m: float  = TEARDROP_WIDTH_M,
) -> dict:
    """
    Full safety bubble evaluation.

    Returns:
      teardrop_geojson  — GeoJSON Feature (Polygon)
      edges_in_bubble   — list of {edge_id, coverage_class}
      worst_class       — worst coverage class touching teardrop
      tick_multiplier   — recommended multiplier for tick interval
      recommended_tick_s— base_tick_s × multiplier
      heading_deg       — heading used
      alert             — bool, True if any degraded coverage in bubble
    """
    dynamic_edges = dynamic_edges or []
    ring = build_teardrop(lon, lat, heading_deg, front_m, rear_m, width_m)
    class_overrides = edge_class_overrides(dynamic_edges)
    edge_list = edges_in_teardrop(ring, class_overrides)
    worst = worst_coverage(edge_list)
    multiplier = TICK_MULTIPLIERS.get(worst, 1.0)
    recommended = round(base_tick_s * multiplier, 1)
    penalty_overrides = edge_penalty_overrides(dynamic_edges)
    active_dynamic_count = sum(1 for eid, _, _ in edge_list if eid in penalty_overrides)

    teardrop_geojson = {
        "type": "Feature",
        "geometry": {
            "type": "Polygon",
            "coordinates": [ring]
        },
        "properties": {
            "worst_class":    worst,
            "multiplier":     multiplier,
            "recommended_tick_s": recommended,
            "edge_count":     len(edge_list),
            "dynamic_edge_count": active_dynamic_count,
            "heading_deg":    heading_deg,
        }
    }

    return {
        "teardrop_geojson":    teardrop_geojson,
        "edges_in_bubble":     [
            {"edge_id": e, "coverage_class": c, "touches_boundary": touches}
            for e, c, touches in edge_list
        ],
        "worst_class":         worst,
        "tick_multiplier":     multiplier,
        "recommended_tick_s":  recommended,
        "heading_deg":         heading_deg,
        "dynamic_edge_count":  active_dynamic_count,
        "alert":               worst not in ("good",),
    }


# Add a function to adjust the teardrop shape to follow the path and contain the car
def adjust_teardrop_to_path(car_position: Tuple[float, float], path: List[Tuple[float, float]],
                            front_distance: float, rear_distance: float, width: float) -> dict:
    """
    Adjust the teardrop shape to follow the path and ensure it contains the car.

    Args:
        car_position (Tuple[float, float]): Current position of the car (longitude, latitude).
        path (List[Tuple[float, float]]): List of coordinates representing the path.
        front_distance (float): Distance the teardrop extends ahead of the car.
        rear_distance (float): Distance the teardrop extends behind the car.
        width (float): Maximum width of the teardrop.

    Returns:
        dict: GeoJSON representation of the adjusted teardrop.
    """
    from shapely.geometry import Point, LineString, Polygon

    # Create a LineString from the path
    path_line = LineString(path)

    # Create a buffer around the path to represent the teardrop
    teardrop_buffer = path_line.buffer(width / 2, cap_style=2, join_style=2)

    # Create a circle around the car position to ensure it is contained
    car_circle = Point(car_position).buffer(rear_distance)

    # Combine the path buffer and car circle
    adjusted_teardrop = teardrop_buffer.union(car_circle)

    # Convert to GeoJSON
    return adjusted_teardrop.__geo_interface__


# Integrate the adjust_teardrop_to_path function into the existing teardrop logic
def create_dynamic_teardrop(car_position: Tuple[float, float], path: List[Tuple[float, float]]) -> dict:
    """
    Create a dynamic teardrop shape that follows the path and contains the car.

    Args:
        car_position (Tuple[float, float]): Current position of the car (longitude, latitude).
        path (List[Tuple[float, float]]): List of coordinates representing the path.

    Returns:
        dict: GeoJSON representation of the dynamic teardrop.
    """
    # Use the adjust_teardrop_to_path function to create the teardrop
    return adjust_teardrop_to_path(
        car_position=car_position,
        path=path,
        front_distance=TEARDROP_FRONT_M,
        rear_distance=TEARDROP_REAR_M,
        width=TEARDROP_WIDTH_M
    )

# Example integration of create_dynamic_teardrop into the teardrop logic

def dynamic_teardrop_logic(car_position: Tuple[float, float], path: List[Tuple[float, float]]):
    """
    Integrate the dynamic teardrop creation into the existing logic.

    Args:
        car_position (Tuple[float, float]): Current position of the car (longitude, latitude).
        path (List[Tuple[float, float]]): List of coordinates representing the path.

    Returns:
        dict: GeoJSON representation of the dynamic teardrop.
    """
    # Generate the dynamic teardrop
    dynamic_teardrop = create_dynamic_teardrop(car_position, path)

    # Example: Use the dynamic teardrop in the existing logic
    print("Dynamic teardrop created:", dynamic_teardrop)

    # Return the dynamic teardrop for further use
    return dynamic_teardrop

# Example usage
# Replace with actual car position and path data
# car_position = (77.5946, 12.9716)  # Example: Bangalore coordinates
# path = [(77.5946, 12.9716), (77.5950, 12.9720), (77.5960, 12.9730)]
# dynamic_teardrop_logic(car_position, path)

def _evaluate_worst_coverage(teardrop_geojson: dict) -> str:
    """
    Evaluate the worst coverage class touching the teardrop boundary.

    Args:
        teardrop_geojson (dict): GeoJSON representation of the teardrop.

    Returns:
        str: Worst coverage class ("good", "fair", "poor", "none").
    """
    # Placeholder logic: Replace with actual evaluation of coverage classes
    # Example: Iterate through edges and find the worst coverage class
    worst_coverage = "none"
    for edge_id, edge_geom in EDGE_GEOM.items():
        if edge_geom.intersects(teardrop_geojson):
            coverage_class = EDGE_COVERAGE.get(edge_id, "none")
            if COVERAGE_ORDER.index(coverage_class) > COVERAGE_ORDER.index(worst_coverage):
                worst_coverage = coverage_class

    return worst_coverage

# Update evaluate_teardrop_safety to use the new function
def evaluate_teardrop_safety(car_position: Tuple[float, float], path: List[Tuple[float, float]]) -> Tuple[dict, str, float]:
    """
    Evaluate the safety of the teardrop shape based on the car's position and path.

    Args:
        car_position (Tuple[float, float]): Current position of the car (longitude, latitude).
        path (List[Tuple[float, float]]): List of coordinates representing the path.

    Returns:
        Tuple[dict, str, float]:
            - GeoJSON representation of the teardrop.
            - Worst coverage class touching the teardrop boundary.
            - Recommended tick interval multiplier.
    """
    # Generate the dynamic teardrop
    teardrop_geojson = create_dynamic_teardrop(car_position, path)

    # Evaluate the worst coverage class touching the teardrop boundary
    worst_coverage_class = _evaluate_worst_coverage(teardrop_geojson)

    # Map the worst coverage class to a tick interval multiplier
    tick_multiplier = TICK_MULTIPLIERS.get(worst_coverage_class, 4.0)

    # Debugging outputs
    print("[DEBUG] Car Position:", car_position)
    print("[DEBUG] Path:", path)
    print("[DEBUG] Teardrop GeoJSON:", teardrop_geojson)
    print("[DEBUG] Worst Coverage Class:", worst_coverage_class)
    print("[DEBUG] Tick Multiplier:", tick_multiplier)

    return teardrop_geojson, worst_coverage_class, tick_multiplier

# Example usage
if __name__ == "__main__":
    car_position = (77.5946, 12.9716)  # Example: Bangalore coordinates
    path = [(77.5946, 12.9716), (77.5950, 12.9720), (77.5960, 12.9730)]

    teardrop_geojson, worst_class, tick_multiplier = evaluate_teardrop_safety(car_position, path)

    print("Teardrop GeoJSON:", teardrop_geojson)
    print("Worst Coverage Class:", worst_class)
    print("Recommended Tick Multiplier:", tick_multiplier)
