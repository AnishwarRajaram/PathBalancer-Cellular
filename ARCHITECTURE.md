# PathBalancer-Cellular Architecture

This document captures the project architecture and design context for the PathBalancer cellular-aware routing project.

## Project

Cellular-network-aware A* routing hackathon project.

### Branch

- Intended branch: `PathBalancer-Aware`

### Environment

- Python virtual environment: `routing_venv`
- Python version: 3.12

## Architecture

### Core principle

- The Big Circle = The Memory Buffer.
- No separate "Anchor" concept.
- Smartphone Mode is static / event-driven.

### Route model

- Full map loaded once into memory.
- Single A* calculation from source → destination.
- No special anchor nodes — every 5G node is considered a good-path node.
- Lazy recalculation only triggers if the current path's signal drops below threshold (currently 40.0).
- Heuristics supported: euclidean, manhattan, signal-aware.

### Vehicle Mode (planned)

- Memory Buffer = the receding horizon circle (200–500m radius).
- Buffer slides forward as the car moves: discard road behind, ingest road ahead.
- Safety Bubble lives inside the circle and shrinks if buffer lacks high-fidelity 5G data, causing the car to slow.
- Atomic recalculation from the nearest node on signal violation.

## Repo structure

```
pathbalancer/
├── core/
│   ├── graph.py          # CellularGraph dataclass, signal_cost baked onto edges
│   ├── astar.py          # A* → AStarResult (path, explored, cost, avg/min signal)
│   └── heuristics.py     # euclidean, manhattan, signal_aware + get_heuristic()
├── data/
│   ├── fetch_osm.py      # OSMnx download, AREAS presets, max_query_area_size fix
│   ├── fetch_signal.py   # Synthetic IDF signal from 15 real Bangalore tower coords
│   └── cache/            # bangalore_{area}.pkl + bangalore_signal.json
├── sim/
│   └── smartphone_mode.py  # SmartphoneRouter.load(area=), .route(), .should_recalculate()
├── viz/
│   └── plot.py           # plot_matplotlib() + plot_folium()
├── tests/
│   └── test_astar.py     # 6/6 passing
├── main.py               # CLI: --src --dst --area --heuristic --viz --save
└── requirements.txt
```

## Key design decisions & values

### CellularGraph (`core/graph.py`)

- Wraps `nx.MultiDiGraph` from OSMnx.
- `attach_signal(signal_map)` bakes `signal_cost` onto every edge:

```python
signal_cost = length_m + K * max(0, THRESHOLD - avg_signal)
```

- `THRESHOLD = 70.0`, `K = 5.0`.
- `nearest_node(lat, lon)` via `ox.nearest_nodes`.

### A* (`core/astar.py`)

- Standard heap-based A* over `nx.MultiDiGraph`.
- `weight` parameter switches between length (raw distance) and signal_cost.
- Returns `AStarResult`: `path`, `explored set`, `cost`, `elapsed_ms`, `avg_signal`, `min_signal`.

### Signal model (`data/fetch_signal.py`)

- 15 hardcoded real Bangalore 5G tower lat/lon coordinates.
- Score formula:

```python
score = min(100, max_tower(power * exp(-k * distance_m)))
```

- `k = 0.0008`.
- Cached to `data/cache/bangalore_signal.json`.

### OSM fetch (`data/fetch_osm.py`)

- Fixed subdivision warning by setting `ox.settings.max_query_area_size = 50_000_000_000`.
- 5 area presets: `mg_koramangala` (default), `whitefield`, `indiranagar_hsr`, `central`, `full`.
- Cached per-area to `data/cache/bangalore_{area}.pkl`.

## Bugs fixed in this session

- Overpass subdivision warning fixed via `ox.settings.max_query_area_size` and a smaller default bounding box.
- Test geometry fixed: synthetic test graph uses explicit `length=` edge attributes (not haversine) so signal penalty dominates cleanly.

## CLI usage

```bash
python main.py --src "MG Road, Bangalore" --dst "Koramangala, Bangalore"
```

```bash
python main.py --src "Indiranagar, Bangalore" --dst "HSR Layout, Bangalore" \
               --area indiranagar_hsr --heuristic signal --viz folium --save demo.html
```

```bash
python main.py --src "Hebbal, Bangalore" --dst "Electronic City, Bangalore" \
               --area full
```

## Tests

- `test_euclidean_finds_path` — A* finds any path at all.
- `test_euclidean_prefers_short` — Raw distance weight picks shortest meters.
- `test_signal_aware_avoids_dead_zone` — Signal cost steers away from sig=10 node.
- `test_no_path_returns_empty` — Disconnected graph returns `found=False`.
- `test_heuristic_non_negative` — Admissibility check.
- `test_signal_heuristic_geq_euclidean` — Signal heuristic ≥ euclidean (consistent).

## Next sprint (Vehicle Mode)

- `sim/vehicle_mode.py` — `VehicleRouter` class.
- Receding horizon buffer: `radius` parameter, sliding window as position updates.
- Buffer ingestion: `load_ahead(position, radius)` drops stale nodes, fetches new.
- Safety Bubble: confidence score tied to buffer freshness → speed cap output.
- Real-time signal update hook: `update_signal(node_id, new_score)`.
- Make README detailed for vehicle mode planning.
