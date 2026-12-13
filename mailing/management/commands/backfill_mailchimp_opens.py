"""Backfill a normalized Mailchimp opens.jsonl into the Parquet dataset.

Opens never enter Postgres (Parquet-only); this folds matched contacts into
the engagement summaries (additive, same convention as the daily rollup) and
uploads one verified Parquet part per day. Manual one-off: run once per
opens.jsonl file. Dry-run streams the file and reports without uploading.
"""

import json

from django.core.management.base import BaseCommand, CommandError

from mailing.services.event_archive import backfill_mailchimp_opens


class Command(BaseCommand):
    help = "Backfill normalized Mailchimp opens into S3 Parquet + engagement summaries."

    def add_arguments(self, parser):
        parser.add_argument("--opens", required=True, help="Path to opens.jsonl.")
        parser.add_argument("--dry-run", action="store_true",
                            help="Report rows/days without uploading or writing summaries.")
        parser.add_argument("--upload-only", action="store_true",
                            help="Upload Parquet + manifest without folding summaries "
                                 "(pair with reconcile_engagement_summaries).")

    def handle(self, *args, **options):
        try:
            report = backfill_mailchimp_opens(
                opens_path=options["opens"], dry_run=options["dry_run"],
                upload_only=options["upload_only"])
        except (OSError, ValueError) as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(json.dumps(report, sort_keys=True))
