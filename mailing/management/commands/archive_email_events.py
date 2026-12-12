"""Move eligible raw email_events to S3 Parquet (scheduler-owned).

Eligible = UTC day older than RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS and present
in the engagement-rollup ledger. Uploads are sha256-verified before any
delete; a verification failure raises and deletes nothing. Dry-run selects
and encodes (no upload, no delete) and reports what would move.
"""

import json

from django.core.management.base import BaseCommand

from mailing.services.event_archive import run_event_archive


class Command(BaseCommand):
    help = "Archive eligible raw email_events to S3 Parquet (verified, then delete)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true",
                            help="Report what would move; no upload, no delete.")
        parser.add_argument("--max-rows", type=int, default=0,
                            help="Cap archived rows this run (0 = configured default).")

    def handle(self, *args, **options):
        report = run_event_archive(dry_run=options["dry_run"],
                                   max_rows=options["max_rows"] or None)
        self.stdout.write(json.dumps(report, sort_keys=True))
