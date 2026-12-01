# Tile benchmarks

Times uncached clustered tiles over synthetic collections of any size, so clustering
approaches can be compared on the same data and viewports.
[Clustering at scale](../docs/clustering-at-scale.md) records the results and decisions.

```sh
task bench:up                  # tuned PostGIS + collection schema (separate volume)
task bench:load ROWS=1000000   # replace the collection with synthetic points
task bench:run                 # time every filter and zoom; prints a table
task bench:run -- --filters none,polygon --zooms 0,8 --timeout 60
task bench:down                # keeps the data; add -- --volumes to delete it
```

At 10M rows the load takes about 2.5 minutes and the database volume grows to about
3 GB. Check the free space in the Docker VM first: a full disk stops Postgres
mid-load.

The stack reuses the OBIS example image under its own Compose project
(`samplesift-bench`), so the development database is never touched. Scripts run
with `docker compose run --entrypoint`, which skips the example entrypoint: that
entrypoint deletes collection rows that have no source record. `src/` is mounted,
so `bench:run` measures the code that is currently checked out. Its label records
the branch and commit.

If `bench:load` stops between dropping and recreating the GiST index, rerun
`task bench:up` to recreate the index.

## Data

`generate.sql` writes a fixed-seed dataset into the OBIS collection table:

- 90% of points are Gaussian around 200 weighted hotspots, and 10% are uniform.
  Coordinates are rounded to about 100 m, so dense areas repeat locations.
  Hotspot 1, at 3°E 55°N, is the densest.
- `name`: 20 skewed categories (`species_00` is the most common).
- `depth`: 0–5000, skewed towards shallow values.
- `date`: 2000–2026, uniform.

## Measurements

`run.py` calls `_mvt()` directly, without HTTP or the tile cache.

- **Viewport:** the 4×3 tiles that a 1920×1080 screen shows around hotspot 1 at
  each zoom, using 512 px tiles.
- **Filters:** none, categorical, numeric range, date range, polygon, and a combined
  filter.
- **Clustering settings:** the library defaults (40 px radius, max zoom 14).
- **Timeouts:** a tile over `--timeout` is recorded as a timeout, and the rest of
  that viewport is skipped. A viewport whose tiles add up to more than `--timeout`
  is stopped and recorded as `over budget`, keeping the median and maximum so far.
- **Recorded per viewport:** median and maximum tile time, the sequential viewport
  total, and MVT bytes.

Results are written as JSON lines to `results/`, which is gitignored. Each file
starts with a metadata line listing the row count, the label, and the Postgres
settings in `compose.yml`.
