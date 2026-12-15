"""Airtable course-registration sync into Relay (Mailchimp-free path).

Course signups start in an Airtable form. The retired path polled Airtable
and pushed new rows into Mailchimp; that poller stays disabled. This module
is the replacement: it reads eligible registration rows straight from the
Airtable REST API and tags the matching contacts in Relay with the cohort
tag, so a course SOP never touches Mailchimp.

This path never creates contacts, never creates subscriptions and never
resubscribes anything. For every registration row it looks up the existing
contact by normalized email. Suppressed contacts (globally unsubscribed,
hard bounced, complained) and contacts without an existing SUBSCRIBED
subscription in the course client/audience scope are skipped and reported
so the operator can clean the Airtable row instead. Only contacts that are
already subscribed in the client scope get the cohort tag assigned.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils.text import slugify

from mailing.models import (
    Contact,
    ContactSourceMetadata,
    ContactTag,
    Subscription,
    SubscriptionStatus,
    Tag,
)
from mailing.services.contacts import (
    has_invalid_email_validation,
    normalize_email,
    normalize_tag_slug,
)

AIRTABLE_API_BASE = "https://api.airtable.com/v0"
SOURCE_NAME = "airtable-course"
DEFAULT_EMAIL_FIELD = "Email"
PAGE_SIZE = 100


class AirtableSyncError(ValueError):
    pass


@dataclass(frozen=True)
class AirtableConfig:
    api_token: str
    base_id: str
    table: str
    view: str = ""
    email_field: str = DEFAULT_EMAIL_FIELD
    name_field: str = ""

    def validate(self):
        problems = []
        if not (self.api_token or "").strip():
            problems.append("Airtable API token is required (--api-token or AIRTABLE_API_TOKEN).")
        if not (self.base_id or "").strip():
            problems.append("Airtable base ID is required (--base-id or AIRTABLE_BASE_ID).")
        if not (self.table or "").strip():
            problems.append("Airtable table is required (--table or AIRTABLE_COURSE_TABLE).")
        if not (self.email_field or "").strip():
            problems.append("Email field is required (--email-field).")
        if problems:
            raise AirtableSyncError(" ".join(problems))


@dataclass
class AirtableSyncReport:
    dry_run: bool
    target: dict
    source: dict
    counts: dict = field(
        default_factory=lambda: {
            "records_seen": 0,
            "valid_rows": 0,
            "invalid_rows": 0,
            "duplicate_input_rows": 0,
            "skipped_missing_contact": 0,
            "skipped_suppressed": 0,
            "skipped_invalid_validation": 0,
            "skipped_not_subscribed": 0,
            "tagged": 0,
            "already_tagged": 0,
            "tags_created": 0,
            "tag_memberships_created": 0,
        }
    )
    invalid_rows: list[dict] = field(default_factory=list)
    skipped_rows: list[dict] = field(default_factory=list)
    row_results: list[dict] = field(default_factory=list)

    def as_dict(self):
        return {
            "dry_run": self.dry_run,
            "target": self.target,
            "source": self.source,
            "counts": self.counts,
            "invalid_rows": self.invalid_rows,
            "skipped_rows": self.skipped_rows,
            "row_results": self.row_results,
        }

    def to_json(self):
        return json.dumps(self.as_dict(), indent=2, sort_keys=True)


def fetch_airtable_records(config: AirtableConfig, *, max_records: int = 0):
    """Fetch registration rows from the Airtable REST API with pagination.

    Returns a list of ``{"id": record_id, "fields": {...}}`` dicts.
    ``max_records`` of 0 (or negative) means no cap. Raises
    ``AirtableSyncError`` on transport/API failures with the token redacted.
    """
    config.validate()
    if max_records is None or max_records < 0:
        max_records = 0

    records: list[dict] = []
    offset = None
    opener = urllib.request.build_opener()
    while True:
        params = {"pageSize": str(PAGE_SIZE)}
        if config.view.strip():
            params["view"] = config.view.strip()
        if offset:
            params["offset"] = offset
        url = (
            f"{AIRTABLE_API_BASE}/{urllib.parse.quote(config.base_id.strip(), safe='')}"
            f"/{urllib.parse.quote(config.table.strip(), safe='')}?{urllib.parse.urlencode(params)}"
        )
        request = urllib.request.Request(url, method="GET")
        request.add_header("Authorization", f"Bearer {config.api_token.strip()}")
        try:
            with opener.open(request, timeout=30) as response:
                payload = json.load(response)
        except Exception as exc:
            raise AirtableSyncError(
                f"Airtable request failed for base '{config.base_id.strip()}' "
                f"table '{config.table.strip()}': {exc.__class__.__name__}"
            ) from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("records"), list):
            raise AirtableSyncError("Airtable returned an unexpected response shape (missing 'records').")
        records.extend(payload["records"])
        offset = payload.get("offset")
        if not offset:
            break
        if max_records and len(records) >= max_records:
            break
    return records[:max_records] if max_records else records


def extract_email(record_fields, email_field):
    raw = record_fields.get(email_field, "")
    if isinstance(raw, list):
        raw = raw[0] if raw else ""
    return str(raw or "").strip()


def sync_airtable_records(
    records,
    *,
    audience,
    client,
    cohort_tag,
    email_field=DEFAULT_EMAIL_FIELD,
    name_field="",
    dry_run=False,
    target=None,
    source=None,
):
    """Tag already-subscribed contacts for Airtable registration rows.

    Existing contacts are looked up by normalized email; nothing is ever
    created at the contact or subscription level. Globally suppressed
    contacts, contacts failing email validation, unknown contacts and
    contacts without a SUBSCRIBED subscription in the target client scope
    are skipped and reported. Re-running over the same rows is idempotent.

    Dry run performs the same read-only lookups so skipped rows are
    reported accurately, but never writes tags or source metadata.
    """
    tag_slug = slugify((cohort_tag or "").strip())
    if not tag_slug:
        raise AirtableSyncError("Cohort tag is required (--cohort-tag).")
    report = AirtableSyncReport(
        dry_run=dry_run,
        target=target or {},
        source=source or {},
    )
    seen_emails: dict[str, str] = {}
    for record in records:
        record_id = record.get("id", "") if isinstance(record, dict) else ""
        fields = record.get("fields", {}) if isinstance(record, dict) else {}
        if not isinstance(fields, dict):
            fields = {}
        report.counts["records_seen"] += 1

        email = extract_email(fields, email_field)
        if not email:
            report.counts["invalid_rows"] += 1
            report.invalid_rows.append({"record_id": record_id, "errors": ["email is required"]})
            continue
        normalized = normalize_email(email)
        try:
            validate_email(normalized)
        except ValidationError:
            report.counts["invalid_rows"] += 1
            report.invalid_rows.append({"record_id": record_id, "errors": ["email is malformed"]})
            continue

        if normalized in seen_emails:
            report.counts["duplicate_input_rows"] += 1
            report.skipped_rows.append(
                {
                    "record_id": record_id,
                    "reason": "duplicate_input",
                    "kept_record_id": seen_emails[normalized],
                }
            )
            continue
        seen_emails[normalized] = record_id
        report.counts["valid_rows"] += 1

        contact = Contact.objects.filter(normalized_email=normalized).first()
        if contact is None:
            report.counts["skipped_missing_contact"] += 1
            report.skipped_rows.append({"record_id": record_id, "reason": "missing_contact"})
            continue
        if (
            contact.global_unsubscribed_at is not None
            or contact.hard_bounced_at is not None
            or contact.complained_at is not None
        ):
            report.counts["skipped_suppressed"] += 1
            report.skipped_rows.append({"record_id": record_id, "reason": "suppressed_contact"})
            continue
        if has_invalid_email_validation(contact):
            report.counts["skipped_invalid_validation"] += 1
            report.skipped_rows.append({"record_id": record_id, "reason": "invalid_email_validation"})
            continue
        existing = Subscription.objects.filter(contact=contact, audience=audience, client=client).first()
        if existing is None or existing.status != SubscriptionStatus.SUBSCRIBED:
            report.counts["skipped_not_subscribed"] += 1
            report.skipped_rows.append({"record_id": record_id, "reason": "not_subscribed"})
            continue

        if dry_run:
            already_membership = ContactTag.objects.filter(
                contact=contact, tag__audience=audience, tag__slug=tag_slug
            ).exists()
            tag_exists = report.counts["tags_created"] or Tag.objects.filter(audience=audience, slug=tag_slug).exists()
            if already_membership:
                report.counts["already_tagged"] += 1
                action = "unchanged"
            else:
                report.counts["tagged"] += 1
                action = "would_tag"
            if not already_membership:
                if not tag_exists:
                    report.counts["tags_created"] += 1
                report.counts["tag_memberships_created"] += 1
            report.row_results.append(
                {
                    "record_id": record_id,
                    "action": action,
                    "cohort_tag": tag_slug,
                }
            )
            continue

        tag_created, membership_created = _assign_cohort_tag(contact, audience, cohort_tag)
        _record_source(contact, audience, client, record_id, fields, name_field)
        if membership_created or tag_created:
            report.counts["tagged"] += 1
            action = "tagged"
        else:
            report.counts["already_tagged"] += 1
            action = "unchanged"
        if tag_created:
            report.counts["tags_created"] += 1
        if membership_created:
            report.counts["tag_memberships_created"] += 1
        report.row_results.append(
            {
                "record_id": record_id,
                "action": action,
                "cohort_tag": tag_slug,
            }
        )
    return report


def _assign_cohort_tag(contact, audience, cohort_tag):
    """Assign the cohort tag; returns (tag_created, membership_created)."""
    tag_slug = normalize_tag_slug(cohort_tag)
    tag, tag_created = Tag.objects.get_or_create(
        audience=audience,
        slug=tag_slug,
        defaults={"name": cohort_tag.strip()},
    )
    _, membership_created = ContactTag.objects.get_or_create(contact=contact, tag=tag)
    return tag_created, membership_created


def _record_source(contact, audience, client, record_id, fields, name_field):
    metadata = {
        "airtable_record_id": record_id,
    }
    name = str(fields.get(name_field, "") or "").strip() if name_field else ""
    if name:
        metadata["name"] = name[:120]
    ContactSourceMetadata.objects.update_or_create(
        contact=contact,
        audience=audience,
        client=client,
        source=SOURCE_NAME,
        defaults={"external_id": record_id, "metadata": metadata},
    )
