import os
from urllib.parse import urlsplit

from django.core.management.base import BaseCommand, CommandError

from mailing.models import Client


def _normalize_origin(raw_origin: str) -> str:
    raw = raw_origin.strip()
    parsed = urlsplit(raw)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise CommandError(
            f"Invalid webhook origin {raw_origin!r}: must be an https:// origin without path, query, or fragment."
        )
    return f"https://{parsed.netloc.lower()}"


def _resolve_client(client_slug: str, organization_slug: str) -> Client:
    queryset = Client.objects.select_related("organization").filter(slug=client_slug)
    if organization_slug:
        queryset = queryset.filter(organization__slug=organization_slug)

    clients = list(queryset)
    if not clients:
        raise CommandError(f"Client {client_slug!r} not found.")
    if len(clients) > 1:
        raise CommandError("Client slug is ambiguous. Pass --organization.")
    return clients[0]


class Command(BaseCommand):
    help = "Configure or verify relay_webhook_allowed_origins (and optionally signing secret) for a client."

    def add_arguments(self, parser):
        parser.add_argument("client_slug", help="Client slug.")
        parser.add_argument(
            "--organization",
            default="",
            help="Organization slug. Required when client slug is ambiguous.",
        )
        parser.add_argument(
            "--origin",
            action="append",
            default=[],
            help="Allowed HTTPS webhook origin (e.g. https://datatalks.club). Can be passed multiple times.",
        )
        parser.add_argument(
            "--signing-secret-env",
            default="",
            help="Optional environment variable holding the webhook signing secret (never printed).",
        )
        parser.add_argument(
            "--check",
            action="store_true",
            help="Verify that the client's webhook origin allowlist is non-empty (and includes any --origin values).",
        )

    def handle(self, *args, **options):
        client = _resolve_client(options["client_slug"].strip(), options["organization"].strip())
        origins = list(dict.fromkeys(_normalize_origin(raw) for raw in options["origin"]))

        if options["check"]:
            existing = [
                str(value).rstrip("/").lower()
                for value in (client.relay_webhook_allowed_origins or [])
                if str(value).strip()
            ]
            if not existing:
                raise CommandError(
                    f"origin_not_configured: client {client.organization.slug}/{client.slug} "
                    "has an empty relay_webhook_allowed_origins allowlist."
                )
            missing = [origin for origin in origins if origin not in existing]
            if missing:
                raise CommandError(
                    f"origin_not_configured: client {client.organization.slug}/{client.slug} "
                    f"is missing required webhook origin(s): {', '.join(missing)}."
                )
            secret_state = "configured" if client.relay_webhook_signing_secret else "unset"
            self.stdout.write(
                self.style.SUCCESS(
                    f"Webhook contract OK for {client.organization.slug}/{client.slug}: "
                    f"origins={','.join(existing)} signing_secret={secret_state}"
                )
            )
            return

        if not origins:
            raise CommandError(
                "origin_not_configured: at least one --origin is required; "
                "an empty origin allowlist is not allowed."
            )

        update_fields = ["relay_webhook_allowed_origins", "updated_at"]
        client.relay_webhook_allowed_origins = origins

        signing_secret_env = options["signing_secret_env"].strip()
        if signing_secret_env:
            secret = os.environ.get(signing_secret_env, "").strip()
            if not secret:
                raise CommandError(
                    f"{signing_secret_env} must contain a non-empty webhook signing secret."
                )
            client.relay_webhook_signing_secret = secret
            update_fields.append("relay_webhook_signing_secret")

        client.save(update_fields=update_fields)
        secret_state = "configured" if client.relay_webhook_signing_secret else "unset"
        self.stdout.write(
            self.style.SUCCESS(
                f"Configured webhook contract for {client.organization.slug}/{client.slug}: "
                f"origins={','.join(origins)} signing_secret={secret_state}"
            )
        )
