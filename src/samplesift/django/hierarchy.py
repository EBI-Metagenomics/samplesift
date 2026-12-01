"""Persistent proximity hierarchies with fixed geometry and exact filtered counts."""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connections, transaction
from ninja.errors import HttpError

from .cache import collection_version
from .config import get_settings
from .registry import registry

MANIFEST = "samplesift_hierarchy_manifest"
FORMAT_VERSION = 2


def manifest(collection: Any) -> dict[str, Any]:
    """Return the current prepared hierarchy or reject missing and stale data."""
    connection = connections[registry.target_database()]
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", [MANIFEST])
        if cursor.fetchone()[0] is None:
            raise HttpError(
                503, "Prepare the hierarchy with samplesift_build_hierarchy."
            )
        cursor.execute(
            f"SELECT data FROM {MANIFEST} WHERE collection=%s",
            [collection.table_name()],
        )
        row = cursor.fetchone()
    if row is None:
        raise HttpError(503, "Prepare the hierarchy with samplesift_build_hierarchy.")
    data = json.loads(row[0]) if isinstance(row[0], str) else row[0]
    config = get_settings()
    if (
        data["version"] != collection_version(collection, connection.alias)
        or data["radius"] != config.cluster_radius_pixels
        or data["max_zoom"] != config.cluster_max_zoom
        or data["format"] != FORMAT_VERSION
    ):
        raise HttpError(503, "The hierarchy is stale; run samplesift_build_hierarchy.")
    return data


def build_hierarchy(collection: Any, *, timeout: int = 600) -> dict[str, Any]:
    """Build and atomically publish a hierarchy without changing source rows.

    :param collection: Registered spatial collection.
    :param timeout: Maximum Node worker runtime in seconds.
    :return: Build phases, storage sizes, and generation metadata.
    """
    connection = connections[registry.target_database()]
    config = get_settings()
    if collection.geometry is None or config.cluster_max_zoom > 24:
        raise ImproperlyConfigured(
            "Hierarchies require spatial collections and cluster_max_zoom <= 24."
        )
    reserved = {
        "cluster",
        "cluster_id",
        "point_count",
        "total_count",
        "is_match",
        "centroid",
    }
    if reserved.intersection(collection.collection_fields()):
        raise ImproperlyConfigured(
            "Hierarchy feature property names conflict with collection fields."
        )
    builder = Path(__file__).with_name("node") / "build.mjs"
    generation = uuid.uuid4().hex
    nodes, members = f"samplesift_hn_{generation}", f"samplesift_hm_{generation}"
    source = connection.ops.quote_name(collection.table_name())
    begin = time.perf_counter()
    timings = {}
    # One snapshot ties the exported memberships to the collection version.
    with tempfile.TemporaryDirectory(prefix="samplesift-hierarchy-") as folder:
        directory = Path(folder)
        with transaction.atomic(using=connection.alias):
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                cursor.execute("SET LOCAL maintenance_work_mem='512MB'")
                cursor.execute(
                    "SELECT set_config('statement_timeout',%s,true)",
                    [str(timeout * 1000)],
                )
                version = collection_version(collection, connection.alias)
                if version is None:
                    raise ImproperlyConfigured(
                        "Run samplesift_sync_schema --no-warm-cache first."
                    )
                cursor.execute(
                    f"SELECT count(*) FROM {source} WHERE geometry IS NOT NULL"
                )
                count = cursor.fetchone()[0]
                # JSON escapes every control character, so these CSV control delimiters
                # cannot occur in the single JSON column. COPY preserves JSON backslashes.
                sql = f"COPY (SELECT json_build_array(source_pk,ST_X(geometry),ST_Y(geometry)) FROM {source} WHERE geometry IS NOT NULL ORDER BY source_pk) TO STDOUT WITH (FORMAT csv, DELIMITER E'\\x02', QUOTE E'\\x01')"
                with (
                    (directory / "points.jsonl").open("wb") as output,
                    cursor.cursor.copy(sql) as copy,
                ):
                    for block in copy:
                        output.write(block)
            timings["source_export_seconds"] = time.perf_counter() - begin
            subprocess.run(
                [
                    getattr(settings, "SAMPLESIFT_HIERARCHY_NODE", "node"),
                    f"--max-old-space-size={getattr(settings, 'SAMPLESIFT_HIERARCHY_NODE_HEAP_MB', 6144)}",
                    str(builder),
                    str(directory),
                    str(count),
                    str(config.cluster_max_zoom),
                    str(config.cluster_radius_pixels),
                ],
                check=True,
                timeout=timeout,
            )
            timings["worker"] = json.loads((directory / "build.json").read_text())
            copied = time.perf_counter()
            with connection.cursor() as cursor:
                cursor.execute(
                    f"CREATE TABLE {nodes} (node_id integer PRIMARY KEY, parent_id integer, zmin smallint NOT NULL, zmax smallint NOT NULL, total_count integer NOT NULL, source_pk text, lon float8 NOT NULL, lat float8 NOT NULL, centroid geometry(Point,3857) GENERATED ALWAYS AS (ST_Transform(ST_SetSRID(ST_MakePoint(lon,lat),4326),3857)) STORED)"
                )
                cursor.execute(
                    f"CREATE TABLE {members} (source_pk text PRIMARY KEY, path integer[] NOT NULL)"
                )
                for table, name in ((nodes, "nodes.csv"), (members, "members.csv")):
                    with (
                        (directory / name).open("rb") as input_file,
                        cursor.cursor.copy(
                            f"COPY {table} FROM STDIN WITH (FORMAT csv, DELIMITER E'\\t')"
                        ) as copy,
                    ):
                        while block := input_file.read(1048576):
                            copy.write(block)
                timings["database_import_seconds"] = time.perf_counter() - copied
                indexed = time.perf_counter()
                cursor.execute(f"CREATE INDEX ON {nodes} (zmin,zmax)")
                cursor.execute(f"CREATE INDEX ON {nodes} USING gist (centroid)")
                cursor.execute(f"CREATE INDEX ON {members} USING gin (path)")
                cursor.execute(f"ANALYZE {nodes}")
                cursor.execute(f"ANALYZE {members}")
                timings["database_index_seconds"] = time.perf_counter() - indexed
                # Locking the version row detects writes since the export snapshot.
                cursor.execute(
                    "SELECT table_name FROM samplesift_collection_version WHERE table_name=%s FOR UPDATE",
                    [collection.table_name()],
                )
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                    [collection.table_name()],
                )
                cursor.execute(
                    f"CREATE TABLE IF NOT EXISTS {MANIFEST} (collection text PRIMARY KEY,data jsonb NOT NULL)"
                )
                cursor.execute(
                    f"SELECT data FROM {MANIFEST} WHERE collection=%s",
                    [collection.table_name()],
                )
                previous = cursor.fetchone()
                data = {
                    "format": FORMAT_VERSION,
                    "generation": generation,
                    "version": version,
                    "nodes": nodes,
                    "members": members,
                    "samples": count,
                    "radius": config.cluster_radius_pixels,
                    "max_zoom": config.cluster_max_zoom,
                    "timings": timings,
                }
                cursor.execute(
                    "SELECT pg_total_relation_size(%s),pg_total_relation_size(%s)",
                    [nodes, members],
                )
                data["node_bytes"], data["membership_bytes"] = cursor.fetchone()
                data["total_seconds"] = time.perf_counter() - begin

                cursor.execute(
                    f"INSERT INTO {MANIFEST} VALUES (%s,%s::jsonb) ON CONFLICT(collection) DO UPDATE SET data=excluded.data",
                    [collection.table_name(), json.dumps(data)],
                )
                if previous:
                    old = (
                        json.loads(previous[0])
                        if isinstance(previous[0], str)
                        else previous[0]
                    )
                    for table in (old["nodes"], old["members"]):
                        cursor.execute(f"DROP TABLE IF EXISTS {connection.ops.quote_name(table)}")
    return data


def clusters_sql(
    collection: Any,
    query: Any,
    z: int,
    *,
    tiles: list[tuple[int, int]] | None = None,
) -> tuple[str, list[Any]]:
    """Select prepared groups and count matching source rows within each group.

    :param collection: Registered spatial collection.
    :param query: Validated source filter queryset.
    :param z: Requested zoom.
    :param tiles: Optional output tile coordinates.
    :return: SQL CTEs and parameters for MVT or diagnostic output.
    """
    from .api import _public_fields

    connection = connections[registry.target_database()]
    quote = connection.ops.quote_name
    data = manifest(collection)
    nodes, members = quote(data["nodes"]), quote(data["members"])
    level = min(z, data["max_zoom"] + 1)
    params: list[Any] = [level, level]
    where = ""
    if tiles is not None:
        predicates = []
        margin = 2 * 20037508.342789244 / 2**z / 4096
        for x, y in tiles:
            predicates.append("centroid && ST_Expand(ST_TileEnvelope(%s,%s,%s),%s)")
            params.extend([z, x, y, margin])
        where = " AND (" + " OR ".join(predicates or ["false"]) + ")"
    candidates = f"WITH candidates AS MATERIALIZED (SELECT * FROM {nodes} WHERE zmin<=%s AND zmax>=%s{where})"
    if z <= 4 and tiles is not None:
        # Coarse envelopes also cover millions of fine-level nodes. The fence
        # selects the small active level before testing those envelopes.
        candidates = f"WITH active_level AS MATERIALIZED (SELECT * FROM {nodes} WHERE zmin<=%s AND zmax>=%s), candidates AS MATERIALIZED (SELECT * FROM active_level WHERE true{where})"
    filtered = bool(query.query.where)
    count_join = ""
    number = "n.total_count"
    centroid = "n.centroid"
    if filtered:
        columns = ["source_pk"]
        base, values = query.order_by().values(*columns).query.sql_with_params()
        params.extend(values)
        candidates += f""", filtered AS ({base}), counts AS (
            SELECT m.path[{level + 1}] AS node_id,count(*) AS n
            FROM {members} m JOIN filtered f ON f.source_pk=m.source_pk
            WHERE m.path && ARRAY(SELECT node_id FROM candidates)
            GROUP BY m.path[{level + 1}])"""
        count_join = " LEFT JOIN counts c ON c.node_id=n.node_id"
        number = "coalesce(c.n,0)"
    fields = ", ".join(
        f"singleton.{quote(name)}"
        for name in ["source_pk", *_public_fields(collection)]
    )
    source = quote(collection.table_name())
    sql = (
        candidates
        + f""", clusters AS (
        SELECT {fields}, n.total_count>1 AS cluster,{number} AS point_count,
            n.total_count,{number}>0 AS is_match,n.node_id::text AS cluster_id,{centroid} AS centroid
        FROM candidates n{count_join} LEFT JOIN {source} singleton ON singleton.source_pk=n.source_pk)"""
    )
    return sql, params


@contextmanager
def reading(collection: Any):
    """Keep published tables alive for a complete tile read."""
    connection = connections[registry.target_database()]
    with transaction.atomic(using=connection.alias):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,0))",
                [collection.table_name()],
            )
        yield
