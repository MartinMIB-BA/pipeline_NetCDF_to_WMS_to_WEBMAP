#!/usr/bin/env python3
"""
Delete all published granules (all layers) with issue time >= --since,
so they can be re-ingested afterwards.

What it removes (per ImageMosaic store / PostGIS schema):
  1. rows in the PostGIS index table where  ingestion >= --since
  2. the matching GeoTIFF files in OUTPUT_ROOT/<store>/ and
     GEOSERVER_DATA_DIR/data/<workspace>/<store>/
  3. rows in public.wms_processing_log with issue_timestamp >= --since
     (status 'skipped' rows are kept) so the files are picked up again

DRY-RUN BY DEFAULT. Nothing is changed unless --execute is passed.

Usage:
    python delete_since.py --since 2026-12-04 \\
        --geoserver-data-dir /opt/geoserver/data/geoserver_data \\
        --output-root /opt/geoserver/data/uploads                # dry-run (host paths!)
    python delete_since.py --since 2026-12-04 --execute      # asks for confirmation
    python backfill.py --year 2026 --from-month 12 --to-month 12   # re-ingest

Stop the cron job before running with --execute.
"""

from __future__ import annotations

import argparse
import datetime
import os
import re
import sys

import psycopg2
import requests

from lib import config

SYSTEM_SCHEMAS = ("public", "information_schema", "pg_catalog", "pg_toast", "topology", "tiger", "tiger_data")
ISSUE_RE = re.compile(r"_(\d{12})_")


def sanitize(name: str) -> str:
    """Same store -> schema name mapping the workers use."""
    return re.sub(r"[^a-z0-9_]+", "_", name.lower())


def connect():
    return psycopg2.connect(
        host=config.PG_HOST_LOCAL, port=config.PG_PORT, dbname=config.PG_DB,
        user=config.PG_USER, password=config.PG_PASS,
    )


def find_index_tables(cur) -> list[tuple[str, str]]:
    """All (schema, table) that look like ImageMosaic indexes (have location + ingestion)."""
    cur.execute(
        """
        SELECT table_schema, table_name
        FROM information_schema.columns
        WHERE column_name IN ('location', 'ingestion')
          AND table_schema <> ALL(%s)
          AND table_schema NOT LIKE 'pg\\_%%'
        GROUP BY table_schema, table_name
        HAVING COUNT(DISTINCT column_name) = 2
        ORDER BY 1, 2
        """,
        (list(SYSTEM_SCHEMAS),),
    )
    return cur.fetchall()


def mosaic_dirs(workspace: str, output_root: str, data_dir: str) -> dict[str, list[str]]:
    """Map sanitized store name -> existing mosaic directories on disk."""
    roots = [output_root, os.path.join(data_dir, "data", workspace)]
    out: dict[str, list[str]] = {}
    for root in roots:
        if not os.path.isdir(root):
            continue
        for d in os.listdir(root):
            full = os.path.join(root, d)
            if os.path.isdir(full):
                out.setdefault(sanitize(d), []).append(full)
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--since", required=True, help="YYYY-MM-DD; delete granules with issue time >= this date (UTC)")
    p.add_argument("--workspace", default=config.WORKSPACE)
    p.add_argument("--output-root", default=config.OUTPUT_ROOT,
                   help="HOST path of the uploads dir (default: OUTPUT_ROOT from .env)")
    p.add_argument("--geoserver-data-dir", default=config.GEOSERVER_DATA_DIR,
                   help="HOST path of the GeoServer data dir (.env value is the path inside the container!)")
    p.add_argument("--execute", action="store_true", help="Actually delete (default is dry-run)")
    p.add_argument("--yes", action="store_true", help="Skip the interactive confirmation")
    p.add_argument("--keep-tracking", action="store_true", help="Do not touch wms_processing_log")
    p.add_argument("--keep-files", action="store_true", help="Do not delete GeoTIFF files on disk")
    args = p.parse_args()

    since = datetime.datetime.strptime(args.since, "%Y-%m-%d")
    since_ts = since.strftime("%Y-%m-%d %H:%M:%S")
    since_dt12 = since.strftime("%Y%m%d%H%M")
    dry = not args.execute

    print(f"{'DRY-RUN' if dry else 'EXECUTE'}: removing granules with issue time >= {since_ts} "
          f"(workspace={args.workspace})\n")

    conn = connect()
    conn.autocommit = False
    cur = conn.cursor()

    tables = find_index_tables(cur)
    if not tables:
        print("No ImageMosaic index tables found.")
        return 1

    for label, path in (("output-root", args.output_root), ("geoserver-data-dir", args.geoserver_data_dir)):
        if not os.path.isdir(path):
            print(f"ERROR: --{label} '{path}' does not exist on this host (use the host path, not the container path).")
            return 1
    dirs = mosaic_dirs(args.workspace, args.output_root, args.geoserver_data_dir)
    files_to_delete: list[str] = []
    total_rows = 0

    for schema, table in tables:
        cur.execute(
            f'SELECT location FROM "{schema}"."{table}" WHERE ingestion >= %s', (since_ts,)
        )
        locations = [r[0] for r in cur.fetchall()]
        total_rows += len(locations)

        # Collect matching tif files on disk (by issue time in file name)
        n_files = 0
        for d in dirs.get(schema, []):
            for fn in os.listdir(d):
                m = ISSUE_RE.search(fn)
                if fn.lower().endswith((".tif", ".tiff")) and m and m.group(1) >= since_dt12:
                    files_to_delete.append(os.path.join(d, fn))
                    n_files += 1
        print(f"  {schema}.{table:<40} rows: {len(locations):>6}   tif files: {n_files:>6}")

    cur.execute(
        """
        SELECT COUNT(*) FROM public.wms_processing_log
        WHERE issue_timestamp ~ '^[0-9]{12}$' AND issue_timestamp >= %s AND status <> 'skipped'
        """,
        (since_dt12,),
    )
    n_tracking = cur.fetchone()[0]

    print(f"\nTotal index rows : {total_rows}")
    print(f"Total tif files  : {len(files_to_delete)}{' (kept)' if args.keep_files else ''}")
    print(f"Tracking rows    : {n_tracking}{' (kept)' if args.keep_tracking else ''}")

    if dry:
        print("\nDry-run only. Re-run with --execute to apply.")
        conn.rollback()
        return 0

    if not args.yes:
        if input("\nType 'yes' to DELETE the above (back up first!): ").strip() != "yes":
            print("Aborted.")
            conn.rollback()
            return 1

    # 1) PostGIS index rows + 3) tracking rows in ONE transaction
    for schema, table in tables:
        cur.execute(f'DELETE FROM "{schema}"."{table}" WHERE ingestion >= %s', (since_ts,))
    if not args.keep_tracking:
        cur.execute(
            """
            DELETE FROM public.wms_processing_log
            WHERE issue_timestamp ~ '^[0-9]{12}$' AND issue_timestamp >= %s AND status <> 'skipped'
            """,
            (since_dt12,),
        )
    conn.commit()
    print("\n✅ Database rows deleted.")

    # 2) GeoTIFF files
    if not args.keep_files:
        removed = 0
        for path in files_to_delete:
            try:
                os.remove(path)
                removed += 1
            except OSError as e:
                print(f"  ⚠ cannot remove {path}: {e}")
        print(f"✅ {removed}/{len(files_to_delete)} tif files removed.")

    # 4) Make GeoServer drop cached granule/time info
    try:
        r = requests.put(f"{config.GEOSERVER_URL}/rest/reset",
                         auth=(config.GEOSERVER_USER, config.GEOSERVER_PASSWORD), timeout=120)
        print(f"✅ GeoServer reset: HTTP {r.status_code}")
    except requests.RequestException as e:
        print(f"⚠ GeoServer reset failed ({e}); reset it manually (Server Status -> Reset).")

    print("\nNext: python backfill.py --year <YYYY> --from-month <M> --to-month <M>  "
          "(then seed_tiles.py)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
