# Django collections

This document describes the currently implemented collection feature. It is a
small, synchronous foundation for the larger design in
[Spatial Collection Architecture](spatial-collection-architecture.md).

## Contract

A source model remains authoritative. A registered `SampleSiftCollection` declaration
creates a typed, derived table in the configured PostGIS database.

```python
# my_app/models.py
class Sample(models.Model):
    lat = models.FloatField()
    lon = models.FloatField()
    temperature = models.FloatField()
    species_name = models.CharField(max_length=255)
```

```python
# my_app/samplesift.py
from samplesift.django import Point, SampleSiftCollection, registry

from .models import Sample


@registry.register
class SampleCollection(SampleSiftCollection):
    fields = ["lat", "lon", "temperature", "species_name"]
    geometry = Point(longitude="lon", latitude="lat")

    class Meta:
        model = Sample
        database = "default"  # optional; this is the default
        api_name = "samples"

    class Query:
        default_ordering = ["-temperature"]
```

Django automatically imports `samplesift.py` from installed applications when
`SamplesiftDjangoConfig` starts. Registration validates the declaration, creates
the runtime Django model, and connects source-model save/delete signals.

## Collection schema

Collection tables are managed at runtime, not by host application migrations.
Their names are `samplesift_<source_model_snake_case>_collection` (for example,
`samplesift_sample_collection`) and their Django app label is
`samplesift_django`. If source model names collide across applications, set a
unique lowercase `Meta.table_name` explicitly.

Every row has a `source_pk` string primary key with a maximum length of 255 characters. Consequently, one collection
must receive data from exactly one source database alias. A collection's source
alias comes from `Meta.database`; it defaults to `default`.

`fields` accepts source scalar fields and forward foreign keys:

- Scalar fields retain their Django field type. `auto_now` and `auto_now_add`
  behaviour is disabled in the collection so source timestamps are preserved.
- A foreign key is stored as the target object's raw primary-key value; no
  cross-database foreign-key constraint is created.
- Many-to-many fields, reverse relations, generated fields, duplicates, and
  `source_pk` are rejected.

Use `Property` for an aliased, related, or computed typed column:

```python
from django.db import models
from samplesift.django import Property, SampleSiftCollection


class SampleCollection(SampleSiftCollection):
    fields = ["species_name"]
    display_name = Property(
        models.CharField(max_length=255, null=True),
        attr="species__display_name",
    )
    temperature_band = Property(models.CharField(max_length=20))

    class Meta:
        model = Sample

    @staticmethod
    def prepare_temperature_band(sample):
        return "warm" if sample.temperature >= 20 else "cool"
```

`attr` uses Django-style `__` traversal and returns `None` if an intermediate
value is `None`. `prepare_<property_name>(source_instance)` takes precedence
over `attr`; a property must define one of them.

### JSON metadata properties

Use a typed `Property` with a `prepare_<property_name>()` method for JSONB values.
For example, extract `lat` from a source model's `metadata` JSONField:

```python
from django.db import models
from samplesift.django import Property, SampleSiftCollection, registry

from .models import Sample


@registry.register
class SampleCollection(SampleSiftCollection):
    fields = ["species_name"]
    lat = Property(models.FloatField(null=True))

    class Meta:
        model = Sample

    @staticmethod
    def prepare_lat(sample):
        value = (sample.metadata or {}).get("lat")
        return None if value is None else float(value)
```

This example expects a JSON object with a numeric or null `lat` value.
A missing key produces `None`.
SampleSift stores the result in a typed, filterable collection column.
Keep `lat` outside `fields`; that list contains actual source-model fields.

`attr="metadata__lat"` does not support dictionary keys.
The current traversal uses Python attributes through `getattr()`.

`Point(longitude=..., latitude=...)` accepts numeric source fields or typed properties.
For example, add a `lon` property the same way and declare `geometry = Point(longitude="lon", latitude="lat")`.
Longitude and latitude properties must declare an integer, float, or decimal field.
If either coordinate is `None`, the geometry is `None`.
Zero is a valid coordinate.

`Point(field="location")` also accepts a `Property` with a GeoDjango `PointField` type.
Its resolver must return a GeoDjango point or `None`.
SampleSift copies the point before conversion to EPSG:4326.

## Storage and schema setup

Collection storage uses `SAMPLESIFT_DATABASE_ALIAS`, defaulting to Django's
`default` database. The selected database must use PostgreSQL; SampleSift raises
a configuration error when a non-PostgreSQL backend is selected. Spatial
collections require `django.contrib.gis.db.backends.postgis` and PostGIS.
To retain an existing `samplesift` target, set
`SAMPLESIFT_DATABASE_ALIAS = "samplesift"` explicitly. Changing the target does
not move or populate existing collection tables.

For local development:

```shell
docker compose up -d postgis
```

Then configure the default database (or set `SAMPLESIFT_DATABASE_ALIAS` to a
separate configured database) and run:

```shell
python manage.py samplesift_sync_schema
```

### Startup checks

`python manage.py runserver` checks registered collection tables before serving requests.
Missing tables produce `samplesift.E001`, with the database alias, table names, and setup command:

```text
SampleSift collection tables are missing: samplesift_sample_collection
HINT: Run python manage.py samplesift_sync_schema before starting the server.
```

Database connection or configuration failures produce `samplesift.E002`.
The check uses `SAMPLESIFT_DATABASE_ALIAS`, or `default` when unset.
It checks table existence, not schema drift or cache triggers.
Use `samplesift_sync_schema` for full schema validation.

Migration, schema setup, and other management commands remain usable before collection tables exist.
The OBIS demo already runs schema setup before its server starts.

Gunicorn and Uvicorn do not run Django's system checks automatically.
Include this check in their startup script before the server command:

```shell
python manage.py check --deploy --tag database
```

Stop startup if that command fails.
Django application initialisation alone does not query collection storage.

### Schema validation and cache setup

The command enables the `postgis` extension and creates missing registered
collection tables. It explicitly creates declared collection indexes, including the spatial GiST index.
Runtime models remain unmanaged by Django migrations.
Django's normal table creation skips indexes on unmanaged models, so the command creates these indexes separately.
Run the command again to repair indexes missing from existing tables:

```shell
python manage.py samplesift_sync_schema --no-warm-cache
```

Existing declared indexes must have the expected columns and access method.
Invalid, partial, expression-based, or incompatible indexes produce an index drift error.
The command preserves compatible indexes on subsequent runs.
Index creation uses normal PostgreSQL DDL and can block writes on a populated table.
Schedule large-table repairs during maintenance.

For spatial collections it also installs the write-version table
and triggers used by the tile cache. When a cache is configured, it then prewarms
the cache with unfiltered tiles; pass `--no-warm-cache` to skip this (see
[Tile caching](tile-cache.md)). It reports missing, extra, type-incompatible, or
nullability-incompatible columns as schema drift, including point geometry subtype and SRID. It does not alter or drop
existing table columns. The database user therefore needs permission to create the
PostGIS extension.

## Synchronisation semantics and limits

For normal Django ORM writes on the configured source alias:

1. `post_save` or `post_delete` schedules a callback using `transaction.on_commit()`.
2. A save callback reloads the source row and upserts its collection row.
3. A delete callback removes the row by `source_pk`.

The callback logs collection/source context and re-raises failures. A failed
collection write does not roll back the already committed source transaction.

Current limits:

- `QuerySet.update()`, raw SQL, and external imports do not trigger automatic synchronisation.
- Synchronisation has no queued delivery, retries, or source-version checks.
- Related-object changes do not trigger automatic collection updates.
- API facets are not supported.

When extending the feature, keep the target database disposable and derived;
do not add source-of-truth business state to collection tables.

### Refreshing collection content

Refresh every registered collection from its source records:

```shell
python manage.py samplesift_sync_content
```

Refresh one collection by its `Meta.api_name`, or its default API name:

```shell
python manage.py samplesift_sync_content samples
```

The command also supports collections without a spatial API.
Collection names must be unique when selecting one collection.

The command recomputes fields, prepared properties, and geometry for every source record.
It creates missing collection rows, updates existing rows, and removes orphaned collection rows.
It does not save source objects or invoke their save signals.
Use it after bulk imports, raw SQL updates, related-object changes, or resolver changes.

Missing collection tables produce an error before any selected collection is updated.
Run `python manage.py samplesift_sync_schema` first.
Content sync does not create or alter tables.

The command reads each collection's configured source database.
It writes to `SAMPLESIFT_DATABASE_ALIAS`, or `default` when unset.
It retains source primary keys in memory for orphan detection.
It does not lock source records or wrap the entire refresh in one transaction.
If interrupted, rerun the command.
Collection writes invalidate existing tiles when cache-version triggers are installed.
After each collection refresh, the command prewarms its unfiltered clustered tiles when a cache is configured.
Only selected spatial collections are warmed.
Use `--no-warm-cache` to skip prewarming:

```shell
python manage.py samplesift_sync_content samples --no-warm-cache
```

## Verification

All tests use PostgreSQL with PostGIS. Start the local service and run the full
suite with:

```shell
docker compose up -d postgis
uv run pytest
```

Run either group separately with:

```shell
uv run pytest tests --ignore=tests/integration
uv run pytest tests/integration
```

The test settings default to the Docker service at `127.0.0.1:55432`, with
database, user, and password `samplesift`. Override these using `POSTGRES_HOST`,
`POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, and `POSTGRES_PASSWORD`.
Django creates separate test databases for the `default` and `samplesift`
aliases; the configured user needs permission to create and drop databases and
enable PostGIS. The local Python environment also needs the GDAL and GEOS
libraries required by GeoDjango. `tests.postgis_settings` remains available as
an alias for the shared test settings. If Django cannot discover those libraries,
set `GDAL_LIBRARY_PATH` and `GEOS_LIBRARY_PATH` to their installed paths.

CI runs this suite in `.github/workflows/test-python.yml` against the same
PostGIS image and port; see [development checks](development.md#continuous-integration).

## Spatial query API

Mount the ready-made Django Ninja API in the host project's URL configuration:

```python
from django.urls import path
from samplesift.django.api import api as samplesift_api

urlpatterns = [path("samplesift/", samplesift_api.urls)]
```

Every API collection declares a WGS84 `geometry` and `Query.default_ordering`.
Its API name defaults to the source model class name converted to lowercase
kebab case (`AirQualitySample` becomes `air-quality-sample`); set the optional
unique `Meta.api_name` to override it. `Point` accepts a source GeoDjango point field
(`Point(field="location")`) or numeric longitude and latitude attributes. The
generated table has a spatial GiST index; run `samplesift_sync_schema` after
adding it.

Each API collection has discovery and two static `QUERY` endpoints:

- `GET /samplesift/collections/{api_name}/queryables` returns a JSON Schema document
  describing public queryables and their supported operators.
- `QUERY /samplesift/collections/{api_name}/tiles/{z}/{x}/{y}` returns a Mapbox Vector Tile.
  By default, through zoom 14 it groups filtered points by proximity in Web Mercator using
  PostGIS DBSCAN with a 40-pixel distance and a minimum of one point. Connected
  chains of nearby points form one cluster, so a cluster can span more than 40
  pixels. Clustering considers the entire filtered collection before selecting
  cluster centroids for a tile, ensuring adjacent tiles agree on membership. This
  can be expensive for large collections. Each query materializes the matching points
  and their Web Mercator projection once, before the ordered clustering window.
  Centroids reuse those projected coordinates.
  Ordering from the input queryset is discarded; clustering retains stable source-key ordering.
  This permits spatial filtering before sorting and prevents duplicate coordinate transformations.
  An uncached single-tile request still clusters the whole filtered collection.
  By default, at zoom 15 and above it returns
  individual points. Cluster IDs depend on membership and are not permanent.
- `QUERY /samplesift/collections/{api_name}/results` returns individual rows selected only by the body
  filters, ordering, and pagination; it is independent of map bounds.

The optional `filter` body property is a CQL2 JSON expression, for example
`{"op": ">=", "args": [{"property": "temperature"}, 10]}`. Supported
operators are `and`, `or`, `not`, `=`, `<>`, `in`, and `isNull`; numeric and
temporal fields also support `<`, `<=`, `>`, and `>=`. Comparisons and `in`
take a property on the left and a typed literal or non-empty literal list on the
right. `isNull` takes one property. Null comparisons are unknown, including
under `not`; only true expressions match. CQL2 JSON is the only filter language.
The former URLs and `filters` array are no longer supported.

Spatial collections also expose `geometry` with the `s_intersects` operator. Its
right operand is a GeoJSON Polygon or MultiPolygon in EPSG:4326, with longitude
and latitude coordinates. Polygon holes are supported, and points on any boundary
match. Invalid, empty, or out-of-range geometries are rejected. Null geometries
are unknown under this predicate, including under `not`.

```json
{"filter": {"op": "s_intersects", "args": [
  {"property": "geometry"},
  {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]}
]}}
```

This filter applies to both results and tiles, before tile clustering. The existing
filter complexity limit also applies to polygon coordinates.

All materialized scalar fields are queryable by default. Override public names,
operators, and UI metadata on the collection declaration:

```python
class Query:
    default_ordering = ["-temperature"]
    queryables = {
        "temperature": {
            "name": "water_temperature",
            "operators": ["=", ">=", "<=", "isNull"],
            "annotations": {"unit": "°C", "control": "range", "order": 1},
        },
    }
```

Hide a materialized field from filtering with `Query.exclude_queryables`:

```python
class Query:
    default_ordering = ["-temperature"]
    exclude_queryables = ["accession"]
```

Excluded fields are omitted from the discovery schema and rejected in filters
with a 422 error. They remain in results and tiles and can still be used for
sorting. Each name must be a materialized field; `Query.queryables` cannot
override an excluded field. Nothing is excluded implicitly, including the fields
named by `record_label` or `record_url`.

Overrides use materialized field names as keys; public names are used in filters.
Sorting and returned fields retain materialized field names. The discovery schema
describes types and capabilities, not observed data ranges. This is a SampleSift
contract inspired by OGC, not a claim of OGC API conformance.

Results accept either
offset pagination (with `total`) or cursor pagination (with `next_cursor`).
`/samplesift/openapi.json` is generated from the startup registry as OpenAPI 3.2.1
and includes a separate operation and schemas for every collection. Collections may set `Query.query_example` to a valid request body for both query
operations, and `Query.tile_example` to a dictionary of `z`, `x`, and `y` values for the tile
operation’s path parameter examples. Register API
collections during Django startup; registrations after `api.urls` is accessed are
rejected and require a process restart. Stock
MapLibre/Leaflet tile sources issue only `GET`, so use a small custom source
adapter to fetch MVT bytes with `QUERY`.

The interactive documentation displays the returned tile on a map above the raw
response, using the same request and preserving its response. MapLibre is loaded
from jsDelivr and the basemap from OpenStreetMap, so rendering requires access to
those services. The map shows the returned tile with an orange boundary at one
zoom level farther out; its features are decoded in the browser for display.
The preview appears for any `QUERY` response with content type
`application/vnd.mapbox-vector-tile`, taking the tile coordinates from the
operation's `{z}`, `{x}` and `{y}` path parameters, so it does not depend on the
URL shape.
Swagger UI's internal schema is adapted to display `QUERY`
operations; requests still use `QUERY` and the published OpenAPI schema remains
unchanged. Generated curl commands and their copy button also use `QUERY`.

### Record label and link

By default the map's record details and the results table identify a record by
its `source_pk`. Declare a readable label and a link to the record on `Meta`:

```python
class SampleCollection(SampleSiftCollection):
    fields = ["accession", "lat", "lon", "temperature"]
    geometry = Point(longitude="lon", latitude="lat")

    class Meta:
        model = Sample
        record_label = "accession"
        record_url = "https://www.ebi.ac.uk/ena/browser/view/{accession}"
```

- `record_label` names one materialized field or `source_pk`.
- `record_url` is an absolute `http://` or `https://` template. It needs at least
  one `{name}` placeholder, and each must name a materialized field or `source_pk`.
  Format specifications and conversions such as `{lat:.2f}` or `{lat!r}` are rejected.

Both are optional and validated at registration. They are published on the
collection's OpenAPI result schema as `x-samplesift-record`. The browser fills in
the placeholders from the clicked record's properties and URL-encodes the values.
Nothing extra is stored in the collection table or tiles, so changing them needs
only a restart, not `samplesift_sync_schema`. Use a `Property` to compute a
placeholder value that the source model does not hold directly. Label and URL
fields remain queryable unless listed in `Query.exclude_queryables`.

Spatial collection indexes use Django's PostgreSQL `GistIndex`; creating and
registering a spatial collection therefore requires Django's PostgreSQL support
and its database driver as well as the PostGIS database. Add
`django.contrib.postgres` to `INSTALLED_APPS` for spatial collections.

## API settings

SampleSift validates these global Django settings at startup. Configure them before
starting the application; restart after changing them. Defaults preserve the
standard API behavior.

| Setting | Default | Constraint |
| --- | ---: | --- |
| `SAMPLESIFT_FILTER_MAX_DEPTH` | 20 | Non-negative integer |
| `SAMPLESIFT_FILTER_MAX_NODES` | 500 | Positive integer |
| `SAMPLESIFT_DEFAULT_PAGE_SIZE` | 100 | Positive integer, no greater than the maximum page size |
| `SAMPLESIFT_MAX_PAGE_SIZE` | 500 | Positive integer |
| `SAMPLESIFT_CLUSTER_RADIUS_PIXELS` | 40 | Positive integer |
| `SAMPLESIFT_CLUSTER_MAX_ZOOM` | 14 | Non-negative integer |
| `SAMPLESIFT_CACHE_ALIAS` | `default` when explicitly configured | Name of a configured Django cache |
| `SAMPLESIFT_CACHE_TIMEOUT` | 3600 | Positive integer, in seconds |
| `SAMPLESIFT_MAP_LAYER_OVERRIDES` | `{}` | Dict of layer IDs to dicts of layer settings, JSON-serializable; see [Map layers](#map-layers) |

Filter depth starts at zero; the node limit counts all objects, arrays, and
scalar values in the expression. The clustering radius is measured in pixels;
clustering applies through the configured maximum zoom, inclusive. Increasing
filter or page limits can increase resource use.

Vector tiles are cached only when the application explicitly configures Django's
`CACHES` setting, or selects a cache with `SAMPLESIFT_CACHE_ALIAS`. The cache
includes both clustered and individual-point tiles. A tile cached at request time
expires `SAMPLESIFT_CACHE_TIMEOUT` seconds after it is stored and is then recomputed
on its next request. Use a shared cache backend when running multiple workers,
since local-memory caches are per process.

Cache keys contain the collection's version: the time of the last write to its
table, which a database trigger records. Any write changes the version and makes
earlier tiles unreachable, including `QuerySet.update()`, raw SQL, and bulk loads.
`samplesift_sync_schema` installs the trigger. Until it has run, tiles are not
cached. Cache entries are bypassed while the collection database connection is
inside a transaction.

`samplesift_sync_schema` also prewarms the clustered zooms (0 to
`SAMPLESIFT_CLUSTER_MAX_ZOOM`) for the unfiltered query. Prewarmed tiles never expire,
so configure the cache backend to evict entries when it is full. Run the command
again after loading data to warm the new version.
[Tile caching](tile-cache.md) explains the keys, invalidation, and prewarming in
detail.

The [OBIS example](../examples/obis/README.md#tile-caching) configures Django's
Redis cache in Docker Compose and shows how to inspect cached tile keys.

## Map layers

The `{% samplesift %}` tag renders the default map layers. To load a layer from a
different tile server, for example a self-hosted WorldCover copy, set
`SAMPLESIFT_MAP_LAYER_OVERRIDES`:

```python
SAMPLESIFT_MAP_LAYER_OVERRIDES = {
    "worldcover-2021": {
        "tiles": ["https://tiles.example.org/worldcover-2021/{z}/{x}/{y}.png"],
        "maxZoom": 14,
    },
}
```

Keys are layer IDs and values use the frontend's `RasterMapLayer` field names. Each
value is merged onto that layer, so attribution, legend and other settings are kept.
Pass `map_layer_overrides=` to one tag to replace the setting for that embed:

```django
{% samplesift "occurrences" map_layer_overrides=overrides %}
```

Django checks only the shape. The browser checks layer IDs and fields and shows a
layer error on the map if they are invalid. The value is rendered as an escaped
`map-layer-overrides` attribute, with no inline script. See
[Replace a layer's tiles](../frontend/packages/components/README.md#replace-a-layers-tiles),
which also covers attribution for self-hosted tiles.
