from django.core.management.base import BaseCommand, CommandError

from mailing.services.client_contract_preflight import (
    ClientContractPreflightError,
    remediate_and_check_client_contracts,
)


class Command(BaseCommand):
    help = "Ensure known default email layouts and verify active clients satisfy fail-loud contracts."

    def add_arguments(self, parser):
        parser.add_argument(
            "--no-remediate",
            action="store_true",
            help="Do not auto-create default email layouts; fail closed on any missing config.",
        )

    def handle(self, *args, **options):
        try:
            summary = remediate_and_check_client_contracts(
                remediate_layouts=not options["no_remediate"],
            )
        except ClientContractPreflightError as exc:
            raise CommandError(str(exc)) from None

        self.stdout.write(
            self.style.SUCCESS(
                f"Client contracts OK: checked={summary['checked']} "
                f"layouts_created={summary['layouts_created']} layouts_updated={summary['layouts_updated']}."
            )
        )
