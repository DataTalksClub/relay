"""Fold complete event days into the engagement summary tables.

The archive only deletes rolled-up days, so this must run (via the
scheduler) before old rows can move to S3. Days are ledger-gated and the
fold is idempotent for intact days; re-running only re-folds days whose raw
events are still present.
"""

import json

from django.core.management.base import BaseCommand

from mailing.services.event_archive import pending_rollup_days, rollup_finished_engagement_days


class Command(BaseCommand):
    help = "Roll complete email-event days into engagement summaries (ledger-gated)."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=0,
                            help="Roll at most N pending days (0 = scheduler default).")
        parser.add_argument("--list-pending", action="store_true",
                            help="Print pending days without rolling anything.")

    def handle(self, *args, **options):
        if options["list_pending"]:
            self.stdout.write(json.dumps(
                [str(day) for day in pending_rollup_days(limit=10000)]))
            return
        max_days = options["days"] or None
        done, folded = rollup_finished_engagement_days(max_days=max_days)
        self.stdout.write(json.dumps({"days_rolled": done, "events_folded": folded}))
