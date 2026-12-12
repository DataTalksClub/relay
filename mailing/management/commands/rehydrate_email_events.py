"""Reload an archived date range from S3 Parquet back into Postgres.

Original primary keys (and timestamps, links, metadata) are restored; rows
whose pk already exists are skipped and reported. Use for incident recovery
or re-analysis, not routine reads (routine reads go to Parquet via DuckDB).
"""

import json
from datetime import date

from django.core.management.base import BaseCommand, CommandError

from mailing.services.event_archive import rehydrate_event_range


class Command(BaseCommand):
    help = "Rehydrate archived email_events for a UTC date range back into Postgres."

    def add_arguments(self, parser):
        parser.add_argument("--since", required=True, help="First UTC day, YYYY-MM-DD.")
        parser.add_argument("--until", required=True, help="Last UTC day, YYYY-MM-DD.")
        parser.add_argument("--dry-run", action="store_true",
                            help="Report files/rows without inserting anything.")

    def handle(self, *args, **options):
        try:
            since = date.fromisoformat(options["since"])
            until = date.fromisoformat(options["until"])
        except ValueError as exc:
            raise CommandError(f"Invalid date: {exc}") from None
        if until < since:
            raise CommandError("--until precedes --since")
        report = rehydrate_event_range(since=since, until=until, dry_run=options["dry_run"])
        self.stdout.write(json.dumps(report, sort_keys=True))
