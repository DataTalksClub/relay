from django.core.management.base import BaseCommand, CommandError

from mailing.services.client_contract_preflight import (
    ClientContractPreflightError,
    check_client_fail_loud_contracts,
)


class Command(BaseCommand):
    help = (
        "Verify active clients satisfy fail-loud contracts (email layout published, webhook origin and secret). "
        "Read-only: it never creates or changes an email layout; a missing one is reported with the CLI "
        "command that publishes it."
    )

    def handle(self, *args, **options):
        try:
            checked = check_client_fail_loud_contracts()
        except ClientContractPreflightError as exc:
            raise CommandError(str(exc)) from None

        self.stdout.write(self.style.SUCCESS(f"Client contracts OK: checked={checked} (validated, not written)."))
