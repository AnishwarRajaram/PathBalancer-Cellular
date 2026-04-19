"""
coverage_rebalance.py
=====================
Recompute coverage classes from nearest tower distances after the graph
has been built. This is useful for small extracts like HSR where raw
tower proximity tends to over-concentrate "good" coverage.

Usage:
    python3 coverage_rebalance.py
    python3 coverage_rebalance.py --db postgresql://user@localhost:5432/db
    python3 coverage_rebalance.py --good 50 --fair 150 --poor 250
    python3 coverage_rebalance.py --dry-run
"""

import argparse
import asyncio

import asyncpg

DEFAULT_DB = "postgresql://rajaramthiyagarajan@localhost:5432/cellular_simulation"


def parse_args():
    p = argparse.ArgumentParser(description="Rebalance coverage classes from nearest tower distance")
    p.add_argument("--db", default=DEFAULT_DB, help="PostgreSQL DSN (default: %(default)s)")
    p.add_argument("--good", type=float, default=50.0, help="Good threshold in metres")
    p.add_argument("--fair", type=float, default=150.0, help="Fair threshold in metres")
    p.add_argument("--poor", type=float, default=250.0, help="Poor threshold in metres")
    p.add_argument("--dry-run", action="store_true", help="Print distributions only, do not update tables")
    return p.parse_args()


async def print_distance_buckets(conn):
    rows = await conn.fetch(
        """
        SELECT
            ROUND(nearest.dist_m / 50.0) * 50 AS dist_bucket_m,
            COUNT(*) AS segments
        FROM ways_split ws
        CROSS JOIN LATERAL (
            SELECT ST_Distance(ws.geom::geography, t.geom::geography) AS dist_m
            FROM cell_towers t
            ORDER BY dist_m
            LIMIT 1
        ) nearest
        GROUP BY dist_bucket_m
        ORDER BY dist_bucket_m
        """
    )
    print("\nDistance buckets (ways_split):")
    for row in rows:
        print(f"  {int(row['dist_bucket_m']):4d} m : {row['segments']}")


async def apply_table_update(conn, table_name: str, good: float, fair: float, poor: float):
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
                    WHEN nearest.dist_m <= {good} THEN 'good'
                    WHEN nearest.dist_m <= {fair} THEN 'fair'
                    WHEN nearest.dist_m <= {poor} THEN 'poor'
                    ELSE 'none'
                END AS cc,
                CASE
                    WHEN nearest.dist_m <= {good} THEN 0.0
                    WHEN nearest.dist_m <= {fair} THEN 1.0
                    WHEN nearest.dist_m <= {poor} THEN 2.5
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


async def print_distribution(conn, table_name: str):
    rows = await conn.fetch(
        f"""
        SELECT
            coverage_class,
            COUNT(*) AS count,
            ROUND(COUNT(*) * 100.0 / SUM(COUNT(*)) OVER (), 1) AS pct
        FROM {table_name}
        GROUP BY coverage_class
        ORDER BY coverage_class
        """
    )
    print(f"\nCoverage distribution ({table_name}):")
    for row in rows:
        print(f"  {row['coverage_class']:5s} : {row['count']:4d} ({row['pct']}%)")


async def run():
    args = parse_args()
    if not (args.good <= args.fair <= args.poor):
        raise SystemExit("Thresholds must satisfy good <= fair <= poor")

    conn = await asyncpg.connect(args.db)
    try:
        await print_distance_buckets(conn)
        if args.dry_run:
            await print_distribution(conn, "ways_split")
            await print_distribution(conn, "road_coverage")
            return

        print(
            f"\nApplying thresholds: good <= {args.good} m, fair <= {args.fair} m, "
            f"poor <= {args.poor} m, else none"
        )
        await apply_table_update(conn, "ways_split", args.good, args.fair, args.poor)
        await apply_table_update(conn, "road_coverage", args.good, args.fair, args.poor)
        await print_distribution(conn, "ways_split")
        await print_distribution(conn, "road_coverage")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(run())
