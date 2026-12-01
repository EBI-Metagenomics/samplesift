# Prepared clusters and tile caching

SampleSift prepares one proximity hierarchy for each spatial collection.
PostgreSQL stores the nodes and source memberships.
The MVT endpoint uses this hierarchy at every zoom.
Filters update counts within the original groups.
They do not change cluster positions or memberships.

## Preparation

Install the build dependency once in the installed package's `django/node` directory:

```sh
npm ci --prefix src/samplesift/django/node --ignore-scripts
```

The command above uses a source checkout.
For an installed wheel, locate the directory with:

```sh
python -c "from pathlib import Path; import samplesift.django; print(Path(samplesift.django.__file__).parent / 'node')"
```

Node.js and psycopg 3 are required during preparation.
Node is not needed to serve prepared tiles.
The OBIS Docker image includes the worker and its dependency.

Schema and content sync prepare spatial collections by default:

```sh
python manage.py samplesift_sync_schema --no-warm-cache
python manage.py samplesift_sync_content samples
```

The existing `--no-warm-cache` option skips hierarchy preparation.
It permits schema setup or bulk loading before one final build:

```sh
python manage.py samplesift_build_hierarchy samples --timeout 600
```

Without collection names, the build command prepares all spatial collections.
The timeout applies to the worker and each database statement.
`SAMPLESIFT_HIERARCHY_NODE` selects the executable; its default is `node`.
`SAMPLESIFT_HIERARCHY_NODE_HEAP_MB` defaults to 6144.
Preparation temporarily allocates 512 MB for index maintenance.
Large collections also need temporary disk space for exported data and staging tables.

## Fixed groups and exact counts

The hierarchy uses the pinned Supercluster implementation with a 512-pixel tile extent.
`SAMPLESIFT_CLUSTER_RADIUS_PIXELS` controls its radius.
`SAMPLESIFT_CLUSTER_MAX_ZOOM` defaults to 14 and accepts values through 24.
Above that level, individual points retain fixed positions and receive matching counts of zero or one.
Mercator positions clamp latitude to the projection's supported world bounds.
Dense individual-point views can still produce large tiles.

MVT properties are:

| Property | Meaning |
| --- | --- |
| `cluster_id` | Node identity within a prepared generation |
| `cluster` | Whether the original group contains multiple samples |
| `total_count` | Unfiltered sample count |
| `point_count` | Exact count matching the current CQL2 filter |
| `is_match` | Whether the matching count exceeds zero |

Tile bounds select nodes by their fixed positions.
Counts include all matching members of those nodes, including members outside the tile.
Zero-count nodes remain visible.
The frontend preserves circle sizes and renders zero-count nodes grey.
Singletons retain their public properties, record labels, and links even when their matching count is zero.
Filters control the query; they are not access-control rules.

## Invalidation and replacement

The schema command installs a statement-level write trigger on each spatial collection.
The trigger updates its entry in `samplesift_collection_version`.
It observes inserts, updates, deletes, truncation, and bulk SQL writes.

A prepared generation records that source version and its clustering settings.
Source changes or changed clustering settings make it stale.
Tiles return HTTP 503 with a rebuild instruction until preparation completes.
Per-record synchronisation does not rebuild millions of memberships after every save.
Run the build command after a batch, or schedule it through the host application's job runner.

Preparation reads a consistent snapshot.
A concurrent source write prevents publication of that snapshot.
The previous generation remains intact after a failed build.
A successful build atomically publishes its replacement and drops the superseded tables.
Advisory locks protect active tile readers during replacement.
Generated hierarchy tables stay outside Django migrations.

## Optional response caching

Django's `CACHES` setting enables MVT caching; otherwise tiles use prepared PostgreSQL rows directly.
`SAMPLESIFT_CACHE_ALIAS` can select another configured backend.
For multiple serving workers, use a shared backend such as Redis.

Cache keys include the collection version, prepared generation, tile coordinates,
clustering settings, and canonical filter expression.
An unfiltered tile cannot answer a new metadata filter.
The first filtered request counts matching source IDs within prepared memberships.
Exact-filter repeats reuse their MVT bytes.
`SAMPLESIFT_CACHE_TIMEOUT` controls response expiry and defaults to 3600 seconds.
No tiles are stored permanently through an all-zoom prewarming pass.
Old cache entries expire normally after replacement.

For concurrent PostgreSQL queries in Docker, configure adequate shared memory.
The OBIS example sets `shm_size: 1gb`.
