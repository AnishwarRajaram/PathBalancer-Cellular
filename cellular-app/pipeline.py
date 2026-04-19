"""
HSR Cellular Coverage Pipeline
================================
Loads a HOT Export Tool GeoJSON (combined points + lines + polygons)
into PostgreSQL, builds a clean routable topology, assigns cell tower
coverage, and verifies graph health.

Usage:
    python3 pipeline.py path/to/export.geojson
    python3 pipeline.py path/to/export.geojson --db postgresql://user@localhost:5432/dbname
    python3 pipeline.py path/to/export.geojson --dry-run
    python3 pipeline.py path/to/export.geojson --skip-towers
    python3 pipeline.py path/to/export.geojson --area-name "Koramangala"

HOT Export YAML expected:
    Lines   -> roads   (highway IS NOT NULL)
    Points  -> towers  (man_made=communications_tower OR tower:type=communication)
    Polygons-> towers  (same filter, stored as centroid)

Pipeline steps:
    1.  Parse GeoJSON, split by geometry type
    2.  Drop + recreate roads, cell_towers tables
    3.  Load roads (LineStrings) -> roads
    4.  Load towers (Points + Polygon centroids) -> cell_towers
    5.  Assign network_class + signal_dbm to towers (from properties or heuristic)
    6.  Compute coverage_class per road segment from tower proximity
    7.  ST_Node topology split -> ways_split
    8.  Build ways_vertices_pgr by snapping endpoints
    9.  Assign source/target on ways_split
    10. Verify degree distribution + print health report
"""

import json
import sys
import math
import argparse
import asyncio
from pathlib import Path
from typing import Optional

import asyncpg
import csv


# ── constants ─────────────────────────────────────────────────────────────────

DEFAULT_DB = "postgresql://rajaramthiyagarajan@localhost:5432/cellular_simulation"

# How far each network class covers (metres)
COVERAGE_RADIUS = {
    "4G": 400,
    "3G": 250,
    "2G": 150,
}

# Penalty scores baked into the DB (A* reads these at startup)
COVERAGE_PENALTY = {
    "good": 0.0,
    "fair": 1.0,
    "poor": 2.5,
    "none": 6.0,
}

# Snap tolerance in degrees (~1 m at HSR latitude)
SNAP_TOL = 0.00001

# Minimum segment length to keep after ST_Node (metres)
MIN_SEGMENT_M = 0.5


# ── argument parsing ──────────────────────────────────────────────────────────

def parse_args():
    p = argparse.ArgumentParser(
        description="Load HOT Export GeoJSON into the cellular routing DB"
    )
    p.add_argument(
        "geojson",
        type=Path,
        help="Path to the HOT Export GeoJSON file"
    )
    p.add_argument(
        "--db",
        default=DEFAULT_DB,
        help="PostgreSQL DSN (default: %(default)s)"
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse and validate GeoJSON only, do not write to DB"
    )
    p.add_argument(
        "--skip-towers",
        action="store_true",
        help="Skip tower loading (use existing cell_towers table)"
    )
    p.add_argument(
        "--area-name",
        default="unnamed",
        help="Human-readable label for this dataset (for logs)"
    )
    p.add_argument(
        "--snap-tolerance",
        type=float,
        default=SNAP_TOL,
        help="Endpoint snap tolerance in degrees (default: %(default)s)"
    )
    p.add_argument(
        "--synthetic-towers",
        type=Path,
        help="Path to a CSV file with synthetic tower data"
    )
    p.add_argument(
        "--rebalance-coverage",
        action="store_true",
        help="Recompute ways_split and road_coverage coverage from nearest tower distance using fixed thresholds"
    )
    p.add_argument(
        "--good-threshold",
        type=float,
        default=50.0,
        help="Good coverage threshold in metres for --rebalance-coverage"
    )
    p.add_argument(
        "--fair-threshold",
        type=float,
        default=150.0,
        help="Fair coverage threshold in metres for --rebalance-coverage"
    )
    p.add_argument(
        "--poor-threshold",
        type=float,
        default=250.0,
        help="Poor coverage threshold in metres for --rebalance-coverage"
    )
    return p.parse_args()


# ── GeoJSON parsing ───────────────────────────────────────────────────────────

def load_geojson(path: Path) -> dict:
    print(f"[1/10] Reading {path.name} ({path.stat().st_size / 1024:.1f} KB)")
    with path.open() as f:
        data = json.load(f)
    if data.get("type") != "FeatureCollection":
        raise ValueError(f"Expected FeatureCollection, got {data.get('type')}")
    return data


def split_features(data: dict) -> tuple[list, list, list]:
    """Split features into roads, tower_points, tower_polygons."""
    roads   = []
    points  = []
    polys   = []

    for feat in data["features"]:
        gtype = feat["geometry"]["type"]
        props = feat.get("properties") or {}

        if gtype == "LineString":
            if props.get("highway"):
                roads.append(feat)
        elif gtype == "Point":
            points.append(feat)
        elif gtype in ("Polygon", "MultiPolygon"):
            polys.append(feat)
        # MultiLineString: flatten into LineStrings
        elif gtype == "MultiLineString":
            for coords in feat["geometry"]["coordinates"]:
                roads.append({
                    "type": "Feature",
                    "geometry": {"type": "LineString", "coordinates": coords},
                    "properties": props,
                })

    print(f"    Roads: {len(roads)}, Tower points: {len(points)}, Tower polygons: {len(polys)}")
    return roads, points, polys


def infer_network_class(props: dict) -> str:
    """
    Infer 4G/3G/2G from HOT Export properties.
    Falls back to 4G if ambiguous (modern towers default to LTE).
    """
    mobile = str(props.get("communication:mobile") or "").lower()
    radio  = str(props.get("communication:radio")  or "").lower()
    combined = mobile + " " + radio

    if any(x in combined for x in ["lte", "4g", "5g"]):
        return "4G"
    if any(x in combined for x in ["umts", "3g", "hspa"]):
        return "3G"
    if any(x in combined for x in ["gsm", "2g", "edge"]):
        return "2G"
    return "4G"  # default: assume modern tower


def infer_signal_dbm(network_class: str) -> int:
    """Synthetic signal strength per class."""
    return {"4G": -75, "3G": -85, "2G": -95}.get(network_class, -85)


def geojson_to_wkt_point(coords: list) -> str:
    return f"SRID=4326;POINT({coords[0]} {coords[1]})"


def geojson_to_wkt_linestring(coords: list) -> str:
    pts = ", ".join(f"{c[0]} {c[1]}" for c in coords)
    return f"SRID=4326;LINESTRING({pts})"


def polygon_centroid(coords: list) -> list:
    """Compute centroid of outer ring."""
    ring = coords[0]
    n = len(ring)
    cx = sum(c[0] for c in ring) / n
    cy = sum(c[1] for c in ring) / n
    return [cx, cy]


# ── DB helpers ────────────────────────────────────────────────────────────────

async def ensure_postgis(conn):
    await conn.execute("CREATE EXTENSION IF NOT EXISTS postgis;")
    print("    PostGIS: ok")


async def drop_and_recreate_roads(conn):
    await conn.execute("DROP TABLE IF EXISTS roads CASCADE;")
    await conn.execute("""
        CREATE TABLE roads (
            id         SERIAL PRIMARY KEY,
            osm_id     BIGINT,
            name       VARCHAR,
            highway    VARCHAR,
            surface    VARCHAR,
            smoothness VARCHAR,
            width      VARCHAR,
            oneway     VARCHAR,
            bridge     VARCHAR,
            tunnel     VARCHAR,
            layer      VARCHAR,
            geom       GEOMETRY(LineString, 4326)
        );
    """)
    await conn.execute("CREATE INDEX roads_geom_idx ON roads USING GIST(geom);")


async def drop_and_recreate_towers(conn):
    await conn.execute("DROP TABLE IF EXISTS cell_towers CASCADE;")
    await conn.execute("""
        CREATE TABLE cell_towers (
            id            SERIAL PRIMARY KEY,
            osm_id        BIGINT,
            name          VARCHAR,
            operator      VARCHAR,
            network_class VARCHAR,
            signal_dbm    INTEGER,
            source        VARCHAR DEFAULT 'osm',
            geom          GEOMETRY(Point, 4326)
        );
    """)
    await conn.execute("CREATE INDEX cell_towers_geom_idx ON cell_towers USING GIST(geom);")


# ── loading ───────────────────────────────────────────────────────────────────

async def load_roads(conn, roads: list):
    print(f"[3/10] Loading {len(roads)} road segments...")
    rows = []
    for feat in roads:
        props = feat.get("properties") or {}
        coords = feat["geometry"]["coordinates"]
        if len(coords) < 2:
            continue
        rows.append((
            props.get("osm_id"),
            props.get("name"),
            props.get("highway"),
            props.get("surface"),
            props.get("smoothness"),
            props.get("width"),
            props.get("oneway"),
            props.get("bridge"),
            props.get("tunnel"),
            props.get("layer"),
            geojson_to_wkt_linestring(coords),
        ))

    await conn.executemany("""
        INSERT INTO roads (osm_id, name, highway, surface, smoothness, width,
                           oneway, bridge, tunnel, layer, geom)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,ST_GeomFromEWKT($11))
    """, rows)
    print(f"    Inserted {len(rows)} roads")


async def load_towers(conn, points: list, polys: list):
    tower_features = []

    for feat in points:
        coords = feat["geometry"]["coordinates"]
        tower_features.append((feat.get("properties") or {}, coords))

    for feat in polys:
        props = feat.get("properties") or {}
        gtype = feat["geometry"]["type"]
        if gtype == "Polygon":
            coords = polygon_centroid(feat["geometry"]["coordinates"])
        else:  # MultiPolygon
            coords = polygon_centroid(feat["geometry"]["coordinates"][0])
        tower_features.append((props, coords))

    print(f"[4/10] Loading {len(tower_features)} towers...")
    rows = []
    for props, coords in tower_features:
        nc = infer_network_class(props)
        rows.append((
            props.get("osm_id"),
            props.get("name"),
            props.get("operator"),
            nc,
            infer_signal_dbm(nc),
            geojson_to_wkt_point(coords),
        ))

    await conn.executemany("""
        INSERT INTO cell_towers (osm_id, name, operator, network_class, signal_dbm, geom)
        VALUES ($1,$2,$3,$4,$5,ST_GeomFromEWKT($6))
    """, rows)

    # Print breakdown
    counts = {}
    for r in rows:
        counts[r[3]] = counts.get(r[3], 0) + 1
    for nc, n in sorted(counts.items()):
        print(f"    {nc}: {n} towers")


# ── coverage assignment ───────────────────────────────────────────────────────

async def assign_coverage(conn):
    """
    Optimized coverage assignment using spatial index.
    For 300k roads, batch process in chunks to avoid memory blow-up.
    """
    from tqdm.asyncio import tqdm as atqdm
    
    print("[5/10] Computing road coverage from tower proximity...")
    
    # Create table structure first
    await conn.execute("DROP TABLE IF EXISTS road_coverage CASCADE;")
    await conn.execute("""
        CREATE TABLE road_coverage (
            id         SERIAL PRIMARY KEY,
            geom       GEOMETRY(LineString, 4326),
            highway    VARCHAR,
            name       VARCHAR,
            coverage_class  TEXT,
            coverage_penalty FLOAT
        );
    """)
    
    # Get total count for progress
    total = await conn.fetchval("SELECT COUNT(*) FROM roads")
    
    # Process in batches of 1000
    batch_size = 1000
    batches = (total + batch_size - 1) // batch_size
    
    with atqdm(total=batches, desc="Coverage batches") as pbar:
        for offset in range(0, total, batch_size):
            await conn.execute(f"""
                INSERT INTO road_coverage (geom, highway, name, coverage_class, coverage_penalty)
                SELECT
                    r.geom, r.highway, r.name,
                    CASE
                        WHEN min_dist IS NULL                 THEN 'none'
                        WHEN min_dist <= coverage_radius * 0.5 THEN 'good'
                        WHEN min_dist <= coverage_radius * 0.8 THEN 'fair'
                        ELSE 'poor'
                    END,
                    CASE
                        WHEN min_dist IS NULL                 THEN 6.0
                        WHEN min_dist <= coverage_radius * 0.5 THEN 0.0
                        WHEN min_dist <= coverage_radius * 0.8 THEN 1.0
                        ELSE 2.5
                    END
                FROM (SELECT * FROM roads LIMIT {batch_size} OFFSET {offset}) r
                LEFT JOIN LATERAL (
                    SELECT
                        ST_Distance(r.geom::geography, t.geom::geography) AS min_dist,
                        CASE t.network_class
                            WHEN '4G' THEN 400
                            WHEN '3G' THEN 250
                            WHEN '2G' THEN 150
                            ELSE 200
                        END AS coverage_radius
                    FROM cell_towers t
                    WHERE ST_DWithin(r.geom::geography, t.geom::geography, 500)
                    ORDER BY r.geom <-> t.geom
                    LIMIT 1
                ) nearest ON true
            """)
            pbar.update(1)
    
    await conn.execute("CREATE INDEX ON road_coverage USING GIST(geom);")
    
    # Summary
    rows = await conn.fetch("""
        SELECT coverage_class, COUNT(*) as n
        FROM road_coverage GROUP BY coverage_class ORDER BY coverage_class
    """)
    for r in rows:
        print(f"    {r['coverage_class']}: {r['n']} roads")

# ── topology build ────────────────────────────────────────────────────────────

async def build_topology(conn, snap_tol: float):
    from tqdm.asyncio import tqdm as atqdm
    print("[6/10] Running ST_Node topology split (this may take 5-10 min for large datasets)...")
    
    # This is the slow step — can't batch it, just show spinner
    print("    Creating noded geometry... ", end='', flush=True)
    
    await conn.execute("DROP TABLE IF EXISTS ways_split CASCADE;")
    await conn.execute(f"""
        CREATE TABLE ways_split AS
        WITH collected AS (
            SELECT ST_Node(ST_Collect(geom)) AS noded
            FROM roads
        ),
        dumped AS (
            SELECT (ST_Dump(noded)).geom AS geom
            FROM collected
        )
        SELECT
            ROW_NUMBER() OVER () AS id,
            d.geom,
            ST_Length(d.geom::geography) AS length_m,
            (SELECT r.highway  FROM roads r ORDER BY r.geom <-> d.geom LIMIT 1) AS highway,
            (SELECT r.name     FROM roads r ORDER BY r.geom <-> d.geom LIMIT 1) AS name,
            (SELECT r.osm_id   FROM roads r ORDER BY r.geom <-> d.geom LIMIT 1) AS osm_id,
            (SELECT r.oneway   FROM roads r ORDER BY r.geom <-> d.geom LIMIT 1) AS oneway,
            (SELECT r.surface  FROM roads r ORDER BY r.geom <-> d.geom LIMIT 1) AS surface,
            NULL::integer AS source,
            NULL::integer AS target,
            'none'::text  AS coverage_class,
            6.0::float    AS coverage_penalty
        FROM dumped d
        WHERE ST_GeometryType(d.geom) = 'ST_LineString'
          AND ST_Length(d.geom::geography) > {MIN_SEGMENT_M};
    """)
    
    count = await conn.fetchval("SELECT COUNT(*) FROM ways_split")
    print(f"✓ {count} segments")
    await conn.execute("CREATE INDEX ON ways_split USING GIST(geom);")

    
async def build_vertices(conn, snap_tol: float):
    print("[7/10] Building vertex table...")

    await conn.execute("DROP TABLE IF EXISTS ways_vertices_pgr CASCADE;")
    await conn.execute(f"""
        CREATE TABLE ways_vertices_pgr AS
        WITH endpoints AS (
            SELECT ST_StartPoint(geom) AS pt FROM ways_split
            UNION
            SELECT ST_EndPoint(geom)   AS pt FROM ways_split
        ),
        snapped AS (
            SELECT DISTINCT ST_SnapToGrid(pt, {snap_tol}) AS geom
            FROM endpoints
        )
        SELECT
            ROW_NUMBER() OVER () AS id,
            geom,
            ST_X(geom) AS lon,
            ST_Y(geom) AS lat
        FROM snapped;
    """)

    vcount = await conn.fetchval("SELECT COUNT(*) FROM ways_vertices_pgr")
    print(f"    {vcount} vertices")
    await conn.execute("CREATE INDEX ways_vertices_geom_idx ON ways_vertices_pgr USING GIST(geom);")


async def assign_source_target(conn):
    print("[8/10] Assigning source/target to edges...")
    await conn.execute("""
        UPDATE ways_split w
        SET
            source = (SELECT v.id FROM ways_vertices_pgr v
                      ORDER BY v.geom <-> ST_StartPoint(w.geom) LIMIT 1),
            target = (SELECT v.id FROM ways_vertices_pgr v
                      ORDER BY v.geom <-> ST_EndPoint(w.geom)   LIMIT 1)
    """)
    updated = await conn.fetchval(
        "SELECT COUNT(*) FROM ways_split WHERE source IS NOT NULL AND target IS NOT NULL"
    )
    print(f"    {updated} edges assigned")


async def attach_coverage_to_ways(conn):
    """Join road_coverage onto ways_split by largest spatial overlap."""
    print("[9/10] Attaching coverage to ways_split...")
    await conn.execute("""
        UPDATE ways_split w
        SET
            coverage_class   = rc.coverage_class,
            coverage_penalty = rc.coverage_penalty
        FROM road_coverage rc
        WHERE ST_DWithin(w.geom, rc.geom, 0.0001)
          AND ST_Length(ST_Intersection(w.geom, rc.geom)::geography) = (
              SELECT MAX(ST_Length(ST_Intersection(w.geom, rc2.geom)::geography))
              FROM road_coverage rc2
              WHERE ST_DWithin(w.geom, rc2.geom, 0.0001)
          )
    """)
    rows = await conn.fetch("""
        SELECT coverage_class, COUNT(*) as n
        FROM ways_split
        GROUP BY coverage_class ORDER BY coverage_class
    """)
    for r in rows:
        print(f"    {r['coverage_class']}: {r['n']} segments")


async def rebalance_coverage(conn, good_threshold: float, fair_threshold: float, poor_threshold: float):
    print("[9b/10] Rebalancing coverage from nearest tower distance...")
    if not (good_threshold <= fair_threshold <= poor_threshold):
        raise ValueError("Coverage thresholds must satisfy good <= fair <= poor")

    async def apply_table_update(table_name: str):
        await conn.execute(
            f"""
            UPDATE {table_name} dst
            SET
                coverage_class = sub.cc,
                coverage_penalty = sub.cp
            FROM (
                SELECT
                    src.id,
                    CASE
                        WHEN nearest.dist_m <= {good_threshold} THEN 'good'
                        WHEN nearest.dist_m <= {fair_threshold} THEN 'fair'
                        WHEN nearest.dist_m <= {poor_threshold} THEN 'poor'
                        ELSE 'none'
                    END AS cc,
                    CASE
                        WHEN nearest.dist_m <= {good_threshold} THEN 0.0
                        WHEN nearest.dist_m <= {fair_threshold} THEN 1.0
                        WHEN nearest.dist_m <= {poor_threshold} THEN 2.5
                        ELSE 6.0
                    END AS cp
                FROM {table_name} src
                CROSS JOIN LATERAL (
                    SELECT ST_Distance(src.geom::geography, t.geom::geography) AS dist_m
                    FROM cell_towers t
                    ORDER BY dist_m
                    LIMIT 1
                ) nearest
            ) sub
            WHERE dst.id = sub.id
            """
        )

    await apply_table_update("ways_split")
    await apply_table_update("road_coverage")

    rows = await conn.fetch(
        """
        SELECT coverage_class, COUNT(*) AS n
        FROM ways_split
        GROUP BY coverage_class
        ORDER BY coverage_class
        """
    )
    for r in rows:
        print(f"    {r['coverage_class']}: {r['n']} segments")


# ── health report ─────────────────────────────────────────────────────────────

async def health_report(conn, area_name: str):
    print(f"\n[10/10] Health report — {area_name}")
    print("─" * 40)

    edges    = await conn.fetchval("SELECT COUNT(*) FROM ways_split")
    vertices = await conn.fetchval("SELECT COUNT(*) FROM ways_vertices_pgr")
    towers   = await conn.fetchval("SELECT COUNT(*) FROM cell_towers")
    roads    = await conn.fetchval("SELECT COUNT(*) FROM roads")

    print(f"  Roads loaded:    {roads}")
    print(f"  Towers loaded:   {towers}")
    print(f"  Ways (segments): {edges}")
    print(f"  Vertices:        {vertices}")

    # Degree distribution
    degree_rows = await conn.fetch("""
        SELECT degree, COUNT(*) as n FROM (
            SELECT id, COUNT(*) as degree FROM (
                SELECT source as id FROM ways_split WHERE source IS NOT NULL
                UNION ALL
                SELECT target as id FROM ways_split WHERE target IS NOT NULL
            ) t GROUP BY id
        ) d GROUP BY degree ORDER BY degree
    """)

    print("\n  Degree distribution:")
    total_nodes = sum(r["n"] for r in degree_rows)
    dead_ends   = next((r["n"] for r in degree_rows if r["degree"] == 1), 0)
    for r in degree_rows:
        bar = "█" * min(int(r["n"] / total_nodes * 30), 30)
        print(f"    deg {r['degree']:2d}: {r['n']:4d}  {bar}")

    dead_pct = dead_ends / total_nodes * 100 if total_nodes else 0
    print(f"\n  Dead-end nodes: {dead_ends} ({dead_pct:.1f}%)")

    if dead_pct < 20:
        print("  ✓ Topology looks healthy")
    elif dead_pct < 40:
        print("  ⚠ Moderate dead ends — consider a larger extract")
    else:
        print("  ✗ High dead ends — roads may not be connecting at intersections")

    # Crossing check
    crossings = await conn.fetchval("""
        SELECT COUNT(*) FROM ways_split a
        JOIN ways_split b ON ST_Crosses(a.geom, b.geom)
        WHERE a.id < b.id
    """)
    print(f"\n  Unresolved crossings: {crossings}")
    if crossings == 0:
        print("  ✓ All intersections are topologically connected")
    else:
        print("  ⚠ Some roads cross without shared vertices")

    print("\n  Coverage summary (ways_split):")
    cov_rows = await conn.fetch("""
        SELECT coverage_class, COUNT(*) as n,
               ROUND(COUNT(*) * 100.0 / SUM(COUNT(*)) OVER (), 1) as pct
        FROM ways_split
        GROUP BY coverage_class ORDER BY coverage_class
    """)
    for r in cov_rows:
        print(f"    {r['coverage_class']:5s}: {r['n']:4d} ({r['pct']}%)")

    print("\n  Ready to serve:")
    print(f"    uvicorn main:app --reload --port 8000")
    print("─" * 40)


# ── main ──────────────────────────────────────────────────────────────────────

async def run(args):
    path: Path = args.geojson.expanduser().resolve()

    if not path.exists():
        print(f"ERROR: File not found: {path}")
        sys.exit(1)

    # Step 1: parse
    data   = load_geojson(path)
    roads, points, polys = split_features(data)

    if not roads:
        print("ERROR: No road LineStrings found (highway IS NOT NULL filter)")
        sys.exit(1)

    if args.dry_run:
        print("[dry-run] Parsing OK — skipping DB writes")
        print(f"  Would load: {len(roads)} roads, {len(points)+len(polys)} towers")
        sys.exit(0)

    print(f"[connect] {args.db}")
    conn = await asyncpg.connect(args.db)

    try:
        await ensure_postgis(conn)

        # Step 2-3: roads
        await drop_and_recreate_roads(conn)
        await load_roads(conn, roads)

        # Step 4: towers
        if not args.skip_towers:
            await drop_and_recreate_towers(conn)
            if points or polys:
                await load_towers(conn, points, polys)
            else:
                print("[4/10] No tower features found — cell_towers table will be empty")
        else:
            print("[4/10] Skipping tower load (--skip-towers)")

        # Step 5: coverage
        await assign_coverage(conn)

        # Step 6-8: topology
        await build_topology(conn, args.snap_tolerance)
        await build_vertices(conn, args.snap_tolerance)
        await assign_source_target(conn)

        # Step 9: attach coverage to split ways
        await attach_coverage_to_ways(conn)
        if args.rebalance_coverage:
            await rebalance_coverage(
                conn,
                args.good_threshold,
                args.fair_threshold,
                args.poor_threshold,
            )

        # Step 10: report
        await health_report(conn, args.area_name)

    finally:
        await conn.close()


def main():
    args = parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
