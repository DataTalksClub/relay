"""Publish an operator-supplied layout file to a client's email layout row.

An explicit operator command, run by hand on a host. No deployment calls it
and it has no packaged default: the HTML always comes from the file given with
``--layout-file`` (Hub intake 40d4eb7b). The supported everyday path is the
Relay CLI, ``relay layout --set-file``, which writes the same row through the
layout API.
"""

from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from mailing.models import Client, EmailLayout
from mailing.services.api_errors import ApiValidationError
from mailing.services.email_layouts import upsert_layout_for_client, validate_layout_payload


class Command(BaseCommand):
    help = "Create or update a client's email layout from an operator-supplied file (header/footer/HTML shell)."

    def add_arguments(self, parser):
        parser.add_argument("--client", required=True, help="Client slug.")
        parser.add_argument("--organization", default="", help="Organization slug. Required when the slug is ambiguous.")
        parser.add_argument("--layout-file", required=True, help="Path to a Django template file for layout_html.")
        parser.add_argument("--brand-name", required=True, help="Brand display name.")
        parser.add_argument("--website-url", default="", help="Brand website URL.")
        parser.add_argument("--logo-url", default="", help="Brand logo URL.")
        parser.add_argument("--sender-id", default="", help="Optional per-sender override.")

    def handle(self, *args, **options):
        clients = list(Client.objects.filter(slug=options["client"].strip()))
        if options["organization"].strip():
            clients = [client for client in clients if client.organization.slug == options["organization"].strip()]
        if not clients:
            raise CommandError(f"Client not found: {options['client']}")
        if len(clients) > 1:
            raise CommandError(f"Client slug is ambiguous. Pass --organization: {options['client']}")
        client = clients[0]

        path = Path(options["layout_file"])
        if not path.is_file():
            raise CommandError(f"Not a file: {path}")
        try:
            payload = validate_layout_payload(
                {
                    "sender_id": options["sender_id"],
                    "brand_name": options["brand_name"],
                    "website_url": options["website_url"],
                    "logo_url": options["logo_url"],
                    "layout_html": path.read_text(encoding="utf-8"),
                }
            )
        except ApiValidationError as exc:
            raise CommandError(f"Invalid layout: {exc.errors}") from None
        existed = EmailLayout.objects.filter(client=client, sender_id=payload["sender_id"]).exists()
        upsert_layout_for_client(client, payload)
        self.stdout.write(
            self.style.SUCCESS(
                f"{'Updated' if existed else 'Created'} layout for "
                f"{client.organization.slug}/{client.slug} sender_id={payload['sender_id'] or 'default'} "
                f"from {path}"
            )
        )
