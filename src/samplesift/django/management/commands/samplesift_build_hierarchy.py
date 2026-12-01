"""Prepare versioned proximity hierarchies in PostgreSQL."""

import subprocess

from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from ...hierarchy import build_hierarchy
from ...registry import registry


class Command(BaseCommand):
    help = (
        "Build fixed proximity clusters, memberships, and PostgreSQL serving indexes."
    )

    def add_arguments(self, parser):
        parser.add_argument("collections", nargs="*")
        parser.add_argument("--timeout", type=int, default=600)

    def handle(self, *args, **options):
        names = set(options["collections"])
        available = {c.api_name(): c for c in registry.api_collections}
        if names - available.keys() or options["timeout"] < 1:
            raise CommandError(
                "Select registered spatial collections and a positive timeout."
            )
        for name in sorted(names or available):
            try:
                result = build_hierarchy(available[name], timeout=options["timeout"])
            except (
                DatabaseError,
                ImproperlyConfigured,
                subprocess.SubprocessError,
                OSError,
            ) as error:
                raise CommandError(
                    f"Hierarchy preparation failed for {name}: {error}"
                ) from error
            self.stdout.write(
                f"Prepared {name}: {result['samples']} samples in {result['total_seconds']:.2f}s"
            )
