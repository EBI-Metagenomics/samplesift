"""Verify fixed hierarchy geometry, exact counts, zero groups, and invalidation."""

from typing import ClassVar

import pytest
from django.contrib.gis.geos import Point as GeoPoint
from django.db import connection, models
from ninja.errors import HttpError

from samplesift.django import Point, SampleSiftCollection
from samplesift.django.cache import tile_key, version_ddl
from samplesift.django.hierarchy import (
    MANIFEST,
    build_hierarchy,
    clusters_sql,
    manifest,
)
from samplesift.django.registry import CollectionRegistry


class HierarchySource(models.Model):
    lon = models.FloatField()
    lat = models.FloatField()
    depth = models.FloatField()

    class Meta:
        app_label = "samplesift_hierarchy_tests"


class HierarchyCollection(SampleSiftCollection):
    fields: ClassVar[list[str]] = ["depth"]
    geometry = Point(longitude="lon", latitude="lat")

    class Meta:
        model = HierarchySource

    class Query:
        default_ordering: ClassVar[list[str]] = ["depth"]


_registry = CollectionRegistry()
_registry.register(HierarchyCollection)


@pytest.fixture
def hierarchy(settings, monkeypatch):
    settings.SAMPLESIFT_CLUSTER_MAX_ZOOM = 3
    monkeypatch.setattr("samplesift.django.hierarchy.registry", _registry)
    monkeypatch.setattr("samplesift.django.api.registry", _registry)
    model = _registry.get_model(HierarchyCollection)
    with connection.schema_editor() as editor:
        editor.create_model(model)
        for sql, params in version_ddl(model._meta.db_table):
            editor.execute(sql, params)
    model.objects.bulk_create(
        [
            model(
                source_pk='a\t\n\\"',
                depth=100,
                geometry=GeoPoint(2.17, 41.38, srid=4326),
            ),
            model(source_pk="b", depth=900, geometry=GeoPoint(2.18, 41.38, srid=4326)),
            model(source_pk="c", depth=50, geometry=GeoPoint(-120, -40, srid=4326)),
            model(source_pk="d", depth=20, geometry=GeoPoint(-120.01, -40, srid=4326)),
            model(source_pk="null", depth=900, geometry=None),
        ]
    )
    generations = []
    yield model, generations
    with connection.cursor() as cursor:
        for data in generations:
            cursor.execute(f'DROP TABLE IF EXISTS "{data["nodes"]}"')
            cursor.execute(f'DROP TABLE IF EXISTS "{data["members"]}"')
        cursor.execute("SELECT to_regclass(%s)", [MANIFEST])
        if cursor.fetchone()[0]:
            cursor.execute(
                f"DELETE FROM {MANIFEST} WHERE collection=%s", [model._meta.db_table]
            )
    with connection.schema_editor() as editor:
        editor.delete_model(model)


def rows(query, z=0):
    sql, params = clusters_sql(HierarchyCollection, query, z)
    with connection.cursor() as cursor:
        cursor.execute(
            sql
            + " SELECT cluster_id,point_count,total_count,ST_X(centroid),ST_Y(centroid),is_match FROM clusters ORDER BY cluster_id",
            params,
        )
        return cursor.fetchall()


@pytest.mark.django_db(transaction=True)
def test_filter_preserves_clusters_centroids_and_zero_groups(hierarchy):
    model, generations = hierarchy
    built = build_hierarchy(HierarchyCollection)
    generations.append(built)
    assert built["samples"] == 4
    for z in range(5):
        base = rows(model.objects.all(), z)
        filtered = rows(model.objects.filter(depth__gt=500), z)
        none = rows(model.objects.filter(depth__gt=1000), z)
        assert sum(row[1] for row in base) == 4
        assert sum(row[1] for row in filtered) == 1
        assert len(base) == len(filtered) == len(none)
        assert all(a[0] == b[0] and a[2:5] == b[2:5] for a, b in zip(base, filtered))
        assert all(row[1] == 0 and not row[5] for row in none)


@pytest.mark.django_db(transaction=True)
def test_generation_and_collection_writes_invalidate_hierarchy(hierarchy):
    model, generations = hierarchy
    with pytest.raises(HttpError, match="Prepare"):
        manifest(HierarchyCollection)
    first = build_hierarchy(HierarchyCollection)
    generations.append(first)
    key = tile_key(HierarchyCollection, first["version"], {}, 0, 0, 0)
    second = build_hierarchy(HierarchyCollection)
    generations.append(second)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT to_regclass(%s),to_regclass(%s)", [first["nodes"], first["members"]]
        )
        assert cursor.fetchone() == (None, None)
    assert key != tile_key(HierarchyCollection, second["version"], {}, 0, 0, 0)
    model.objects.filter(source_pk="b").update(depth=0)
    with pytest.raises(HttpError, match="stale"):
        manifest(HierarchyCollection)


@pytest.mark.django_db(transaction=True)
def test_failed_build_preserves_published_generation(hierarchy, monkeypatch):
    import subprocess

    _, generations = hierarchy
    first = build_hierarchy(HierarchyCollection)
    generations.append(first)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_class WHERE relname LIKE 'samplesift_hn_%' OR relname LIKE 'samplesift_hm_%'"
        )
        before = cursor.fetchone()[0]
    monkeypatch.setattr(
        "samplesift.django.hierarchy.subprocess.run",
        lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired("node", 1)),
    )
    with pytest.raises(subprocess.TimeoutExpired):
        build_hierarchy(HierarchyCollection)
    assert manifest(HierarchyCollection)["generation"] == first["generation"]
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_class WHERE relname LIKE 'samplesift_hn_%' OR relname LIKE 'samplesift_hm_%'"
        )
        assert cursor.fetchone()[0] == before


@pytest.mark.django_db(transaction=True)
def test_empty_collection_and_mercator_poles(hierarchy):
    from samplesift.django.api import _mvt

    model, generations = hierarchy
    model.objects.all().delete()
    generations.append(build_hierarchy(HierarchyCollection))
    assert _mvt(HierarchyCollection, model.objects.all(), 0, 0, 0) == b""
    model.objects.create(
        source_pk="pole", depth=900, geometry=GeoPoint(180, 90, srid=4326)
    )
    generations.append(build_hierarchy(HierarchyCollection))
    prepared = rows(model.objects.all())
    assert sum(r[1] for r in prepared) == 1
    assert abs(prepared[0][4]) <= 20037508.34278925
    assert _mvt(HierarchyCollection, model.objects.all(), 0, 0, 0)


@pytest.mark.django_db(transaction=True)
def test_rebuild_waits_for_reader_before_deleting_old_tables(hierarchy):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import connections

    from samplesift.django.hierarchy import reading

    _, generations = hierarchy
    first = build_hierarchy(HierarchyCollection)
    generations.append(first)
    publishing = Event()

    def rebuild():
        def capture(execute, sql, params, many, context):
            if sql.startswith("SELECT pg_advisory_xact_lock("):
                publishing.set()
            return execute(sql, params, many, context)

        try:
            with connection.execute_wrapper(capture):
                return build_hierarchy(HierarchyCollection)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with reading(HierarchyCollection):
            future = executor.submit(rebuild)
            assert publishing.wait(10)
            assert not future.done()
            with connection.cursor() as cursor:
                cursor.execute("SELECT to_regclass(%s)", [first["nodes"]])
                assert cursor.fetchone()[0] is not None
        second = future.result(timeout=10)
        generations.append(second)
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)", [first["nodes"]])
        assert cursor.fetchone()[0] is None


@pytest.mark.django_db(transaction=True)
def test_prepare_command_selects_spatial_collections(hierarchy, monkeypatch):
    from io import StringIO

    from django.core.management import call_command
    from django.core.management.base import CommandError

    _, generations = hierarchy
    monkeypatch.setattr(
        "samplesift.django.management.commands.samplesift_build_hierarchy.registry",
        _registry,
    )
    with pytest.raises(CommandError, match="registered spatial"):
        call_command("samplesift_build_hierarchy", "missing")
    output = StringIO()
    call_command(
        "samplesift_build_hierarchy", HierarchyCollection.api_name(), stdout=output
    )
    generations.append(manifest(HierarchyCollection))
    assert "4 samples" in output.getvalue()
