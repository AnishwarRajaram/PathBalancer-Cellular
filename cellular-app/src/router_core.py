import heapq
import json
import math
from datetime import datetime
from typing import Dict, List, Optional, Tuple


NODE_COORDS: Dict[int, Tuple[float, float]] = {}
GRAPH: Dict[int, List[Tuple[int, int, float, float]]] = {}
EDGE_COVERAGE: Dict[int, str] = {}
EDGE_GEOM: Dict[int, List[List[float]]] = {}
EDGE_LENGTH: Dict[int, float] = {}

DYNAMIC_OVERRIDES: Dict[int, float] = {}
LIVE_ZONES: List[dict] = []

HOUR_MULTIPLIERS = {
    range(8, 10): 1.4,
    range(17, 20): 1.5,
    range(0, 6): 0.7,
}


async def build_graph(pool) -> None:
    async with pool.acquire() as conn:
        vertex_rows = await conn.fetch(
            "SELECT id, ST_X(geom) AS lon, ST_Y(geom) AS lat FROM ways_vertices_pgr"
        )
        for r in vertex_rows:
            NODE_COORDS[r["id"]] = (r["lon"], r["lat"])

        edge_rows = await conn.fetch(
            """
            SELECT
                id,
                source,
                target,
                length_m,
                coverage_class,
                coverage_penalty,
                ST_AsGeoJSON(geom) AS geom_json
            FROM ways_split
            WHERE source IS NOT NULL AND target IS NOT NULL
            """
        )

        for r in edge_rows:
            eid = r["id"]
            src = r["source"]
            tgt = r["target"]
            length = float(r["length_m"] or 1.0)
            cp = float(r["coverage_penalty"] or 0.0)
            cc = r["coverage_class"] or "none"

            EDGE_COVERAGE[eid] = cc
            EDGE_LENGTH[eid] = length
            EDGE_GEOM[eid] = json.loads(r["geom_json"])["coordinates"]

            GRAPH.setdefault(src, []).append((tgt, eid, length, cp))
            GRAPH.setdefault(tgt, []).append((src, eid, length, cp))

    print(f"[graph] {len(NODE_COORDS)} vertices, {len(EDGE_GEOM)} edges loaded")


def time_multiplier() -> float:
    hour = datetime.now().hour
    for r, mult in HOUR_MULTIPLIERS.items():
        if hour in r:
            return mult
    return 1.0


def haversine_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    r = 6_371_000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def zone_penalty_for_edge(eid: int) -> float:
    coords = EDGE_GEOM.get(eid, [])
    if not coords:
        return 0.0
    mid = coords[len(coords) // 2]
    for zone in LIVE_ZONES:
        d = haversine_m(mid[0], mid[1], zone["lon"], zone["lat"])
        if d <= zone["radius_m"]:
            return zone["penalty"]
    return 0.0


def effective_penalty(eid: int, base_penalty: float) -> float:
    if eid in DYNAMIC_OVERRIDES:
        return DYNAMIC_OVERRIDES[eid]
    zone_p = zone_penalty_for_edge(eid)
    base = max(base_penalty, zone_p)
    return base * time_multiplier()


def heuristic(node_id: int, goal_id: int) -> float:
    lon1, lat1 = NODE_COORDS[node_id]
    lon2, lat2 = NODE_COORDS[goal_id]
    return haversine_m(lon1, lat1, lon2, lat2)


def nearest_node(lon: float, lat: float, min_degree: int = 2) -> int:
    best_id, best_d = None, float("inf")
    for nid, (nlon, nlat) in NODE_COORDS.items():
        if len(GRAPH.get(nid, [])) < min_degree:
            continue
        d = haversine_m(lon, lat, nlon, nlat)
        if d < best_d:
            best_d, best_id = d, nid

    if best_id is None:
        for nid, (nlon, nlat) in NODE_COORDS.items():
            d = haversine_m(lon, lat, nlon, nlat)
            if d < best_d:
                best_d, best_id = d, nid

    return best_id


def astar(origin_id: int, dest_id: int, w: float) -> Optional[tuple]:
    open_heap: List[Tuple[float, float, int, List[int], List[int]]] = []
    heapq.heappush(open_heap, (0.0, 0.0, origin_id, [], [origin_id]))
    best_g: Dict[int, float] = {origin_id: 0.0}

    while open_heap:
        f, g, node, edges, nodes = heapq.heappop(open_heap)

        if node == dest_id:
            return edges, nodes

        if g > best_g.get(node, float("inf")):
            continue

        for nbr, eid, length_m, cp in GRAPH.get(node, []):
            edge_cost = length_m * (1.0 + w * effective_penalty(eid, cp))
            new_g = g + edge_cost
            if new_g < best_g.get(nbr, float("inf")):
                best_g[nbr] = new_g
                h = heuristic(nbr, dest_id)
                heapq.heappush(open_heap, (new_g + h, new_g, nbr, edges + [eid], nodes + [nbr]))

    return None


def edges_to_geojson(edge_ids: List[int], path_nodes: List[int]) -> dict:
    coords: List[List[float]] = []
    for eid in edge_ids:
        seg = EDGE_GEOM.get(eid, [])
        if not seg:
            continue
        if not coords:
            coords.extend(seg)
        else:
            last = coords[-1]
            dist_forward = abs(seg[0][0] - last[0]) + abs(seg[0][1] - last[1])
            dist_reverse = abs(seg[-1][0] - last[0]) + abs(seg[-1][1] - last[1])
            if dist_reverse < dist_forward:
                coords.extend(list(reversed(seg))[1:])
            else:
                coords.extend(seg[1:])
    return {
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": coords},
        "properties": {},
    }


def coverage_summary(edge_ids: List[int]) -> Dict[str, float]:
    counts = {"good": 0, "fair": 0, "poor": 0, "none": 0}
    for eid in edge_ids:
        cc = EDGE_COVERAGE.get(eid, "none")
        counts[cc] = counts.get(cc, 0) + 1
    total = len(edge_ids) or 1
    return {k: round(v / total * 100, 1) for k, v in counts.items()}


def total_length_m(edge_ids: List[int]) -> float:
    return round(sum(EDGE_LENGTH.get(eid, 0.0) for eid in edge_ids), 2)
