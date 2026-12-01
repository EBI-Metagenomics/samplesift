# Clustering at scale

Working notes for scaling clustered vector tiles from about 100,000 to 10 million
points per collection. They record the goal, the findings behind the chosen
approach, the plan, and a log of what has been tested, kept, or discarded and why.
[Tile benchmarks](../benchmarks/README.md) explains how to reproduce the
measurements.

## Status and where to start

Work stopped on 2026-12-01 after plan steps 1 and 2 and the `CLUSTER` half of step 3.
The branch is experimental and is not ready to merge.

**What the branch changes:**

- DBSCAN is replaced by grid clusters per tile: `_clusters_sql`, `_mvt` and
  `_zoom_tiles` in `src/samplesift/django/api.py`. The behaviour is described in
  [Tile cache](tile-cache.md#cluster-once-per-zoom).
- `cluster_id` is now the text `'z/cx/cy'` of the tile's grid cell.
- The tile cache key names the clustering method (`src/samplesift/django/cache.py`).
- The benchmark harness lives in `benchmarks/` and the `bench:*` tasks.
- `task test:docker` runs the tests in containers.

**Where it stands at 10M rows:**

- With the category, numeric range and polygon filters, viewports meet the 2 s
  target at zoom 0, and from zoom 4 up except the polygon filter at zooms 4 and 6.
- At zoom 2, only the category filter meets it.
- The date and combined filters were not rerun after the last two changes.
- Unfiltered tiles from zoom 8 up meet the 200 ms target on demand.
- Unfiltered tiles below zoom 8 depend on prewarming, which has not been measured at
  10M.

The [experiment log](#experiment-log) has the numbers.

**Before deploying any of this:**

- Prewarming still builds every non-empty tile up to `SAMPLESIFT_CLUSTER_MAX_ZOOM`,
  14 by default. At 10M rows that is millions of tiles, so cap it first (step 4).
- `parallel_setup_cost = 200000` is set only in the benchmark database. Without it,
  small tiles are 5 to 8 times slower.
- Nobody has looked at the grid clusters on a map yet (step 5).

**To reproduce,** with about 5 GB free in the Docker VM
(`colima ssh -- df -h /var/lib/docker`):

```sh
task test:docker                       # 135 passed, 1 skipped (needs Node)
task bench:up
task bench:load ROWS=10000000          # about 2.5 min; the volume grows to 3 GB
task bench:run -- --filters category,range,polygon,none --zooms 0,2,4,6,8,10
task bench:down -- --volumes           # also deletes the benchmark data
```

**Next steps, in order:**

1. **Look at the clusters (plan step 5).** This is the cheapest step and decides
   whether the grid approach is acceptable at all.
   - Run `task backend:up` and open http://127.0.0.1:8002. It serves the OBIS map
     without reloading, so restart it after changing `src/`.
   - The example sets a 16 px radius, so its cells are 16 px. Compare that with 32 px,
     the library default, and with 64 px.
   - Decide whether neighbouring cells should merge.
2. **Cap and measure prewarming (plan step 4).**
   - Add a setting for the highest prewarmed zoom, about 8, separate from
     `SAMPLESIFT_CLUSTER_MAX_ZOOM`.
   - At 10M rows, time `_zoom_tiles` for each zoom and add up the tile bytes. The
     example's Redis is capped at 256 MB with LRU eviction, so its memory use
     understates the size of a full set.
   - This decides whether unfiltered tiles at zooms 0 to 7 meet the 200 ms target.
3. **Store a Morton key and Web Mercator coordinates (option 3)** if the filtered
   misses at zooms 2 to 6 still matter.
   - The current cost is proportional to the points in a tile's bounds. Tiles with
     a million or more points take 0.5 to 2.2 s each.
   - Stored generated columns could avoid touching the write paths. A BRIN index needs
     the table sorted by the key after each bulk load; a B-tree does not.
   - The [reference measurements](#reference-measurements) suggest the gain: a
     1.63M-point tile took 0.30 s there.
4. **Pre-bucketed cube (plan step 6),** only if many concurrent users filter at low
   zoom.

Open questions:

- Should the docs recommend `parallel_setup_cost` to deployments?
- Should `CLUSTER` be tried again when a collection does not fit in memory?

## Goal and constraints

Serve clustered tiles for collections of 10M points, filtered or not, within these
targets:

| Metric | Target |
| --- | --- |
| Unfiltered or cached tile, p95 | < 200 ms |
| First filtered viewport, uncached | < 2 s |
| Full rebuild after a data load | < 1 h |
| Extra storage | up to about 10 times the collection table |

The rest of the system is fixed: Django and django-ninja, PostGIS, the Django tile
cache, the MapLibre frontend, and MVT tiles requested with HTTP `QUERY` and a CQL2
filter. Clustering stays on the server. New dependencies need a reason, and PostGIS
and Python are preferred.

Collections change rarely, so a rebuild after each bulk load is acceptable, and tiles
may be unavailable while it runs. These relaxations are acceptable:

- clusters fixed at build time, with counts that follow the filter;
- clusters aligned to a grid;
- approximate counts at low zoom.

Typical filters combine a few categorical fields, numeric or date ranges, and a
polygon. Numeric filters could be limited to fixed ranges if precomputation needs it.

## Why the current clustering does not scale

For every tile up to `SAMPLESIFT_CLUSTER_MAX_ZOOM`, `_clusters_sql` runs
`ST_ClusterDBSCAN` as a window over the whole filtered collection, with `eps` set to
the cluster radius at that zoom and `minpoints := 1`. The tile then keeps the clusters
whose centroid falls inside it. As a result:

- Every uncached tile sorts and clusters every matching point, and each tile of a
  viewport repeats that work.
- The filter fields have no indexes, so a filtered tile also scans the whole table.
- With `minpoints := 1`, every point is a core point, so a cluster is a connected
  component of the radius graph. At low zoom the components chain across continents.
  At 1M rows, with the category, date or combined filter, zoom 0 has exactly one
  cluster, holding every match.
- Prewarming stores every non-empty unfiltered tile up to zoom 14, with one DBSCAN
  pass per zoom. At 10M points that is millions of tiles, more than a
  least-recently-used Redis cache keeps.

### Baseline

These are uncached tiles on `main` (code at `f6adfb0`), measured with
`benchmarks/run.py` on an 8-CPU, 16 GiB Docker VM. The settings are a 40 px radius and
clustering up to zoom 14. Tile times are medians over a 4×3-tile viewport around the
densest hotspot. The viewport time is the sum of the 12 tiles at zoom 8, requested one
after another, so a tile must average under 167 ms to meet the 2 s target. "Timeout"
means a tile exceeded 30 s, and "over" means the viewport's tiles added up to more
than 30 s.

1M rows:

| Filter | Matches | z0 | z4 | z8 | z14 | z8 viewport |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| none | 1,000,000 | timeout | timeout | 17.2 s | 8.74 s | over |
| category | 59,868 | 5.21 s | 1.18 s | 0.94 s | 0.93 s | 11.3 s |
| numeric range | 206,439 | timeout | 7.20 s | 2.08 s | 1.88 s | 25.1 s |
| date range | 38,400 | 2.22 s | 0.89 s | 0.80 s | 0.83 s | 9.6 s |
| polygon | 156,034 | timeout | timeout | 1.63 s | 1.50 s | 19.6 s |
| combined | 21,096 | 5.67 s | 1.43 s | 0.72 s | 0.79 s | 8.7 s |

100K rows:

| Filter | Matches | z0 | z4 | z8 | z14 | z8 viewport |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| none | 100,000 | 12.1 s | 2.08 s | 1.15 s | 1.13 s | 13.9 s |
| category | 6,031 | 0.15 s | 0.13 s | 0.14 s | 0.14 s | 1.6 s |
| numeric range | 20,855 | 0.48 s | 0.20 s | 0.20 s | 0.21 s | 2.4 s |
| date range | 3,829 | 0.09 s | 0.09 s | 0.09 s | 0.09 s | 1.1 s |
| polygon | 15,397 | 2.41 s | 0.49 s | 0.16 s | 0.18 s | 1.9 s |
| combined | 2,062 | 0.15 s | 0.12 s | 0.12 s | 0.12 s | 1.4 s |

Above zoom 14, tiles return raw points and take about 1 ms at both sizes. That is
the only zoom range that meets the targets. From 100K to 1M rows, per-tile time grew
7 to 9 times at zoom 14 and up to about 90 times at low zoom, where clusters chain.
`main` was therefore not run at 10M.

## What others do

Systems that serve filtered aggregates over millions of points use a fixed hierarchy
of cells, not proximity clustering. They aggregate either at query time, over the
filtered rows, or ahead of time, for a fixed set of dimensions.

- **GBIF** serves precomputed density tiles that accept one key plus year and
  basis-of-record filters, and ad hoc tiles from its search index for everything else
  ([maps service](https://github.com/gbif/maps)).
- **OBIS** aggregates occurrences into Geohash and H3 cells
  ([gridded data](https://iobis.github.io/notebook-gridded-data),
  [speciesgrids](https://github.com/iobis/speciesgrids)).
- **Elasticsearch**: the vector tile search API applies the query's filter, then
  aggregates each tile with `geotile_grid` at the tile's zoom plus `grid_precision`,
  at query time
  ([API](https://www.elastic.co/docs/reference/elasticsearch/rest-apis/vector-tile-search)).
  Kibana places each cluster at the weighted centroid of its documents
  ([clusters and grids](https://www.elastic.co/guide/en/kibana/master/maps-grid-aggregation.html)).
- **CARTO Quadbin** identifies Web Mercator quadtree cells with a 64-bit integer, the
  same key as option 3 below
  ([Quadbin](https://docs.carto.com/data-and-analysis/analytics-toolbox-for-postgresql/sql-reference/quadbin)).
- **Foursquare Hex Tiles** stores finer H3 cells under each tile's H3 cell and serves a
  tile with `WHERE h3_parent = tile GROUP BY h3_data`
  ([Hex Tiles](https://foursquare.com/resources/blog/developer/hex-tiles-building-a-new-data-tiling-system-with-h3/)).
- **Supercluster**, used by Mapbox GL JS and as Google's default marker clusterer,
  clusters by proximity in memory in the browser and rebuilds when the filter
  changes ([Supercluster](https://github.com/mapbox/supercluster)).
- **Research systems** precompute binned aggregates so that cost depends on screen
  resolution rather than on the number of records: Nanocubes, Hashedcubes and imMens
  ([Hashedcubes](https://hdc-arizona.github.io/papers/infovis_2016_hashedcubes.pdf),
  [imMens](https://idl.uw.edu/papers/immens)).

## Chosen approach: grid clusters per tile

Divide each tile into 2^k × 2^k cells and group the matching points in the tile by
cell. The cell size is `SAMPLESIFT_CLUSTER_RADIUS_PIXELS` rounded, on a logarithmic
scale, to a power of two: the default 40 px radius gives 32 px cells, 16 × 16 per
512 px tile. Each cell with more than one point
becomes a cluster placed at the centroid of its points, with `point_count` set to the
number of points. A cell with one point keeps that point and its fields, as today.

- **Every cluster belongs to exactly one tile.** A cell lies inside its tile, and the
  centroid of points in a square lies inside that square. This holds for any filter,
  with no buffer and no global state, so prewarmed and on-demand tiles always agree.
- **Counts and positions follow the filter, exactly.** Clusters are recomputed from
  the filtered points, so none of the relaxations is needed.
- **A tile's cost depends on the points inside it,** as long as the query can read
  those rows without touching the rest of the table.
- **`cluster_id` comes from the cell,** as `'z/cx/cy'` text, instead of
  `md5(min(source_pk))`. It stays a string, so the tile's property types do not
  change.

There are three ways to read only the tile's rows, from the simplest to the most
work:

1. **The existing GiST index**, with the tile's bounding box as a filter. This needs no
   schema change. The risk is that a dense low-zoom tile's rows are scattered across
   the table, so the query reads most of its pages.
2. **Ordering the table physically** with `CLUSTER`, so that each tile's rows sit
   close together.
3. **A Morton (quadkey) key:** a `bigint` per point that interleaves the bits of its
   Web Mercator pixel coordinates at level 30. The table is sorted by the key, with a
   BRIN index on it.
   - The tile (z, x, y) is the key range `[p << 2(30 - z), (p + 1) << 2(30 - z))`,
     where `p` interleaves the bits of x and y.
   - The cell is `key >> 2(30 - z - k)`.

The zoom 0 tile still covers the whole collection. Unfiltered low-zoom tiles are
meant to stay fast through prewarming, capped at about zoom 8 (plan step 4, not yet
done). A table of precomputed counts per cell is the fallback if the cache evicts
those tiles.

### Reference measurements

These come from a separate study of option 3. It used 10M synthetic rows on a 2-vCPU,
8 GB VM, raw SQL instead of `_mvt`, and two concurrent connections per viewport. They
have not yet been reproduced with this harness.

| Measurement | Result |
| --- | --- |
| Scan rate in a key range | about 5.5M rows/s per process |
| Densest zoom 3 tile (1.63M points) | 0.30 s |
| Densest raw tile at zoom 9 and above | ≤ 124 ms; about 1 ms is typical at zoom 10 and above |
| Zoom 0 tile, 48% filter | 1.7 s |
| First viewport, 48% filter | 1.39 s at z1, 0.37 s at z3, 0.10–0.21 s at z5–13 |
| Aggregating 1.2M points inside a polygon | 0.78 s |
| Precomputed counts for zooms 0–8 | 171 MB, built in 5.5 s, 0.2–0.4 ms per tile |
| Sorted table build with indexes | about 35 s |
| BRIN index against B-tree on the key | 416 kB against 204 MB, equally fast |
| `ST_ClusterDBSCAN`, one zoom 3 tile, 1M points | 352 s, one cluster holding every point |

## Plan

Each step has a decision attached, and a step runs only if the one before it leaves
a target unmet.

1. **Load 10M rows** into the benchmark database (`task bench:load ROWS=10000000`).
   Done.
2. **Grid clusters on the existing GiST index (option 1).** Done; targets unmet at
   zooms 2 to 6, see the log.
   - Replace the DBSCAN query in `_clusters_sql` and `_zoom_tiles`, keeping the
     tile's properties (`cluster`, `point_count`, `cluster_id`, and fields for single
     points).
   - Update the tests that assume DBSCAN, run `task test:docker`, then benchmark at
     1M and 10M.
   - If every filtered viewport takes under 2 s and unfiltered tiles from zoom 9 up
     meet the p95 target, skip step 3.
3. **Order the table physically.** Try `CLUSTER` first (option 2), then the Morton key
   (option 3) if that is not enough. Benchmark again. `CLUSTER` done, with no gain
   while the table fits in memory; per-row costs and parallel workers were the
   bottleneck instead, see the log. The Morton key is still open, for dense tiles.
4. **Cap prewarming** at a configurable zoom, about 8, and measure prewarm time and
   cache size at 10M. Not started.
5. **Check the result visually** in the development UI. Choose the cell size (32 or
   64 px) and decide whether neighbouring cells within a parent cell should merge
   when their centroids are closer than the cluster radius. Not started; do this
   before step 4, since it decides whether the approach stays.
6. **Only if concurrent users push low-zoom filtered tiles past the targets,** add the
   pre-bucketed cube described under the options not pursued.

## Options not pursued

| Option | Status | Reason |
| --- | --- | --- |
| Per-tile `ST_ClusterDBSCAN` (current) | discarded | Measured above. Each tile clusters every match, and with `minpoints := 1` clusters chain into single giant ones at low zoom. |
| `ST_ClusterWithinWin` | discarded | Equivalent to DBSCAN with `minpoints` of 0, so it chains the same way. |
| `ST_ClusterKMeans` | discarded | Needs the whole set, and clusters are not stable between tiles. |
| Proximity clustering per tile with a buffer | discarded | DBSCAN components have no bounded extent, and greedy clustering depends on the order in which points are visited, so neighbouring tiles can disagree at their shared edge. |
| Clustering in the browser | out of scope | Excluded by the constraints. |
| H3 cells with `h3-pg` | discarded | Adds a database extension. H3 cells do not align with tiles, and their size on screen changes with latitude. |
| `ST_SquareGrid` or `ST_HexagonGrid` per tile | discarded | Generating cells and joining them per tile costs more than grouping by an integer. Hexagons also straddle tile edges. |
| `ST_GeoHash` cells | discarded | Geohash cells divide longitude and latitude, so they do not match Web Mercator tiles. |
| Elasticsearch, Martin, pg_tileserv | out of scope | Each adds a search engine or replaces the fixed tile endpoint, and none of them clusters by itself. |
| Precomputed MVT tiles beyond low zoom | discarded | Would need gigabytes per filter to save sub-millisecond queries. |
| Sampling at low zoom | discarded for now | Exact counts are affordable, and samples cannot answer rare filters. `TABLESAMPLE SYSTEM` samples whole blocks, which is wrong on a spatially sorted table. |
| Supercluster hierarchy built offline (`feature/prepared-clustering`) | deferred | Changes how clusters look, not how fast tiles are. It adds Node.js to the build, fixes cluster positions under a filter, and its filtered tiles still read every match. Kept as a visual reference for step 5. |
| Pre-bucketed cube for zooms 0 to 5 | deferred | Counts per cell for each combination of two or three categorical fields and binned years, for many users filtering at low zoom at once. It is a second code path, and it is the only option that needs numeric filters limited to fixed ranges. |
| Splitting polygons into interior and boundary cells | deferred | The plain GiST path already aggregates a polygon holding 1.2M points in 0.78 s. |
| Collapsing concurrent requests for the same uncached tile | deferred | A cache improvement, independent of clustering. |
| `CLUSTER` on the GiST index (option 2) | discarded for now | Cut a zoom 8 tile's heap pages from 22,936 to 1,143 with no measurable gain, because the table fits in shared buffers. It may matter when the table does not. |
| `ST_Transform` to Web Mercator per point | discarded | Each parallel worker initialises PROJ again, about 50 ms per tile. A formula gives the same coordinates. |
| Preloading PostGIS (`shared_preload_libraries`) | discarded | No measurable change: library loading is not what makes parallel workers slow. |
| No parallel workers (`max_parallel_workers_per_gather = 0`) | discarded | Makes small tiles 5 to 8 times faster but the unfiltered zoom 0 tile 70% slower. A higher `parallel_setup_cost` keeps both. |

## Experiment log

### 2026-12-01: benchmark harness and containerised tests

- Added `task bench:up`, `bench:load`, `bench:run` and `bench:down`. They use a tuned
  PostGIS under a separate Compose project, deterministic synthetic data, and direct
  `_mvt` calls with no HTTP and no cache.
- Added `task test:docker`. The run gave 134 passed and 1 skipped, the browser script
  test, which needs Node.

### 2026-12-01: baseline on `main`

- 100K and 1M rows; see [Baseline](#baseline).
- Result: only raw tiles above zoom 14 meet the targets.
- Decision: no 10M run on `main`. Proceed with grid clusters per tile, then add
  physical ordering only if the measurements require it.

### 2026-12-01: grid clusters on the GiST index (option 1), 10M rows

- `_clusters_sql` groups points into cells and keeps the cells of the requested
  tile. On-demand tiles read only the points in the tile's bounds, widened by one MVT
  pixel, through the existing GiST index. Prewarming groups the whole collection once
  per zoom. Singletons fetch their fields by primary key, because `any_value()`
  needs PostgreSQL 16.
- Tests: 135 passed, 1 skipped. New test: at every zoom, each point is counted once,
  in a tile that shows its cluster.
- Results at 10M rows (code at `1611914`), with the z0 tile and the sum of the 12
  viewport tiles at each zoom:

  | Filter | Matches | z0 tile | z2 | z4 | z6 | z8 | z10 | Slowest tile, z2–z6 |
  | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
  | none | 10,000,000 | 8.16 s | 10.65 s | 3.57 s | 3.76 s | 1.57 s | 1.01 s | 2.02 s |
  | category | 599,618 | 0.99 s | 3.28 s | 1.49 s | 1.22 s | 1.10 s | 0.07 s | 0.83 s |
  | numeric range | 2,062,854 | 1.78 s | 6.20 s | 2.39 s | 1.85 s | 1.07 s | 1.02 s | 0.86 s |
  | date range | 384,749 | 0.80 s | 2.88 s | 1.48 s | 1.11 s | 1.10 s | 0.06 s | 0.39 s |
  | polygon | 1,554,038 | 1.47 s | 4.52 s | 3.18 s | 3.14 s | 1.54 s | 0.15 s | 1.44 s |
  | combined | 207,909 | 0.75 s | 3.66 s | 1.90 s | 1.39 s | 1.06 s | 0.08 s | 0.75 s |

  From zoom 12 up, every viewport takes at most 0.05 s. For comparison, `main` needed
  11.3 s for the zoom 8 category viewport at 1M rows; this takes 1.10 s at 10M.
- Filtered viewports meet the 2 s target at zoom 0 and from zoom 8 up. They miss at
  zoom 2 for every filter, and at zooms 4 to 6 for the range and polygon filters.
  Unfiltered tiles from zoom 8 up meet the 200 ms target on demand. Lower zooms rely
  on prewarming, because the unfiltered zoom 0 tile takes 8.2 s.
- `EXPLAIN (ANALYZE, BUFFERS)` shows two costs:
  - Rows are scattered. A zoom 8 tile's 61,401 points sit on 22,936 heap pages, so
    a dense tile reads about one page per point.
  - Parallel workers slow small tiles down. The same zoom 8 category tile takes 89 ms
    with 4 workers and 32 ms with none; a zoom 10 unfiltered tile takes 32 ms with a
    worker and 10 ms without. JIT plays no part: timings are the same with it off.
- Decision: physically order the table (step 3, starting with `CLUSTER`), then
  revisit parallel workers, since reading fewer pages lowers the cost the planner
  estimates.

### 2026-12-01: physical order, projection and parallel workers, 10M rows

Each row adds one change to the previous one. Times are the zoom 0 tile and the sum
of the 12 viewport tiles at the given zoom.

| Change | category z0 | category z2 | category z8 | range z2 | polygon z4 | none z0 | none z8 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Grid on the GiST index (`1611914`) | 0.99 s | 3.28 s | 1.10 s | 6.20 s | 3.18 s | 8.16 s | 1.57 s |
| `CLUSTER` on the GiST index | 1.09 s | 3.31 s | 1.06 s | 6.26 s | 3.22 s | 7.69 s | 1.65 s |
| Mercator formula instead of `ST_Transform` (`8e13e85`) | 0.67 s | 2.58 s | 1.06 s | 2.78 s | 2.30 s | 5.02 s | 1.19 s |
| `parallel_setup_cost = 200000` | 1.13 s | 1.56 s | 0.13 s | 2.42 s | 2.29 s | 5.10 s | 0.54 s |

- `CLUSTER` took 39 s and shrank the table from 1,868 MB to 1,800 MB. It cut a zoom 8
  tile's heap pages from 22,936 to 1,143, but the table fits in shared buffers, so
  every page was already a memory hit and the time did not change.
- With `ST_Transform`, each parallel worker initialised PROJ again. Removing it took
  the unfiltered zoom 10 tile from 90 ms to 6 ms. A test checks that the formula
  agrees with `ST_Transform` to within 1 µm.
- Starting parallel workers costs about 20 ms on this VM even for a trivial query
  (26 ms for three workers). Zoom 4 to 8 tiles took about 88 ms with four workers and
  10 to 15 ms without. Disabling parallel query made the unfiltered zoom 0 tile 70%
  slower, while `parallel_setup_cost = 200000` keeps workers for large scans only. It
  is now part of `benchmarks/compose.yml`, and deployments serving large collections
  should consider it. Preloading PostGIS did not help.
- The cache key now names the clustering method, so tiles prewarmed by DBSCAN are not
  served after an upgrade.
- Against the targets, with all changes:
  - Filtered viewports meet 2 s at zoom 0, and from zoom 4 up except the polygon at
    zooms 4 and 6 (2.2–2.3 s). At zoom 2, only the category filter meets it (1.56 s);
    the range takes 2.42 s and the polygon 4.43 s.
  - Unfiltered tiles from zoom 8 up meet 200 ms on demand, at 59 ms or less.
- What remains is tiles with a million or more points in their bounds, at 0.5 to
  2.2 s each, with cost proportional to the points read. The next lever is a stored
  key and coordinates (option 3), which avoid reading each point's geometry.
