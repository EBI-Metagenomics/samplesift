"""Time uncached MVT generation for fixed viewports and filters.

Calls the tile code path directly, without HTTP or the tile cache, so only the
clustering and encoding cost is measured. Results go to benchmarks/results/.
"""

import argparse
import json
import math
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path

# Viewport centre: the densest synthetic hotspot (see generate.sql).
CENTRE = (3.0, 55.0)
ZOOMS = [0, 2, 4, 6, 8, 10, 12, 14, 15]
BOX = {"type": "Polygon", "coordinates": [[[-2, 50], [8, 50], [8, 60], [-2, 60], [-2, 50]]]}
FILTERS = {
    "none": None,
    "category": {"op": "=", "args": [{"property": "name"}, "species_03"]},
    "range": {"op": ">=", "args": [{"property": "depth"}, 2500]},
    "dates": {"op": "and", "args": [
        {"op": ">=", "args": [{"property": "date"}, {"date": "2020-01-01"}]},
        {"op": "<", "args": [{"property": "date"}, {"date": "2021-01-01"}]},
    ]},
    "polygon": {"op": "s_intersects", "args": [{"property": "geometry"}, BOX]},
    "combined": {"op": "and", "args": [
        {"op": "in", "args": [{"property": "name"}, ["species_00", "species_01"]]},
        {"op": ">=", "args": [{"property": "date"}, {"date": "2015-01-01"}]},
        {"op": "s_intersects", "args": [{"property": "geometry"}, BOX]},
    ]},
}
PG_SETTINGS = ["shared_buffers", "work_mem", "max_parallel_workers_per_gather", "parallel_setup_cost", "jit",
               "server_version"]


def viewport(z: int) -> list[tuple[int, int]]:
    """Return the tiles a 1920x1080 screen of 512 px tiles shows around CENTRE (4x3)."""
    n = 2**z
    lon, lat = CENTRE
    x = int((lon + 180) / 360 * n)
    y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
    return [(tx, ty) for tx in range(max(x - 2, 0), min(x + 2, n)) for ty in range(max(y - 1, 0), min(y + 2, n))]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="unlabelled", help="Code version under test, e.g. branch@commit.")
    parser.add_argument("--timeout", type=float, default=30, help="Seconds allowed per tile query.")
    parser.add_argument("--zooms", default=",".join(map(str, ZOOMS)))
    parser.add_argument("--filters", default=",".join(FILTERS))
    args = parser.parse_args()

    import django

    django.setup()
    from django.conf import settings
    from django.db import OperationalError, connection
    from occurrences.samplesift import OccurrenceCollection as collection

    from samplesift.django.api import _mvt, _queryset

    # Library defaults, not the OBIS example's 16 px radius and zoom 12.
    settings.SAMPLESIFT_CLUSTER_RADIUS_PIXELS = 40
    settings.SAMPLESIFT_CLUSTER_MAX_ZOOM = 14
    with connection.cursor() as cursor:
        cursor.execute(f"SET statement_timeout = {int(args.timeout * 1000)}")
        cursor.execute(f"SELECT count(*) FROM {collection.table_name()}")
        rows = cursor.fetchone()[0]
        cursor.execute("SELECT name, current_setting(name) FROM pg_settings WHERE name = ANY(%s)", [PG_SETTINGS])
        pg = dict(cursor.fetchall())
    meta = {"label": args.label, "rows": rows, "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "radius_px": 40, "cluster_max_zoom": 14, "timeout_s": args.timeout, "postgres": pg}
    print(json.dumps(meta))

    out = Path(__file__).with_name("results") / f"{datetime.now(UTC):%Y%m%dT%H%M%S}-{rows}.jsonl"
    out.parent.mkdir(exist_ok=True)
    with out.open("w") as results:
        results.write(json.dumps({"meta": meta}) + "\n")
        for name in args.filters.split(","):
            query = _queryset(collection, {"filter": FILTERS[name]} if FILTERS[name] else {})
            matches = query.count()
            for z in map(int, args.zooms.split(",")):
                tiles, times, sizes, status = viewport(z), [], [], "ok"
                for x, y in tiles:
                    start = time.perf_counter()
                    try:
                        sizes.append(len(_mvt(collection, query, z, x, y)))
                    except OperationalError as error:
                        if "statement timeout" not in str(error):
                            raise
                        # Every clustered tile processes the whole filtered
                        # collection, so the rest of the viewport would time out too.
                        status = "timeout"
                        break
                    times.append(time.perf_counter() - start)
                    # Already far past the 2 s viewport target; the median so far suffices.
                    if sum(times) > args.timeout:
                        status = "over budget"
                        break
                record = {"filter": name, "matches": matches, "z": z, "tiles": len(tiles), "status": status,
                          "median_s": statistics.median(times) if times else None,
                          "max_s": max(times, default=None), "viewport_s": sum(times) if status == "ok" else None,
                          "bytes": sum(sizes)}
                results.write(json.dumps(record) + "\n")
                results.flush()
                if times:
                    timing = f"median {record['median_s']:7.3f}s  max {record['max_s']:7.3f}s"
                    if status == "ok":
                        timing += f"  viewport {record['viewport_s']:7.2f}s"
                else:
                    timing = ""
                print(f"{name:9} {matches:>9} z{z:<2} {len(tiles):>2} tiles  {timing}  {sum(sizes):>8}B  {status}",
                      flush=True)
    print(f"Wrote {out}")


if __name__ == "__main__":
    main()
