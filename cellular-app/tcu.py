"""
tcu.py — Travelling Cache Unit
================================
Cache-window local A* re-routing with teardrop safety actuation.
"""

import heapq
import math
import time
import uuid
from typing import Dict, List, Optional, Set, Tuple

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from coverage_extension import extend_route_geojson
from router_core import (
    EDGE_COVERAGE,
    GRAPH,
    NODE_COORDS,
    astar,
    coverage_summary,
    edges_to_geojson,
    effective_penalty,
    haversine_m,
    heuristic,
    nearest_node,
    total_length_m,
)
from safety import evaluate_safety_bubble

router = APIRouter(prefix="/tcu", tags=["TCU"])

SESSION_TTL_S = 3600
ARRIVAL_THRESHOLD_M = 30.0

SESSIONS: Dict[str, dict] = {}


class SessionRequest(BaseModel):
    ox: float
    oy: float
    dx: float
    dy: float
    w: float = Field(default=0.5, ge=0.0, le=1.0)
    cache_radius_m: float = Field(default=500.0, ge=100.0, le=5000.0)
    tick_interval_s: float = Field(default=2.0, ge=1.0, le=30.0)
    teardrop_front_m: float = Field(default=120.0, ge=20.0, le=500.0)
    teardrop_rear_m: float = Field(default=40.0, ge=10.0, le=250.0)
    teardrop_width_m: float = Field(default=60.0, ge=10.0, le=300.0)


class DynamicEdge(BaseModel):
    edge_id: int
    coverage_class: Optional[str] = None
    penalty: Optional[float] = None


class TickRequest(BaseModel):
    session_id: str
    lon: float
    lat: float
    dynamic_edges: List[DynamicEdge] = Field(default_factory=list)


def prune_sessions() -> None:
    cutoff = time.time() - SESSION_TTL_S
    stale = [sid for sid, session in SESSIONS.items() if session["last_tick"] < cutoff]
    for sid in stale:
        del SESSIONS[sid]


def make_circle_geojson(lon: float, lat: float, radius_m: float, steps: int = 64) -> dict:
    coords = []
    cos_lat = max(math.cos(math.radians(lat)), 1e-6)
    for i in range(steps):
        angle = 2 * math.pi * i / steps
        dlat = (radius_m / 111320.0) * math.cos(angle)
        dlon = (radius_m / (111320.0 * cos_lat)) * math.sin(angle)
        coords.append([lon + dlon, lat + dlat])
    coords.append(coords[0])
    return {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [coords]},
        "properties": {"radius_m": radius_m},
    }


def nodes_in_circle(cx: float, cy: float, radius_m: float) -> Set[int]:
    result: Set[int] = set()
    for nid, (nlon, nlat) in NODE_COORDS.items():
        if haversine_m(nlon, nlat, cx, cy) <= radius_m:
            result.add(nid)
    return result


def nearest_node_within(nodes: Set[int], lon: float, lat: float) -> Optional[int]:
    best_id = None
    best_d = float("inf")
    for nid in nodes:
        nlon, nlat = NODE_COORDS[nid]
        d = haversine_m(lon, lat, nlon, nlat)
        if d < best_d:
            best_d = d
            best_id = nid
    return best_id


def find_edge_node(global_nodes: List[int], cx: float, cy: float, radius_m: float) -> Optional[int]:
    edge_node = None
    for nid in global_nodes:
        point = NODE_COORDS.get(nid)
        if point is None:
            continue
        nlon, nlat = point
        if haversine_m(nlon, nlat, cx, cy) <= radius_m:
            edge_node = nid
    return edge_node


def straight_line_geojson(start: Tuple[float, float], end: Tuple[float, float]) -> dict:
    return {
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": [[start[0], start[1]], [end[0], end[1]]]},
        "properties": {},
    }


def global_remainder_geojson(global_nodes: List[int], edge_node_id: Optional[int]) -> dict:
    coords: List[List[float]] = []
    include = edge_node_id is None
    for nid in global_nodes:
        if nid == edge_node_id:
            include = True
        if not include:
            continue
        point = NODE_COORDS.get(nid)
        if point is None:
            continue
        coords.append([point[0], point[1]])

    if len(coords) < 2:
        coords = [coords[0], coords[0]] if coords else [[0, 0], [0, 0]]

    return {
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": coords},
        "properties": {"node_count": max(len(coords) - 1, 0)},
    }


def dynamic_penalty_overrides(dynamic_edges: List[DynamicEdge]) -> Dict[int, float]:
    """
    Update penalties dynamically for edges based on dynamic teardrop evaluation.

    Args:
        dynamic_edges (List[DynamicEdge]): List of dynamic edges with updated penalties.

    Returns:
        Dict[int, float]: Updated penalties for edges.
    """
    updated_penalties = {}
    for edge in dynamic_edges:
        edge_id = edge.edge_id
        penalty = effective_penalty(edge.coverage_class)
        updated_penalties[edge_id] = penalty

        # Debugging output
        print(f"[DEBUG] Updated Edge {edge_id}: Coverage Class = {edge.coverage_class}, Penalty = {penalty}")

    return updated_penalties


def dynamic_class_overrides(dynamic_edges: List[DynamicEdge]) -> Dict[int, str]:
    return {
        edge.edge_id: edge.coverage_class
        for edge in dynamic_edges
        if edge.coverage_class is not None
    }


def coverage_summary_for_edges(edge_ids: List[int], class_overrides: Dict[int, str]) -> Dict[str, float]:
    counts = {"good": 0, "fair": 0, "poor": 0, "none": 0}
    for eid in edge_ids:
        cc = class_overrides.get(eid, EDGE_COVERAGE.get(eid, "none"))
        counts[cc] = counts.get(cc, 0) + 1
    total = len(edge_ids) or 1
    return {k: round(v / total * 100, 1) for k, v in counts.items()}


def estimate_heading_deg(prev_pos: Optional[List[float]], current_pos: List[float], fallback_node_id: Optional[int]) -> float:
    if prev_pos is not None:
        dlon = current_pos[0] - prev_pos[0]
        dlat = current_pos[1] - prev_pos[1]
        if abs(dlon) > 1e-9 or abs(dlat) > 1e-9:
            return math.degrees(math.atan2(dlon, dlat)) % 360

    if fallback_node_id is not None and fallback_node_id in NODE_COORDS:
        nlon, nlat = NODE_COORDS[fallback_node_id]
        dlon = nlon - current_pos[0]
        dlat = nlat - current_pos[1]
        if abs(dlon) > 1e-9 or abs(dlat) > 1e-9:
            return math.degrees(math.atan2(dlon, dlat)) % 360

    return 0.0


def astar_local(
    origin_id: int,
    dest_id: int,
    w: float,
    allowed_nodes: Set[int],
    penalty_overrides: Dict[int, float],
) -> Optional[Tuple[List[int], List[int]]]:
    open_heap: List[Tuple[float, float, int, List[int], List[int]]] = []
    heapq.heappush(open_heap, (0.0, 0.0, origin_id, [], [origin_id]))
    best_g: Dict[int, float] = {origin_id: 0.0}

    while open_heap:
        _f, g, node, edges, nodes = heapq.heappop(open_heap)

        if node == dest_id:
            return edges, nodes

        if g > best_g.get(node, float("inf")):
            continue

        for nbr, eid, length_m, cp in GRAPH.get(node, []):
            if nbr not in allowed_nodes:
                continue
            penalty = penalty_overrides.get(eid, effective_penalty(eid, cp))
            edge_cost = length_m * (1.0 + w * penalty)
            new_g = g + edge_cost
            if new_g < best_g.get(nbr, float("inf")):
                best_g[nbr] = new_g
                h = heuristic(nbr, dest_id)
                heapq.heappush(open_heap, (new_g + h, new_g, nbr, edges + [eid], nodes + [nbr]))

    return None


@router.post("/session")
async def create_session(req: SessionRequest):
    prune_sessions()

    if not NODE_COORDS:
        raise HTTPException(503, "Graph not loaded yet")

    origin_id = nearest_node(req.ox, req.oy, min_degree=1)
    dest_id = nearest_node(req.dx, req.dy, min_degree=1)

    if origin_id is None or dest_id is None:
        raise HTTPException(503, "Graph nodes are unavailable")
    if origin_id == dest_id:
        raise HTTPException(400, "Origin and destination resolve to the same node")

    result = astar(origin_id, dest_id, req.w)
    if result is None:
        raise HTTPException(404, "No global path found")

    edge_ids, node_ids = result
    if not edge_ids or len(node_ids) < 2:
        raise HTTPException(404, "Global path is too short for TCU simulation")

    now = time.time()
    session_id = uuid.uuid4().hex[:8]
    SESSIONS[session_id] = {
        "origin": [req.ox, req.oy],
        "dest": [req.dx, req.dy],
        "dest_node": dest_id,
        "W": req.w,
        "cache_radius_m": req.cache_radius_m,
        "tick_interval_s": req.tick_interval_s,
        "current_tick_s": req.tick_interval_s,
        "teardrop_front_m": req.teardrop_front_m,
        "teardrop_rear_m": req.teardrop_rear_m,
        "teardrop_width_m": req.teardrop_width_m,
        "global_edges": edge_ids,
        "global_nodes": node_ids,
        "tick_count": 0,
        "prev_pos": None,
        "created_at": now,
        "last_tick": now,
    }

    gj = edges_to_geojson(edge_ids, node_ids)
    gj_ext, ext_m = extend_route_geojson(gj, req.ox, req.oy, req.dx, req.dy, req.w)
    graph_len = total_length_m(edge_ids)
    return JSONResponse(
        {
            "session_id": session_id,
            "global_geojson": gj_ext,
            "global_length_m": round(graph_len + ext_m, 2),
            "global_coverage": coverage_summary(edge_ids),
            "cache_radius_m": req.cache_radius_m,
            "tick_interval_s": req.tick_interval_s,
            "node_count": len(node_ids),
            "W": req.w,
            "teardrop": {
                "front_m": req.teardrop_front_m,
                "rear_m": req.teardrop_rear_m,
                "width_m": req.teardrop_width_m,
            },
        }
    )


@router.post("/tick")
async def tick(req: TickRequest):
    prune_sessions()

    session = SESSIONS.get(req.session_id)
    if session is None:
        raise HTTPException(404, f"Session '{req.session_id}' not found")

    cx, cy = req.lon, req.lat
    radius_m = session["cache_radius_m"]
    w = session["W"]
    dest_node = session["dest_node"]
    global_nodes = session["global_nodes"]
    dynamic_edges = req.dynamic_edges

    session["tick_count"] += 1
    session["last_tick"] = time.time()

    dest_lon, dest_lat = NODE_COORDS.get(dest_node, (0.0, 0.0))
    dist_to_dest = haversine_m(cx, cy, dest_lon, dest_lat)
    arrived = dist_to_dest <= ARRIVAL_THRESHOLD_M

    allowed_nodes = nodes_in_circle(cx, cy, radius_m)
    edge_node_id = find_edge_node(global_nodes, cx, cy, radius_m)
    penalty_overrides = dynamic_penalty_overrides(dynamic_edges)
    class_overrides = dynamic_class_overrides(dynamic_edges)

    heading_deg = estimate_heading_deg(session["prev_pos"], [cx, cy], edge_node_id)
    safety = evaluate_safety_bubble(
        lon=cx,
        lat=cy,
        heading_deg=heading_deg,
        base_tick_s=session["tick_interval_s"],
        dynamic_edges=[edge.model_dump() for edge in dynamic_edges],
        front_m=session["teardrop_front_m"],
        rear_m=session["teardrop_rear_m"],
        width_m=session["teardrop_width_m"],
    )
    session["current_tick_s"] = safety["recommended_tick_s"]
    session["prev_pos"] = [cx, cy]

    fallback_end = NODE_COORDS.get(edge_node_id, (dest_lon, dest_lat))
    local_path_geojson = straight_line_geojson((cx, cy), fallback_end)
    local_length_m = round(haversine_m(cx, cy, fallback_end[0], fallback_end[1]), 2)
    local_cov: Dict[str, float] = {}

    snapped_current = nearest_node_within(allowed_nodes, cx, cy) if allowed_nodes else None
    snapped_edge = edge_node_id if edge_node_id in allowed_nodes else None

    if snapped_current is not None and snapped_edge is not None and snapped_current != snapped_edge:
        local_result = astar_local(snapped_current, snapped_edge, w, allowed_nodes, penalty_overrides)
        if local_result is not None:
            local_edges, local_nodes = local_result
            local_path_geojson = edges_to_geojson(local_edges, local_nodes)
            local_length_m = total_length_m(local_edges)
            local_cov = coverage_summary_for_edges(local_edges, class_overrides)
    elif snapped_current is not None and snapped_edge == snapped_current:
        point = NODE_COORDS[snapped_current]
        local_path_geojson = straight_line_geojson((cx, cy), point)
        local_length_m = round(haversine_m(cx, cy, point[0], point[1]), 2)

    remainder = global_remainder_geojson(global_nodes, edge_node_id)
    edge_node_coords = [fallback_end[0], fallback_end[1]]

    return JSONResponse(
        {
            "session_id": req.session_id,
            "tick_count": session["tick_count"],
            "arrived": arrived,
            "current_pos": [cx, cy],
            "dist_to_dest_m": round(dist_to_dest, 1),
            "local_path": local_path_geojson,
            "local_length_m": round(local_length_m, 2),
            "local_coverage": local_cov,
            "global_remainder": remainder,
            "cache_circle": make_circle_geojson(cx, cy, radius_m),
            "edge_node_coords": edge_node_coords,
            "cache_radius_m": radius_m,
            "dynamic_edge_count": len(dynamic_edges),
            "W": w,
            "safety": {
                "teardrop_geojson": safety["teardrop_geojson"],
                "worst_class": safety["worst_class"],
                "tick_multiplier": safety["tick_multiplier"],
                "recommended_tick_s": safety["recommended_tick_s"],
                "heading_deg": safety["heading_deg"],
                "alert": safety["alert"],
                "dynamic_edge_count": safety["dynamic_edge_count"],
                "edges_in_bubble": safety["edges_in_bubble"],
            },
        }
    )


@router.get("/sessions")
async def list_sessions():
    prune_sessions()
    return {
        "count": len(SESSIONS),
        "sessions": [
            {
                "session_id": sid,
                "tick_count": session["tick_count"],
                "W": session["W"],
                "radius_m": session["cache_radius_m"],
                "current_tick_s": session["current_tick_s"],
                "age_s": round(time.time() - session["created_at"], 1),
            }
            for sid, session in SESSIONS.items()
        ],
    }


@router.delete("/session/{session_id}")
async def delete_session(session_id: str):
    session = SESSIONS.pop(session_id, None)
    if session is None:
        raise HTTPException(404, f"Session '{session_id}' not found")
    return {"deleted": session_id, "remaining": len(SESSIONS)}
