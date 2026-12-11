import json

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from mailing.models import Audience, Client, Contact, OperatorAudit
from mailing.services.api import contact_has_scoped_relationship, erase_contact_for_client, validate_contact_scope
from mailing.services.api_errors import ApiValidationError
from mailing.services.contacts import normalize_email

ACTION = "contact.erase"
DRY_RUN_ACTION = "contact.erase_dry_run"


class Command(BaseCommand):
    help = (
        "Erase one subscriber of a client (for example a test address of a public list such as unslop): deletes "
        "its subscriptions, preferences, tags and consent evidence and anonymizes message history, exactly like "
        "POST /api/contacts/erase. Never marks anyone unsubscribed. Requires exactly one of --dry-run or "
        "--confirm and writes an operator audit entry without the address."
    )

    def add_arguments(self, parser):
        parser.add_argument("--client", required=True, help="Client slug, e.g. unslop.")
        parser.add_argument("--audience", default=None, help="Audience slug. Defaults to the client slug.")
        parser.add_argument("--email", required=True, help="Subscriber address to erase.")
        parser.add_argument("--operator", required=True, help="Operator name recorded in the audit log.")
        parser.add_argument("--reason", default="", help="Why the erase is run; recorded in the audit log.")
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--dry-run", action="store_true", help="Report whether the contact exists; changes nothing.")
        mode.add_argument("--confirm", action="store_true", help="Apply the erase.")

    def handle(self, *args, **options):
        client = Client.objects.select_related("organization").filter(slug=options["client"]).first()
        if client is None:
            raise CommandError(f"Unknown client: {options['client']}")
        audience_slug = options["audience"] or client.slug
        audience = Audience.objects.filter(organization=client.organization, slug=audience_slug).first()
        if audience is None:
            raise CommandError(f"Unknown audience in client organization: {audience_slug}")
        data = {"email": options["email"], "audience": audience.slug, "client": client.slug}
        dry_run = not options["confirm"]
        try:
            if dry_run:
                scope = validate_contact_scope(data, client)
                contact = Contact.objects.filter(normalized_email=normalize_email(scope.email)).first()
                found = bool(contact and contact_has_scoped_relationship(contact, scope))
                report = {"erased": False, "would_erase": found}
            else:
                result = erase_contact_for_client(data, client)
                report = {"erased": result["erased"], "counts": result["counts"]}
        except ApiValidationError as exc:
            raise CommandError(f"Invalid request: {exc.errors}") from exc
        OperatorAudit.objects.create(
            actor=get_user_model().objects.filter(username=options["operator"]).first(),
            action=DRY_RUN_ACTION if dry_run else ACTION,
            target_type="client",
            target_id=client.pk,
            metadata={
                "operator": options["operator"].strip(),
                "reason": options["reason"],
                "audience": audience.slug,
                "client": client.slug,
                **report,
            },
        )
        self.stdout.write(json.dumps({"dry_run": dry_run, "client": client.slug, **report}, sort_keys=True))
