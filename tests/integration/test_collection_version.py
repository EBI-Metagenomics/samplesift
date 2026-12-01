from typing import ClassVar

import pytest
from django.core.management import call_command
from django.db import connection, models

from samplesift.django import Point, SampleSiftCollection
from samplesift.django.cache import VERSION_TABLE, collection_version
from samplesift.django.registry import CollectionRegistry


class WarmSource(models.Model):
    lon = models.FloatField()
    lat = models.FloatField()
    label = models.CharField(max_length=30)

    class Meta:
        app_label = "samplesift_warm_tests"


class WarmCollection(SampleSiftCollection):
    fields: ClassVar[list[str]] = ["label"]
    geometry = Point(longitude="lon", latitude="lat")

    class Meta:
        model = WarmSource
        api_name = "warm-samples"

    class Query:
        default_ordering: ClassVar[list[str]] = ["label"]


# One registry avoids re-registering the runtime collection model per test.
_registry = CollectionRegistry()
_registry.register(WarmCollection)


@pytest.fixture
def warm_registry(monkeypatch, settings):
    settings.SAMPLESIFT_CLUSTER_MAX_ZOOM = 3
    monkeypatch.setattr("samplesift.django.management.commands.samplesift_sync_schema.registry", _registry)
    model = _registry.get_model(WarmCollection)
    yield model
    with connection.schema_editor() as editor:
        if model._meta.db_table in connection.introspection.table_names():
            editor.delete_model(model)
        editor.execute(f"DROP TABLE IF EXISTS {VERSION_TABLE}")


@pytest.mark.django_db(transaction=True)
def test_writes_change_version(warm_registry):
    model = warm_registry
    call_command("samplesift_sync_schema", "--no-warm-cache")
    versions = [collection_version(WarmCollection, "default")]
    assert versions[0] is not None

    def write(sql=None):
        if sql:
            with connection.cursor() as cursor:
                cursor.execute(sql)
        versions.append(collection_version(WarmCollection, "default"))
        assert versions[-1] != versions[-2]

    model.objects.create(source_pk="a", label="x")
    write()
    model.objects.update(label="y")
    write()
    write(f'DELETE FROM "{model._meta.db_table}"')
    write(f'TRUNCATE "{model._meta.db_table}"')


