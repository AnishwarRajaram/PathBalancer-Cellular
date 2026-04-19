"""
Cellular Coverage A* Routing Backend — v3.0.0
===============================================
f(n) = g(n) + h(n) + W * effective_penalty(n) * length(n)

W=0.0  ->  pure shortest path
W=0.5  ->  balanced
W=1.0  ->  strongly prefers good-coverage roads

Modules:
  router_core.py  — graph state, A*, helpers
  tcu.py          — cache-window local rerouting
  safety.py       — teardrop safety bubble + speed actuation

Run:
    pip install fastapi uvicorn asyncpg pydantic
    uvicorn main:app --reload --port 8000
"""

import os
import asyncio
from typing import Optional

import asyncpg
from fastapi import FastAPI, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from coverage_extension import ensure_coverage_model_loaded, extend_route_geojson, is_coverage_model_loaded
from router_core import (
    NODE_COORDS, GRAPH, EDGE_GEOM,
    DYNAMIC_OVERRIDES, LIVE_ZONES,
    astar, build_graph, coverage_summary,
    edges_to_geojson, nearest_node,
    time_multiplier, total_length_m,
)

# ── config ─────────────────────────────────────────────────────────────────────
DB_DSN = os.getenv(
    "DATABASE_URL",
    "postgresql://rajaramthiyagarajan@localhost:5432/cellular_simulation"
)
DEFAULT_W = float(os.getenv("W", "0.5"))

# ── app ────────────────────────────────────────────────────────────────────────
app = FastAPI(title="Coverage Router", version="3.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

pool: Optional[asyncpg.Pool] = None


@app.on_event("startup")
async def startup():
    global pool
    pool = await asyncpg.create_pool(DB_DSN, min_size=2, max_size=10)
    await build_graph(pool)
    ensure_coverage_model_loaded()


@app.on_event("shutdown")
async def shutdown():
    await pool.close()


# ── models ─────────────────────────────────────────────────────────────────────
class OverrideRequest(BaseModel):
    edge_id: int
    penalty: float
    ttl_seconds: int = 300


class ZoneRequest(BaseModel):
    lon: float
    lat: float
    radius_m: float
    penalty: float
    ttl_seconds: int = 600


# ── endpoints ──────────────────────────────────────────────────────────────────
@app.get("/health")
async def health():
    return {
        "status":           "ok",
        "vertices":         len(NODE_COORDS),
        "edges":            len(EDGE_GEOM),
        "default_W":        DEFAULT_W,
        "active_zones":     len(LIVE_ZONES),
        "active_overrides": len(DYNAMIC_OVERRIDES),
        "time_multiplier":  time_multiplier(),
        "coverage_model_loaded": is_coverage_model_loaded(),
    }


@app.get("/snap")
async def snap_point(
    lon: float = Query(...),
    lat: float = Query(...),
    min_degree: int = Query(2),
):
    if not NODE_COORDS:
        raise HTTPException(503, "Graph not loaded yet")

    node_id = nearest_node(lon, lat, min_degree=min_degree)
    node_coords = NODE_COORDS.get(node_id)
    if node_coords is None:
        raise HTTPException(404, "No snapped node found")

    degree = len(GRAPH.get(node_id, []))
    snap_distance_m = 0.0
    if node_coords:
        from router_core import haversine_m
        snap_distance_m = round(haversine_m(lon, lat, node_coords[0], node_coords[1]), 2)

    return {
        "input": {"lon": lon, "lat": lat},
        "node_id": node_id,
        "node_coords": [node_coords[0], node_coords[1]],
        "degree": degree,
        "min_degree": min_degree,
        "snap_distance_m": snap_distance_m,
    }


@app.get("/route")
async def route(
    ox: float = Query(...),
    oy: float = Query(...),
    dx: float = Query(...),
    dy: float = Query(...),
    w:  float = Query(None),
):
    if not NODE_COORDS:
        raise HTTPException(503, "Graph not loaded yet")

    W         = max(0.0, min(1.0, w if w is not None else DEFAULT_W))
    origin_id = nearest_node(ox, oy)
    dest_id   = nearest_node(dx, dy)

    if origin_id == dest_id:
        raise HTTPException(400, "Origin and destination resolve to the same node")

    result = astar(origin_id, dest_id, W)
    if result is None:
        raise HTTPException(404, "No path found between these points")

    edge_ids, node_ids = result
    gj = edges_to_geojson(edge_ids, node_ids)
    gj_ext, ext_m = extend_route_geojson(gj, ox, oy, dx, dy, W)
    graph_len = total_length_m(edge_ids)
    return JSONResponse({
        "geojson":          gj_ext,
        "total_length_m":   round(graph_len + ext_m, 2),
        "graph_length_m":   graph_len,
        "off_graph_extension_m": ext_m,
        "edge_count":       len(edge_ids),
        "W":                W,
        "coverage_summary": coverage_summary(edge_ids),
        "origin_node":      origin_id,
        "dest_node":        dest_id,
        "time_multiplier":  time_multiplier(),
        "active_zones":     len(LIVE_ZONES),
    })


@app.get("/compare")
async def compare_routes(
    ox: float = Query(...),
    oy: float = Query(...),
    dx: float = Query(...),
    dy: float = Query(...),
):
    if not NODE_COORDS:
        raise HTTPException(503, "Graph not loaded yet")

    origin_id = nearest_node(ox, oy)
    dest_id   = nearest_node(dx, dy)

    results = {}
    for W, label in [(0.0, "fastest"), (0.5, "balanced"), (1.0, "best_coverage")]:
        result = astar(origin_id, dest_id, W)
        if result:
            edge_ids, node_ids = result
            gj = edges_to_geojson(edge_ids, node_ids)
            gj_ext, ext_m = extend_route_geojson(gj, ox, oy, dx, dy, W)
            graph_len = total_length_m(edge_ids)
            results[label] = {
                "geojson":          gj_ext,
                "total_length_m":   round(graph_len + ext_m, 2),
                "graph_length_m":   graph_len,
                "off_graph_extension_m": ext_m,
                "coverage_summary": coverage_summary(edge_ids),
                "W":                W,
            }
        else:
            results[label] = None

    return JSONResponse(results)


@app.post("/override")
async def set_override(req: OverrideRequest):
    DYNAMIC_OVERRIDES[req.edge_id] = req.penalty

    async def expire():
        await asyncio.sleep(req.ttl_seconds)
        DYNAMIC_OVERRIDES.pop(req.edge_id, None)

    asyncio.create_task(expire())
    return {"edge_id": req.edge_id, "penalty": req.penalty, "ttl": req.ttl_seconds}


@app.get("/overrides")
async def list_overrides():
    return {"active_overrides": DYNAMIC_OVERRIDES}


@app.post("/zone")
async def add_zone(req: ZoneRequest):
    zone = req.dict()
    LIVE_ZONES.append(zone)

    async def expire():
        await asyncio.sleep(req.ttl_seconds)
        try:
            LIVE_ZONES.remove(zone)
        except ValueError:
            pass

    asyncio.create_task(expire())
    return {"zone": zone, "active_zones": len(LIVE_ZONES)}


@app.get("/zones")
async def list_zones():
    return {"active_zones": LIVE_ZONES}


@app.delete("/zones")
async def clear_zones():
    LIVE_ZONES.clear()
    return {"active_zones": 0}


# ── mount routers ──────────────────────────────────────────────────────────────
from tcu import router as tcu_router
app.include_router(tcu_router)
