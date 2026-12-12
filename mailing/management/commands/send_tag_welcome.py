"""Operator path for tag-triggered course welcome email.

Replaces the retired Mailchimp cohort journeys: ensures the cohort tag on
the targeted contacts and queues the approved (active) course welcome
template server-side in one call -- no client loop over transactional sends,
no Mailchimp.

Single new registration:

    uv run python manage.py send_tag_welcome --client dtc-courses \\
        --audience dtc-courses --tag ml-zoomcamp-2026 \\
        --template-key registration-welcome \\
        --idempotency-key welcome:ml-zoomcamp-2026:2026-12-12 \\
        --emails learner@example.com --context '{"course_name": "ML Zoomcamp"}' \\
        --dry-run

Whole tagged cohort (omit --emails/--contact-ids):

    uv run python manage.py send_tag_welcome --client dtc-courses \\
        --audience dtc-courses --tag ml-zoomcamp-2026 \\
        --template-key registration-welcome \\
        --idempotency-key welcome:ml-zoomcamp-2026:2026-12-12 \\
        --context '{"course_name": "ML Zoomcamp"}' \\
        --confirm
"""

import json

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from mailing.models import Audience, Client, OperatorAudit
from mailing.services.api import ApiValidationError
from mailing.services.tag_welcome import send_tag_welcome_for_client, validate_tag_welcome_payload

ACTION = "contact.tag_welcome_send"
DRY_RUN_ACTION = "contact.tag_welcome_send_dry_run"


class Command(BaseCommand):
    help = (
        "Ensure a cohort tag on the targeted contacts and queue the approved "
        "welcome template server-side (Mailchimp journeys replacement). "
        "Requires exactly one of --dry-run or --confirm."
    )

    def add_arguments(self, parser):
        parser.add_argument("--client", required=True, help="Client slug, e.g. dtc-courses.")
        parser.add_argument("--audience", default=None, help="Audience slug. Defaults to the client slug.")
        parser.add_argument("--tag", required=True, help="Cohort tag slug, e.g. ml-zoomcamp-2026.")
        parser.add_argument("--template-key", required=True, help="Active transactional template key.")
        parser.add_argument("--idempotency-key", required=True, help="Base idempotency key for this welcome send.")
        parser.add_argument(
            "--emails",
            default="",
            help="Comma-separated addresses to tag and welcome (max 100). Omit with --contact-ids to welcome the whole tagged cohort.",
        )
        parser.add_argument(
            "--contact-ids",
            default="",
            help="Comma-separated contact ids to tag and welcome (max 1000). Mutually exclusive with --emails.",
        )
        parser.add_argument("--context", default="{}", help="JSON object rendered into the template.")
        parser.add_argument("--from-email", default="", help="Sender id override (defaults to the template sender).")
        parser.add_argument(
            "--no-add-tag",
            action="store_true",
            help="Only welcome contacts that already carry the tag; report others as not_tagged.",
        )
        parser.add_argument("--operator", required=True, help="Operator name recorded in the audit log.")
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--dry-run", action="store_true", help="Validate and report targets; queue nothing.")
        mode.add_argument("--confirm", action="store_true", help="Tag contacts and queue the welcome email.")

    def handle(self, *args, **options):
        client = Client.objects.select_related("organization").filter(slug=options["client"]).first()
        if client is None:
            raise CommandError(f"Unknown client: {options['client']}")
        audience_slug = options["audience"] or client.slug
        audience = Audience.objects.filter(organization=client.organization, slug=audience_slug).first()
        if audience is None:
            raise CommandError(f"Unknown audience in client organization: {audience_slug}")
        try:
            context = json.loads(options["context"] or "{}")
        except ValueError as exc:
            raise CommandError("--context must be a JSON object") from exc
        if not isinstance(context, dict):
            raise CommandError("--context must be a JSON object")

        data = {
            "audience": audience.slug,
            "client": client.slug,
            "tag": options["tag"],
            "template_key": options["template_key"],
            "idempotency_key": options["idempotency_key"],
            "context": context,
            "add_tag": not options["no_add_tag"],
        }
        if options["from_email"]:
            data["from_email"] = options["from_email"]
        if options["emails"].strip():
            data["emails"] = [item.strip() for item in options["emails"].split(",") if item.strip()]
        if options["contact_ids"].strip():
            try:
                data["contact_ids"] = [int(item.strip()) for item in options["contact_ids"].split(",") if item.strip()]
            except ValueError as exc:
                raise CommandError("--contact-ids must be comma-separated integers") from exc

        try:
            payload = validate_tag_welcome_payload(data, client)
        except ApiValidationError as exc:
            raise CommandError(f"Invalid request: {exc.errors}") from exc

        if options["dry_run"]:
            from mailing.models import Contact, ContactTag, Tag  # noqa: PLC0415
            from mailing.services.transactional import (  # noqa: PLC0415
                get_transactional_template,
                transactional_delivery_decision,
            )
            from mailing.services.transactional_catalog import (  # noqa: PLC0415
                validate_context_requirements,
            )
            from mailing.services.transactional_versions import resolve_render_source  # noqa: PLC0415

            try:
                template = get_transactional_template(client, payload["template_key"])
                source = resolve_render_source(template)
                validate_context_requirements(source.required_context, payload["context"])
            except ApiValidationError as exc:
                raise CommandError(f"Invalid request: {exc.errors}") from exc
            tag = Tag.objects.filter(audience=audience, slug=payload["tag"]).first()
            if payload["contact_ids"] is not None:
                targets = list(Contact.objects.filter(id__in=payload["contact_ids"]).order_by("id"))
            elif payload["emails"] is not None:
                from mailing.services.contacts import normalize_email  # noqa: PLC0415

                wanted = [normalize_email(email) for email in payload["emails"]]
                found = {contact.normalized_email: contact for contact in Contact.objects.filter(normalized_email__in=wanted)}
                targets = [found.get(email, f"new:{email}") for email in wanted]
            else:
                targets = (
                    list(Contact.objects.filter(contact_tags__tag=tag).order_by("id").distinct()) if tag else []
                )
            existing = (
                set(
                    ContactTag.objects.filter(
                        contact__in=[t for t in targets if isinstance(t, Contact)],
                        tag=tag,
                    ).values_list("contact_id", flat=True)
                )
                if tag
                else set()
            )
            decision_payload = {
                "category_tag": payload["category_tag"],
                "audience": audience,
                "client": client,
            }
            would_deliver = sum(
                1
                for target in targets
                if not isinstance(target, Contact)
                or transactional_delivery_decision(target, decision_payload)["allowed"]
            )
            self.stdout.write(
                "dry-run: tag=%s audience=%s client=%s template=%s "
                "(required_context=%s) targets=%d already_tagged=%d would_deliver=%d; changes nothing."
                % (
                    payload["tag"],
                    audience.slug,
                    client.slug,
                    template.key,
                    [getattr(item, "name", item) for item in (source.required_context or [])],
                    len(targets),
                    len(existing),
                    would_deliver,
                )
            )
            action = DRY_RUN_ACTION
            metadata = {"tag": payload["tag"], "targets": len(targets)}
        else:
            try:
                result = send_tag_welcome_for_client(data, client)
            except ApiValidationError as exc:
                raise CommandError(f"Invalid request: {exc.errors}") from exc
            self.stdout.write(
                self.style.SUCCESS(
                    "tag=%(tag)s welcomed: targeted=%(targeted_count)d enqueued=%(enqueued_count)d "
                    "skipped=%(skipped_count)d replay=%(idempotent_replay_count)d "
                    "not_tagged=%(not_tagged_count)d"
                    % result
                )
            )
            action = ACTION
            metadata = {"tag": result["tag"], "template_key": result["template_key"], **result}

        OperatorAudit.objects.create(
            actor=get_user_model().objects.filter(username=options["operator"]).first(),
            action=action,
            target_type="client",
            target_id=client.pk,
            metadata={"operator": options["operator"].strip(), **metadata},
        )
