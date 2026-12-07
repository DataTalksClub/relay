import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils.dateparse import parse_datetime

from mailing.services.subscription_undo import SubscriptionUndoError, undo_subscriptions


class Command(BaseCommand):
    help = (
        "Undo subscriptions created by an import or a client push: deletes the subscription rows (and contacts "
        "the same push created, when nothing else references them) selected by tag or by subscription id. "
        "Never marks anyone unsubscribed; unsubscribed rows are never touched. Requires exactly one of "
        "--dry-run or --confirm and writes an operator audit entry. Prints counts only."
    )

    def add_arguments(self, parser):
        parser.add_argument("--audience", required=True, help="Audience slug, e.g. dtc.")
        parser.add_argument("--client", default=None, help="Client slug, e.g. dtc-newsletter. Omit for audience-only.")
        parser.add_argument(
            "--tag", default=None, help="Tag slug the import/push applied (e.g. a unique backfill tag)."
        )
        parser.add_argument(
            "--subscription-id",
            type=int,
            action="append",
            default=[],
            dest="subscription_ids",
            help="Subscription id to undo; repeatable.",
        )
        parser.add_argument("--ids-file", default=None, help="File with one subscription id per line.")
        parser.add_argument(
            "--created-after", default=None, help="Only undo subscriptions created at/after this ISO time."
        )
        parser.add_argument("--operator", required=True, help="Operator name recorded in the audit log.")
        parser.add_argument("--reason", default="", help="Why the undo is run; recorded in the audit log.")
        parser.add_argument(
            "--keep-contacts", action="store_true", help="Delete only subscriptions (and the tag), keep contact rows."
        )
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument(
            "--dry-run", action="store_true", help="Report what would be undone; writes nothing but the audit entry."
        )
        mode.add_argument("--confirm", action="store_true", help="Apply the undo.")

    def handle(self, *args, **options):
        ids = list(options["subscription_ids"])
        if options["ids_file"]:
            path = Path(options["ids_file"])
            if not path.is_file():
                raise CommandError(f"ids file not found: {path}")
            try:
                ids.extend(int(line) for line in path.read_text().split() if line.strip())
            except ValueError as exc:
                raise CommandError("ids file must contain integer subscription ids only") from exc
        created_after = None
        if options["created_after"]:
            created_after = parse_datetime(options["created_after"])
            if created_after is None or created_after.tzinfo is None:
                raise CommandError("--created-after must be an ISO datetime with a timezone")
        try:
            report = undo_subscriptions(
                audience_slug=options["audience"],
                client_slug=options["client"],
                operator=options["operator"],
                tag=options["tag"],
                subscription_ids=ids,
                created_after=created_after,
                dry_run=not options["confirm"],
                reason=options["reason"],
                keep_contacts=options["keep_contacts"],
            )
        except SubscriptionUndoError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(report.as_dict(), sort_keys=True))
