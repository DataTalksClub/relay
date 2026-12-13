"""Set engagement summaries to absolute recomputed values (bulk, idempotent).

Expected monthly opens/clicks = Postgres event GROUP BYs + the given
normalized Mailchimp opens archives; extremes = PG min/max merged with the
archives' min/max. This is the repair path for any partially folded state:
rerunning yields identical values (unlike additive re-folds, which would
double-count). Dry-run only diffs and reports.
"""

import json

from django.core.management.base import BaseCommand, CommandError

from mailing.services.event_archive import reconcile_engagement_summaries


class Command(BaseCommand):
    help = "Reconcile engagement summaries to absolute recomputed values."

    def add_arguments(self, parser):
        parser.add_argument("--opens", action="append", default=[],
                            help="Normalized opens.jsonl (repeatable).")
        parser.add_argument("--dry-run", action="store_true",
                            help="Diff against current values without writing.")

    def handle(self, *args, **options):
        if not options["opens"]:
            raise CommandError("--opens is required (at least one opens.jsonl)")
        try:
            report = reconcile_engagement_summaries(
                opens_paths=options["opens"], dry_run=options["dry_run"])
        except (OSError, ValueError) as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(json.dumps(report, sort_keys=True, default=str))
