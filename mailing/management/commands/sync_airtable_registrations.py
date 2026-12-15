import os
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from mailing.models import Audience, Client
from mailing.services.airtable_sync import (
    AirtableConfig,
    AirtableSyncError,
    fetch_airtable_records,
    sync_airtable_records,
)


class Command(BaseCommand):
    help = (
        "Sync course registrations from an Airtable form view into Relay. "
        "Only existing subscribers receive the cohort tag. No subscriptions are created or changed. "
        "The retired Airtable-to-Mailchimp poller is not used and stays disabled; "
        "this command never touches Mailchimp."
    )

    def add_arguments(self, parser):
        parser.add_argument("--organization", required=True, help="Target organization slug.")
        parser.add_argument("--audience", required=True, help="Target audience slug within the organization.")
        parser.add_argument("--client", required=True, help="Target client slug within the organization.")
        parser.add_argument(
            "--cohort-tag",
            required=True,
            help="Cohort tag assigned to every synced registration (e.g. mlops-zoomcamp-2026).",
        )
        parser.add_argument(
            "--base-id",
            default=os.environ.get("AIRTABLE_BASE_ID", ""),
            help="Airtable base ID (default: $AIRTABLE_BASE_ID).",
        )
        parser.add_argument(
            "--table",
            default=os.environ.get("AIRTABLE_COURSE_TABLE", ""),
            help="Airtable table ID or name (default: $AIRTABLE_COURSE_TABLE).",
        )
        parser.add_argument(
            "--view",
            default=os.environ.get("AIRTABLE_COURSE_VIEW", ""),
            help="Airtable view name/ID that lists eligible registrations (default: $AIRTABLE_COURSE_VIEW, empty = whole table).",
        )
        parser.add_argument(
            "--email-field",
            default=os.environ.get("AIRTABLE_EMAIL_FIELD", "Email"),
            help="Airtable field holding the registrant email (default: Email).",
        )
        parser.add_argument(
            "--name-field",
            default=os.environ.get("AIRTABLE_NAME_FIELD", ""),
            help="Optional Airtable field stored alongside the signup evidence (default: empty).",
        )
        parser.add_argument(
            "--api-token",
            default=os.environ.get("AIRTABLE_API_TOKEN", ""),
            help="Airtable personal access token (default: $AIRTABLE_API_TOKEN).",
        )
        parser.add_argument(
            "--max-records",
            type=int,
            default=0,
            help="Cap on fetched Airtable rows for a partial run (default: 0 = all).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Fetch and validate without creating or updating database records.",
        )
        parser.add_argument(
            "--report",
            default=None,
            help="Optional path for the JSON sync report. Defaults to stdout.",
        )

    def handle(self, *args, **options):
        try:
            audience = Audience.objects.select_related("organization").get(
                organization__slug=options["organization"],
                slug=options["audience"],
            )
        except Audience.DoesNotExist as exc:
            raise CommandError(
                f"Audience '{options['audience']}' was not found in organization '{options['organization']}'."
            ) from exc
        try:
            client = Client.objects.get(organization=audience.organization, slug=options["client"])
        except Client.DoesNotExist as exc:
            raise CommandError(
                f"Client '{options['client']}' was not found in organization '{options['organization']}'."
            ) from exc

        config = AirtableConfig(
            api_token=options["api_token"],
            base_id=options["base_id"],
            table=options["table"],
            view=options["view"],
            email_field=options["email_field"],
            name_field=options["name_field"],
        )
        try:
            records = fetch_airtable_records(config, max_records=options["max_records"])
        except AirtableSyncError as exc:
            raise CommandError(str(exc)) from exc
        # Redact before echoing anywhere: the token only travels in the
        # Authorization header and must never land in a report file or log.
        redacted_source = {
            "base_id": config.base_id.strip(),
            "table": config.table.strip(),
            "view": config.view.strip(),
            "email_field": config.email_field.strip() or "Email",
        }

        try:
            report = sync_airtable_records(
                records,
                audience=audience,
                client=client,
                cohort_tag=options["cohort_tag"],
                email_field=config.email_field.strip() or "Email",
                name_field=config.name_field.strip(),
                dry_run=options["dry_run"],
                target={
                    "organization": audience.organization.slug,
                    "audience": audience.slug,
                    "client": client.slug,
                    "cohort_tag": options["cohort_tag"],
                },
                source=redacted_source,
            )
        except AirtableSyncError as exc:
            raise CommandError(str(exc)) from exc

        report_json = report.to_json()
        if options["report"]:
            Path(options["report"]).write_text(report_json + "\n", encoding="utf-8")
        else:
            self.stdout.write(report_json)
