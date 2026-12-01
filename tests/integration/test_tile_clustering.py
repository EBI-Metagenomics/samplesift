from typing import ClassVar

import pytest
from django.db import connection, models

from samplesift.django import Point, SampleSiftCollection
from samplesift.django.api import _apply_filters, _mvt, _queryables
from samplesift.django.registry import CollectionRegistry


@pytest.mark.django_db(transaction=True)
def test_grid_clusters_stay_in_their_tile_and_respect_filters() -> None:
    class Source(models.Model):
        lon = models.FloatField()
        lat = models.FloatField()
        label = models.CharField(max_length=30)

        class Meta:
            app_label = "samplesift_tile_tests"

    class Collection(SampleSiftCollection):
        fields: ClassVar[list[str]] = ["label"]
        geometry = Point(longitude="lon", latitude="lat")

        class Meta:
            model = Source

        class Query:
            default_ordering: ClassVar[list[str]] = ["label"]

    from django.contrib.gis.geos import Point as GeoPoint

    local = CollectionRegistry()
    local.register(Collection)
    assert _queryables(Collection)["geometry"][0].json_schema()["x-samplesift"]["operators"] == ["s_intersects"]
    model = local.get_model(Collection)
    with connection.schema_editor() as editor:
        editor.execute("CREATE EXTENSION IF NOT EXISTS postgis")
        editor.create_model(model)
    try:
        model.objects.bulk_create([
            model(source_pk="a", label="keep", geometry=GeoPoint(-0.1, 10, srid=4326)),
            model(source_pk="b", label="keep", geometry=GeoPoint(0.2, 10, srid=4326)),
            model(source_pk="c", label="remove", geometry=GeoPoint(0.3, 10, srid=4326)),
        ])

        def features(query, x):
            captured = []

            def capture(execute, sql, params, many, context):
                captured.append((sql, params))
                return execute(sql, params, many, context)

            with connection.execute_wrapper(capture):
                _mvt(Collection, query, 2, x, 1)
            sql, params = captured[-1]
            sql = sql.replace(
                "COALESCE(ST_AsMVT(tile, %s, 4096, 'geom' ORDER BY tile.cluster_id), ''::bytea)",
                "COALESCE(json_agg(row_to_json(tile)) FILTER (WHERE geom IS NOT NULL), '[]'::json)",
            )
            with connection.cursor() as cursor:
                # Drop the layer name that the replaced aggregate consumed.
                cursor.execute(sql, [*params[:-6], *params[-5:]])
                return cursor.fetchone()[0]

        # a is in the western tile; b and c share a cell in the eastern one.
        assert [(f["source_pk"], f["point_count"]) for f in features(model.objects.all(), 1)] == [("a", 1)]
        east = features(model.objects.all(), 2)
        assert [(f["source_pk"], f["point_count"], f["cluster"]) for f in east] == [(None, 2, True)]
        single = features(model.objects.filter(label="keep"), 2)
        assert [(f["source_pk"], f["point_count"], f["label"]) for f in single] == [("b", 1, "keep")]

        polygon = {"type": "Polygon", "coordinates": [[[0, 9], [1, 9], [1, 11], [0, 11], [0, 9]]]}
        spatial_filter = {"op": "s_intersects", "args": [{"property": "geometry"}, polygon]}
        filtered = _apply_filters(model.objects.all(), Collection, {"filter": spatial_filter})
        assert set(filtered.values_list("source_pk", flat=True)) == {"b", "c"}
        assert features(filtered, 2)[0]["point_count"] == 2
        combined = {"op": "and", "args": [spatial_filter, {"op": "=", "args": [{"property": "label"}, "keep"]}]}
        assert list(_apply_filters(model.objects.all(), Collection, {"filter": combined}).values_list("source_pk", flat=True)) == ["b"]

        multi = {"type": "MultiPolygon", "coordinates": [
            [[[-0.2, 9], [-0.1, 9], [-0.1, 11], [-0.2, 11], [-0.2, 9]]],
            [[[0.1, 9], [0.4, 9], [0.4, 11], [0.1, 11], [0.1, 9]],
             [[0.25, 9.5], [0.35, 9.5], [0.35, 10.5], [0.25, 10.5], [0.25, 9.5]]],
        ]}
        model.objects.create(source_pk="null", label="empty", geometry=None)
        predicate = {"op": "s_intersects", "args": [{"property": "geometry"}, multi]}
        filtered = _apply_filters(model.objects.all(), Collection, {"filter": predicate})
        assert set(filtered.values_list("source_pk", flat=True)) == {"a", "b"}
        negated = _apply_filters(model.objects.all(), Collection, {"filter": {"op": "not", "args": [predicate]}})
        assert set(negated.values_list("source_pk", flat=True)) == {"c"}
    finally:
        with connection.schema_editor() as editor:
            editor.delete_model(model)
