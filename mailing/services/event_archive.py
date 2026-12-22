"""Scheduler-owned raw event archive: Postgres -> S3 Parquet, summaries stay.

Raw ``email_events`` older than ``RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS`` move to
S3 as Hive-partitioned Parquet (``source=.../year=.../month=.../day=...``),
verified by sha256 round-trip, then deleted from Postgres. Nothing is lost:
the Parquet files are the full-fidelity archive (deleted rows are a strict
subset of verified files), and the engagement summaries below keep stats,
list-health and suppression working:

- ``ContactMonthlyEngagement`` / ``ContactEngagementSummary``: per-contact
  opens/clicks and first/last instants, maintained by the daily rollup.
- ``CampaignLinkStat``: per-campaign per-link totals (unique clickers is a
  documented approximation, see the model).
- Campaign counters live on recipient/message rows, which are never archived.

The archive only deletes UTC days present in ``EngagementRollupDay``: the
rollup folds every event of a day into the summaries first. Mailchimp
historical rows flow through the same pipeline (``source=mailchimp``);
per-campaign/per-contact counters for them were set at import time.
"""

import hashlib
import io
import json
import logging
from datetime import datetime, timedelta

import pyarrow as pa
import pyarrow.parquet as pq
from botocore.exceptions import ClientError
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count, Max, Min, Q
from django.db.models.functions import TruncMonth
from django.utils import timezone

from mailing.aws import aws_client
from mailing.models import (
    CampaignLinkStat,
    ContactEngagementSummary,
    ContactMonthlyEngagement,
    EmailEvent,
    EmailEventType,
    EngagementRollupDay,
    OperatorAudit,
)

logger = logging.getLogger(__name__)

ARCHIVE_ACTION = "event.archive"
ARCHIVE_TARGET = "event_archive"

# Memory bound per Parquet file; the run processes this many rows at a time.
PARQUET_ROWS_PER_FILE = 50000
DELETE_CHUNK_ROWS = 10000

# Narrow projection for archive reads. encode_event only needs the EmailEvent
# row plus three related strings (campaign.external_key,
# transactional_message.template_key, contact.normalized_email). Fetching full
# ORM objects with select_related pulls entire campaign / transactional
# message / contact rows (bodies, contexts, metadata) for up to 50,000 rows
# at once -- the 512 MiB dry-run OOM. .values() with these columns keeps the
# per-row footprint to scalars while encoding byte-identical Parquet rows.
ARCHIVE_EVENT_COLUMNS = (
    "id",
    "provider_event_id",
    "event_type",
    "created_at",
    "campaign_id",
    "campaign__external_key",
    "campaign_recipient_id",
    "transactional_message_id",
    "transactional_message__template_key",
    "contact_id",
    "client_id",
    "audience_id",
    "contact__normalized_email",
    "url",
    "metadata",
    "ip",
    "country",
    "city",
)


def archive_bucket():
    return settings.RELAY_EVENT_ARCHIVE_S3_BUCKET


def archive_prefix():
    prefix = settings.RELAY_EVENT_ARCHIVE_S3_PREFIX or ""
    return prefix if not prefix or prefix.endswith("/") else prefix + "/"


def manifest_key():
    return f"{archive_prefix()}manifest.json"


def archive_s3_client(*, endpoint_url=None):
    role_arn = settings.RELAY_EVENT_ARCHIVE_ROLE_ARN or None
    return aws_client("s3", role_arn=role_arn, endpoint_url=endpoint_url)


def email_sha256(value):
    normalized = (value or "").strip().casefold()
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# URL -> topic mapping (interest segments, v1 heuristic)
# ---------------------------------------------------------------------------

TOPIC_OTHER = "other"

# Ordered (topic, host-substring-or-None, path-substring) rules; first match
# wins. Newsletter links are overwhelmingly datatalks.club pages, course
# platforms, and sponsor domains, so path rules carry the classification.
TOPIC_RULES = (
    ("podcast", None, "/podcast"),
    ("events", "lu.ma", None),
    ("events", "luma", None),
    ("events", None, "/events"),
    ("events", None, "/webinar"),
    ("jobs", None, "/jobs"),
    ("jobs", None, "/careers"),
    ("book-of-week", None, "book-of-the-week"),
    ("course-de", None, "data-engineering-zoomcamp"),
    ("course-de", None, "de-zoomcamp"),
    ("course-ml", None, "ml-zoomcamp"),
    ("course-ml", None, "machine-learning-zoomcamp"),
    ("course-mlops", None, "mlops-zoomcamp"),
    ("course-llm", None, "llm-zoomcamp"),
    ("course-ai-dev-tools", None, "ai-dev-tools"),
    ("course-ai-agents", None, "ai-agent"),
    ("course", None, "zoomcamp"),
    ("course", None, "bootcamp"),
    ("course", None, "cohort"),
    ("articles", "datatalks.club", "/blog"),
    ("articles", "datatalks.club", "/article"),
)


def topic_for_url(url):
    """Best-effort interest topic for a clicked URL (v1 heuristic)."""
    if not url:
        return TOPIC_OTHER
    lowered = url.lower()
    if "utm_campaign=sponsored" in lowered or "utm_content=sponsor" in lowered:
        return "sponsored"
    for topic, host, path in TOPIC_RULES:
        if host is not None and host not in lowered:
            continue
        if path is not None and path not in lowered:
            continue
        return topic
    return TOPIC_OTHER


# ---------------------------------------------------------------------------
# Parquet encoding
# ---------------------------------------------------------------------------

PARQUET_SCHEMA = pa.schema([
    ("source", pa.string()),
    ("event_id", pa.int64()),
    ("source_event_id", pa.string()),
    ("event_type", pa.string()),
    ("occurred_at", pa.timestamp("us", tz="UTC")),
    ("campaign_id", pa.int64()),
    ("campaign_external_key", pa.string()),
    ("campaign_recipient_id", pa.int64()),
    ("transactional_message_id", pa.int64()),
    ("template_key", pa.string()),
    ("contact_id", pa.int64()),
    ("client_id", pa.int64()),
    ("audience_id", pa.int64()),
    ("email_sha256", pa.string()),
    ("topic", pa.string()),
    ("url", pa.string()),
    ("ip", pa.string()),
    ("country", pa.string()),
    ("city", pa.string()),
    ("metadata_json", pa.string()),
])


def event_source(event):
    metadata = event.metadata if isinstance(event.metadata, dict) else {}
    if metadata.get("provider") == "mailchimp":
        return "mailchimp"
    return "relay"


def _archive_source_from_metadata(metadata):
    if isinstance(metadata, dict) and metadata.get("provider") == "mailchimp":
        return "mailchimp"
    return "relay"


def event_email(event):
    metadata = event.metadata if isinstance(event.metadata, dict) else {}
    if metadata.get("provider") == "mailchimp":
        source = metadata.get("mailchimp")
        return source.get("email_address", "") if isinstance(source, dict) else ""
    contact = getattr(event, "contact", None)
    return getattr(contact, "normalized_email", "") if contact else ""


def _archive_normalized_email(metadata, normalized_email):
    if isinstance(metadata, dict) and metadata.get("provider") == "mailchimp":
        source = metadata.get("mailchimp")
        return source.get("email_address", "") if isinstance(source, dict) else ""
    return normalized_email or ""


def _encode_archive_record(*, pk, provider_event_id, event_type, occurred_at,
                           campaign_id, campaign_external_key, campaign_recipient_id,
                           transactional_message_id, template_key, contact_id,
                           client_id, audience_id, normalized_email, url,
                           metadata, ip, country, city):
    """Single encoder for one archive row; ORM and narrow-dict paths share it.

    Keeps Parquet bytes identical across fetch strategies: change the schema
    here once, not in two parallel encoders.
    """
    if occurred_at is not None and timezone.is_naive(occurred_at):
        occurred_at = timezone.make_aware(occurred_at, timezone.utc)
    if not isinstance(metadata, dict):
        metadata = {}
    url = url or ""
    return {
        "source": _archive_source_from_metadata(metadata),
        "event_id": pk,
        "source_event_id": provider_event_id or f"relay:{pk}",
        "event_type": event_type,
        "occurred_at": occurred_at,
        "campaign_id": campaign_id or 0,
        "campaign_external_key": campaign_external_key or "",
        "campaign_recipient_id": campaign_recipient_id or 0,
        "transactional_message_id": transactional_message_id or 0,
        "template_key": template_key or "",
        "contact_id": contact_id or 0,
        "client_id": client_id or 0,
        "audience_id": audience_id or 0,
        "email_sha256": email_sha256(_archive_normalized_email(metadata, normalized_email)),
        "topic": topic_for_url(url) if event_type == EmailEventType.CLICK else "",
        "url": url,
        "ip": str(ip or ""),
        "country": country or "",
        "city": city or "",
        "metadata_json": json.dumps(metadata, sort_keys=True, ensure_ascii=False, default=str),
    }


def encode_event(event, source):
    occurred = event.created_at
    if occurred is not None and timezone.is_naive(occurred):
        occurred = timezone.make_aware(occurred, timezone.utc)
    metadata = event.metadata if isinstance(event.metadata, dict) else {}
    url = event.url or ""
    # NOTE: source is caller-supplied (group key); the encoded "source" field
    # is derived from metadata inside _encode_archive_record and must match.
    assert source == _archive_source_from_metadata(metadata), (
        f"encode_event source mismatch: {source!r} vs metadata")
    return {
        "source": source,
        "event_id": event.pk,
        "source_event_id": event.provider_event_id or f"relay:{event.pk}",
        "event_type": event.event_type,
        "occurred_at": occurred,
        "campaign_id": event.campaign_id or 0,
        "campaign_external_key": getattr(event.campaign, "external_key", "") or "",
        "campaign_recipient_id": event.campaign_recipient_id or 0,
        "transactional_message_id": event.transactional_message_id or 0,
        "template_key": getattr(event.transactional_message, "template_key", "") or "",
        "contact_id": event.contact_id or 0,
        "client_id": event.client_id or 0,
        "audience_id": event.audience_id or 0,
        "email_sha256": email_sha256(event_email(event)),
        "topic": topic_for_url(url) if event.event_type == EmailEventType.CLICK else "",
        "url": url,
        "ip": str(event.ip or ""),
        "country": event.country or "",
        "city": event.city or "",
        "metadata_json": json.dumps(metadata, sort_keys=True, ensure_ascii=False, default=str),
    }


def encode_archived_row(row, source=None):
    """Encode one narrow-projection dict from ARCHIVE_EVENT_COLUMNS.

    Output is identical to encode_event for the same logical row; the
    archive loop uses this so it never instantiates full ORM objects.
    """
    metadata = row.get("metadata")
    actual = _archive_source_from_metadata(metadata)
    if source is not None:
        assert source == actual, (
            f"encode_archived_row source mismatch: {source!r} vs metadata")
    else:
        source = actual
    record = _encode_archive_record(
        pk=row["id"],
        provider_event_id=row.get("provider_event_id") or "",
        event_type=row.get("event_type"),
        occurred_at=row.get("created_at"),
        campaign_id=row.get("campaign_id"),
        campaign_external_key=row.get("campaign__external_key") or "",
        campaign_recipient_id=row.get("campaign_recipient_id"),
        transactional_message_id=row.get("transactional_message_id"),
        template_key=row.get("transactional_message__template_key") or "",
        contact_id=row.get("contact_id"),
        client_id=row.get("client_id"),
        audience_id=row.get("audience_id"),
        normalized_email=row.get("contact__normalized_email") or "",
        url=row.get("url") or "",
        metadata=metadata,
        ip=row.get("ip"),
        country=row.get("country") or "",
        city=row.get("city") or "",
    )
    # Belt and braces: the shared core derives source from metadata, so the
    # group key and the encoded field cannot drift.
    assert record["source"] == source
    return record


def events_to_parquet_bytes(rows):
    """Encode already-fetched event dicts (from encode_event) to Parquet bytes."""
    table = pa.Table.from_pylist(rows, schema=PARQUET_SCHEMA) if rows else pa.Table.from_pylist(
        [], schema=PARQUET_SCHEMA)
    buffer = io.BytesIO()
    pq.write_table(table, buffer, compression="zstd")
    return buffer.getvalue()


def parquet_key(source, day, run_id, part):
    return (
        f"{archive_prefix()}source={source}/year={day.year:04d}"
        f"/month={day.month:02d}/day={day.day:02d}"
        f"/events-{run_id}-{part:04d}.parquet"
    )


# ---------------------------------------------------------------------------
# Manifest (cumulative index; exact keys, no S3 listing needed)
# ---------------------------------------------------------------------------

MANIFEST_VERSION = 1


def load_manifest(client):
    try:
        response = client.get_object(Bucket=archive_bucket(), Key=manifest_key())
        manifest = json.loads(response["Body"].read().decode("utf-8"))
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code == "NoSuchKey":
            return {"version": MANIFEST_VERSION, "files": []}
        if code == "AccessDenied":
            # Without s3:ListBucket (not granted, by design), S3 answers a
            # GetObject on a MISSING key with 403 instead of 404. The first
            # run bootstraps the manifest: proceed empty, and let the
            # manifest save (a PutObject, which is granted) prove writability
            # before anything is deleted.
            logger.warning("event archive manifest not readable; bootstrapping empty (%s)", code)
            return {"version": MANIFEST_VERSION, "files": []}
        raise
    if manifest.get("version") != MANIFEST_VERSION or not isinstance(manifest.get("files"), list):
        raise ValueError("Unsupported event archive manifest")
    return manifest


def save_manifest(client, manifest):
    body = json.dumps(manifest, sort_keys=True).encode("utf-8")
    client.put_object(Bucket=archive_bucket(), Key=manifest_key(), Body=body,
                      ContentType="application/json")


def manifest_files_for_range(manifest, since, until):
    """Manifest file entries whose UTC day is in [since, until] (dates)."""
    selected = []
    for entry in manifest.get("files", []):
        try:
            day = datetime.strptime(entry["day"], "%Y-%m-%d").date()
        except (KeyError, TypeError, ValueError):
            continue
        if since <= day <= until:
            selected.append(entry)
    return sorted(selected, key=lambda item: (item["day"], item["key"]))


def upload_parquet_groups(client, manifest, groups, run_id, extras=None, part_start=0):
    """Upload encoded row groups, verify each by sha256 round-trip.

    ``groups`` maps (source, day) -> list of encoded row dicts; ``extras``
    optionally maps the same keys to extra manifest fields. ``part_start``
    is the first part number for this call: callers that upload in several
    flushes/chunks under one ``run_id`` must thread the returned next part
    through, otherwise repeated calls reuse the same keys and later flushes
    silently overwrite earlier S3 objects (manifest then overcounts S3).
    Returns (uploaded_entries, bytes_uploaded, next_part). Appends to
    ``manifest`` (caller saves it) but deletes nothing. Any verification
    failure raises.
    """
    uploaded, part, total_bytes = [], part_start, 0
    for (source, day), rows in sorted(groups.items()):
        payload = events_to_parquet_bytes(rows)
        digest = hashlib.sha256(payload).hexdigest()
        key = parquet_key(source, day, run_id, part)
        part += 1
        client.put_object(Bucket=archive_bucket(), Key=key, Body=payload,
                          ContentType="application/octet-stream")
        check = client.get_object(Bucket=archive_bucket(), Key=key)["Body"].read()
        if hashlib.sha256(check).hexdigest() != digest:
            raise ValueError(f"archive upload verification failed for {key}")
        entry = {
            "key": key, "sha256": digest, "rows": len(rows), "bytes": len(payload),
            "source": source, "day": day.isoformat(),
        }
        if extras and (source, day) in extras:
            entry.update(extras[(source, day)])
        uploaded.append(entry)
        total_bytes += len(payload)
    manifest["files"].extend(uploaded)
    return uploaded, total_bytes, part


# ---------------------------------------------------------------------------
# Daily engagement rollup (ledger-gated; archive deletes only rolled days)
# ---------------------------------------------------------------------------

ROLLUP_TYPES = (
    EmailEventType.OPEN, EmailEventType.CLICK, EmailEventType.BOUNCE,
    EmailEventType.COMPLAINT, EmailEventType.UNSUBSCRIBE,
)


def pending_rollup_days(*, today=None, limit=None):
    """Complete (before today) UTC days with events that are not yet rolled.

    Walks forward from the ledger watermark (or the oldest event day), so
    the common steady state is a couple of cheap indexed EXISTS queries.
    """
    today = today or timezone.now().date()
    rolled = set(EngagementRollupDay.objects.values_list("day", flat=True))
    if rolled:
        cursor = max(rolled) + timedelta(days=1)
    else:
        oldest = EmailEvent.objects.order_by("created_at").values_list("created_at", flat=True).first()
        if oldest is None:
            return []
        cursor = oldest.date()
    pending = []
    while cursor < today and (limit is None or len(pending) < limit):
        if cursor not in rolled and EmailEvent.objects.filter(
                created_at__gte=timezone.make_aware(datetime.combine(cursor, datetime.min.time())),
                created_at__lt=timezone.make_aware(datetime.combine(cursor + timedelta(days=1), datetime.min.time())),
        ).exists():
            pending.append(cursor)
        elif cursor not in rolled:
            pending.append(cursor)  # empty day: still ledger it, so the walk ends
        cursor += timedelta(days=1)
    return pending


def link_identity(contact_id, metadata):
    """Per-day unique-clicker identity: contact, or exact Mailchimp source ID."""
    if contact_id:
        return f"contact:{contact_id}"
    if isinstance(metadata, dict):
        source = metadata.get("mailchimp")
        if isinstance(source, dict) and source.get("list_id") and source.get("email_id"):
            return f"mailchimp:{source.get('datacenter', '')}:{source['list_id']}:{source['email_id']}"
    return ""


ROLLUP_HEARTBEAT_EVERY_ROWS = 5000
ROLLUP_BULK_BATCH_SIZE = 500


def rollup_engagement_day(day, *, heartbeat=None):
    """Fold one complete UTC day of events into the summary tables.

    Single streaming pass over the day's rollup-relevant rows: the
    ROLLUP_TYPES filter is pushed into SQL, so delivery/sent rows are never
    fetched or decoded. `events` still counts every event of the day via a
    cheap count query. Monthly open/click counts
    accumulate (+=) so independent sources for the same day compose: the
    ledger guarantees each Postgres day folds once, and the one-off
    Mailchimp-opens backfill folds the raw-archive opens exactly once.
    Extremes merge by min/max and are safe to re-merge.

    The read-only scan runs outside ``transaction.atomic()`` so ``heartbeat``
    pulses (including DB heartbeat updates) commit immediately during large
    days instead of starving container healthchecks or the watchdog.
    """
    start = timezone.make_aware(datetime.combine(day, datetime.min.time()))
    end = start + timedelta(days=1)
    year_month = f"{day.year:04d}-{day.month:02d}"
    monthly_counts = {}
    extremes = {}
    link_totals = {}
    link_identities = {}
    columns = ("contact_id", "audience_id", "client_id", "campaign_id", "url",
               "metadata", "created_at", "event_type")
    day_queryset = EmailEvent.objects.filter(created_at__gte=start, created_at__lt=end)
    total = day_queryset.count()
    for row_index, (contact_id, audience_id, client_id, campaign_id, url, metadata,
                    created_at, event_type) in enumerate(
            day_queryset.filter(event_type__in=ROLLUP_TYPES).order_by()
            .values_list(*columns).iterator(chunk_size=ROLLUP_HEARTBEAT_EVERY_ROWS), start=1):
        erased = isinstance(metadata, dict) and bool(
            metadata.get("erased") or metadata.get("source_history_erased"))
        if event_type in (EmailEventType.OPEN, EmailEventType.CLICK) and contact_id and not erased:
            # Transactional events carry a client but no audience; they stay
            # out of the audience-scoped monthly table (their message rows
            # keep first open/click forever). Extremes are scope-agnostic.
            if audience_id and client_id:
                counts = monthly_counts.setdefault((contact_id, audience_id, client_id), [0, 0])
                counts[0 if event_type == EmailEventType.OPEN else 1] += 1
            slot = extremes.setdefault(contact_id, {})
            if event_type == EmailEventType.OPEN:
                slot["first_open_at"] = min(slot.get("first_open_at") or created_at, created_at)
                slot["last_open_at"] = max(slot.get("last_open_at") or created_at, created_at)
            else:
                slot["first_click_at"] = min(slot.get("first_click_at") or created_at, created_at)
                slot["last_click_at"] = max(slot.get("last_click_at") or created_at, created_at)
        elif event_type in (EmailEventType.BOUNCE, EmailEventType.COMPLAINT,
                            EmailEventType.UNSUBSCRIBE) and contact_id and not erased:
            slot = extremes.setdefault(contact_id, {})
            key = {"bounce": "last_bounce_at", "complaint": "last_complaint_at"}.get(
                event_type, "last_unsubscribe_at")
            slot[key] = max(slot.get(key) or created_at, created_at)
        if event_type == EmailEventType.CLICK and url and campaign_id and not erased:
            link_totals[(campaign_id, url)] = link_totals.get((campaign_id, url), 0) + 1
            identity = link_identity(contact_id, metadata)
            link_identities.setdefault((campaign_id, url), set()).add(
                identity or f"row:{campaign_id}:{url}:{row_index}")
        if heartbeat is not None and row_index % ROLLUP_HEARTBEAT_EVERY_ROWS == 0:
            heartbeat()

    monthly_items = [
        (contact_id, audience_id, client_id, year_month, opens, clicks)
        for (contact_id, audience_id, client_id), (opens, clicks) in monthly_counts.items()
        if opens or clicks
    ]
    with transaction.atomic():
        _bulk_add_monthly_engagement(monthly_items)
        bulk_merge_engagement_extremes(extremes)
        for (campaign_id, url), count in link_totals.items():
            stat, _ = CampaignLinkStat.objects.get_or_create(campaign_id=campaign_id, url=url)
            # Totals accumulate exactly; uniques sum day-uniques (documented
            # approximation: a repeat cross-day clicker on one link counts twice).
            stat.total_clicks += count
            stat.unique_clickers += len(link_identities[(campaign_id, url)])
            stat.save(update_fields=["total_clicks", "unique_clickers", "updated_at"])

        EngagementRollupDay.objects.get_or_create(day=day)
    return {"day": str(day), "events": total}


def rollup_finished_engagement_days(*, today=None, max_days=None, heartbeat=None):
    """Roll up to max_days pending days, oldest first.

    Returns (days_done, events_folded). Never raises: a hygiene sweep must
    not take down the scheduler loop.
    """
    if max_days is None:
        max_days = settings.RELAY_ENGAGEMENT_ROLLUP_DAYS_PER_RUN
    done, folded = 0, 0
    try:
        for day in pending_rollup_days(today=today, limit=max_days):
            result = rollup_engagement_day(day, heartbeat=heartbeat)
            done += 1
            folded += result["events"]
            if heartbeat is not None:
                heartbeat()
    except Exception:
        logger.exception("engagement rollup failed; retrying next pass")
    return done, folded


# ---------------------------------------------------------------------------
# Mailchimp opens backfill: raw opens.jsonl -> Parquet + summaries (one-off)
# ---------------------------------------------------------------------------

# Rows kept in memory per flush; each flush uploads one Parquet part per day.
BACKFILL_FLUSH_ROWS = 200000


def encode_mailchimp_open(row, campaign_info, contact_id):
    """Encode one normalized opens.jsonl row to the Parquet schema dict."""
    occurred = row["timestamp"]
    if isinstance(occurred, str):
        occurred = datetime.fromisoformat(occurred.replace("Z", "+00:00"))
    if timezone.is_naive(occurred):
        occurred = timezone.make_aware(occurred, timezone.utc)
    relay_id, client_id, audience_id = campaign_info or (0, 0, 0)
    return {
        "source": "mailchimp",
        "event_id": 0,  # no Postgres row; rehydrate assigns fresh ids
        "source_event_id": row["source_event_id"],
        "event_type": EmailEventType.OPEN,
        "occurred_at": occurred,
        "campaign_id": relay_id,
        "campaign_external_key": "",
        "campaign_recipient_id": 0,
        "transactional_message_id": 0,
        "template_key": "",
        "contact_id": contact_id,
        "client_id": client_id,
        "audience_id": audience_id,
        "email_sha256": email_sha256(row.get("email_address", "")),
        "topic": "",
        "url": "",
        "ip": row.get("ip", "") or "",
        "country": "",
        "city": "",
        "metadata_json": json.dumps({
            "provider": "mailchimp",
            "mailchimp": {key: row.get(key) for key in
                          ("campaign_id", "list_id", "email_id", "occurrence")},
        }, sort_keys=True),
    }


EXTREME_FIELDS = (
    "first_open_at",
    "last_open_at",
    "first_click_at",
    "last_click_at",
    "last_bounce_at",
    "last_complaint_at",
    "last_unsubscribe_at",
)


def fetch_monthly_existing(keys):
    """Existing monthly rows for (contact, audience, client, year_month) keys.

    Backend-agnostic (no row-value IN): one ORM query per 2000 contacts over
    the key months, then exact-match in Python. Returns {(...): (id, opens, clicks)}.
    """
    keys_set = set(keys)
    if not keys_set:
        return {}
    months = sorted({key[3] for key in keys_set})
    contacts = sorted({key[0] for key in keys_set})
    found = {}
    for index in range(0, len(contacts), 2000):
        chunk = contacts[index:index + 2000]
        for row in ContactMonthlyEngagement.objects.filter(
                contact_id__in=chunk, year_month__in=months).values(
                "id", "contact_id", "audience_id", "client_id", "year_month",
                "opens", "clicks").iterator(chunk_size=2000):
            key = (row["contact_id"], row["audience_id"], row["client_id"], row["year_month"])
            if key in keys_set:
                found[key] = (row["id"], row["opens"], row["clicks"])
    return found


def _pg_bulk_update_monthly(to_update, batch_size=ROLLUP_BULK_BATCH_SIZE):
    """Update ContactMonthlyEngagement rows via unnest join on PostgreSQL."""
    table = ContactMonthlyEngagement._meta.db_table
    sql = (
        f'UPDATE "{table}" AS t SET opens = v.opens, clicks = v.clicks '
        f'FROM (SELECT * FROM unnest(%s::bigint[], %s::integer[], %s::integer[])) '
        f'AS v(id, opens, clicks) WHERE t.id = v.id'
    )
    with connection.cursor() as cursor:
        for index in range(0, len(to_update), batch_size):
            batch = to_update[index:index + batch_size]
            cursor.execute(sql, [
                [obj.pk for obj in batch],
                [obj.opens for obj in batch],
                [obj.clicks for obj in batch],
            ])


def _pg_bulk_update_extremes(to_update, batch_size=ROLLUP_BULK_BATCH_SIZE):
    """Update ContactEngagementSummary rows via unnest join on PostgreSQL."""
    table = ContactEngagementSummary._meta.db_table
    fields = [*EXTREME_FIELDS, "updated_at"]
    set_clause = ", ".join(f'"{field}" = v."{field}"' for field in fields)
    types = ", ".join("%s::timestamptz[]" for _ in fields)
    cols = ", ".join(fields)
    sql = (
        f'UPDATE "{table}" AS t SET {set_clause} '
        f'FROM (SELECT * FROM unnest(%s::bigint[], {types})) '
        f'AS v(contact_id, {cols}) WHERE t.contact_id = v.contact_id'
    )
    with connection.cursor() as cursor:
        for index in range(0, len(to_update), batch_size):
            batch = to_update[index:index + batch_size]
            params = [[obj.contact_id for obj in batch]]
            for field in fields:
                params.append([getattr(obj, field) for obj in batch])
            cursor.execute(sql, params)


def _bulk_add_monthly_engagement(items):
    """Add per-(contact, audience, client, month) open/click counts in bulk.

    ``items`` is a sequence of ``(contact_id, audience_id, client_id,
    year_month, opens, clicks)``. Both the Mailchimp-opens backfill and the
    daily rollup use this additive path on disjoint sources.
    """
    items = [item for item in items if item[4] or item[5]]
    if not items:
        return
    existing = fetch_monthly_existing(
        [(contact_id, audience_id, client_id, year_month)
         for contact_id, audience_id, client_id, year_month, _, _ in items])
    to_update, to_create = [], []
    for contact_id, audience_id, client_id, year_month, opens, clicks in items:
        key = (contact_id, audience_id, client_id, year_month)
        if key in existing:
            row_id, current_opens, current_clicks = existing[key]
            to_update.append(ContactMonthlyEngagement(
                id=row_id, contact_id=contact_id, audience_id=audience_id,
                client_id=client_id, year_month=year_month,
                opens=current_opens + opens, clicks=current_clicks + clicks))
        else:
            to_create.append(ContactMonthlyEngagement(
                contact_id=contact_id, audience_id=audience_id, client_id=client_id,
                year_month=year_month, opens=opens, clicks=clicks))
    if to_update:
        if connection.vendor == "postgresql":
            _pg_bulk_update_monthly(to_update, batch_size=ROLLUP_BULK_BATCH_SIZE)
        else:
            # Chunked: one giant CASE per field stalls (or blows the param
            # limit) once a flush holds tens of thousands of contacts.
            ContactMonthlyEngagement.objects.bulk_update(
                to_update, ["opens", "clicks"], batch_size=ROLLUP_BULK_BATCH_SIZE)
    if to_create:
        ContactMonthlyEngagement.objects.bulk_create(to_create, batch_size=1000)


def bulk_add_monthly_opens(monthly):
    """Add per-(contact, audience, client, month) open counts in bulk."""
    items = [(*scope, year_month, opens, 0)
             for (scope, year_month), opens in monthly.items() if opens]
    _bulk_add_monthly_engagement(items)


def bulk_merge_engagement_extremes(extremes):
    """Merge per-contact engagement extreme instants in bulk (min/max wins)."""
    contact_ids = list(extremes)
    if not contact_ids:
        return
    existing = ContactEngagementSummary.objects.filter(
        contact_id__in=contact_ids).in_bulk(field_name="contact_id")
    now = timezone.now()
    to_update, to_create = [], []
    for contact_id, slot in extremes.items():
        summary = existing.get(contact_id)
        if summary is None:
            kwargs = {field: slot[field] for field in EXTREME_FIELDS if slot.get(field) is not None}
            if kwargs:
                to_create.append(ContactEngagementSummary(contact_id=contact_id, **kwargs))
            continue
        changed = False
        for field, value in slot.items():
            if value is None:
                continue
            current = getattr(summary, field)
            if field.startswith("first_"):
                if current is None or value < current:
                    setattr(summary, field, value)
                    changed = True
            elif current is None or value > current:
                setattr(summary, field, value)
                changed = True
        if changed:
            summary.updated_at = now
            to_update.append(summary)
    if to_create:
        ContactEngagementSummary.objects.bulk_create(to_create, batch_size=1000)
    if to_update:
        if connection.vendor == "postgresql":
            _pg_bulk_update_extremes(to_update, batch_size=ROLLUP_BULK_BATCH_SIZE)
        else:
            # Chunked: a single CASE-WHEN per contact stalls past a few thousand
            # rows (observed: one 2000-row bulk_update burned an hour of CPU).
            ContactEngagementSummary.objects.bulk_update(
                to_update, [*EXTREME_FIELDS, "updated_at"], batch_size=ROLLUP_BULK_BATCH_SIZE)


def bulk_merge_open_extremes(extremes):
    """Merge per-contact first/last open instants in bulk (min/max wins)."""
    bulk_merge_engagement_extremes(extremes)


def mailchimp_campaign_map():
    """Map (mailchimp campaign_id, list_id) -> (relay id, client id, audience id)."""
    from mailing.models import Campaign  # noqa: PLC0415 - avoid import cycle at load

    mapping = {}
    for campaign in Campaign.objects.filter(
            metadata__provider="mailchimp", metadata__historical_import=True).only(
            "id", "client_id", "audience_id", "metadata").iterator(chunk_size=2000):
        provenance = (campaign.metadata or {}).get("mailchimp", {})
        if isinstance(provenance, dict) and provenance.get("campaign_id") and provenance.get("list_id"):
            mapping[(provenance["campaign_id"], provenance["list_id"])] = (
                campaign.pk, campaign.client_id, campaign.audience_id)
    return mapping


def backfill_mailchimp_opens(*, opens_path, dry_run=False, client=None, run_id=None,
                              upload_only=False):
    """Write a normalized opens.jsonl archive into the Parquet dataset.

    Opens never enter Postgres (Parquet-only, per the analytics plan). Unless
    ``upload_only`` is set, matched contacts also fold into
    ContactMonthlyEngagement/ContactEngagementSummary (additive, same
    convention as the daily rollup). Manual one-off: run once per archive
    file. Use ``reconcile_engagement_summaries`` (absolute values) to repair
    any partially folded state instead of re-running the fold. Returns a
    report dict; dry-run streams the file and reports without uploading.
    """
    from mailing.models import Contact  # noqa: PLC0415 - avoid import cycle at load

    run_id = run_id or timezone.now().strftime("%Y%m%dT%H%M%S")
    if client is None and not dry_run:
        client = archive_s3_client()
    manifest = load_manifest(client) if not dry_run else {"version": MANIFEST_VERSION, "files": []}
    campaign_map = mailchimp_campaign_map()
    counts = {"rows_seen": 0, "uploaded": 0, "bytes": 0, "files": 0,
              "contacts_matched": 0, "contacts_unlinked": 0, "campaigns_mapped": 0,
              "campaigns_unmapped": 0}
    days = set()
    contact_map = {}
    if not dry_run:
        # Pass 1: collect distinct emails, then resolve all contacts at once.
        emails = set()
        with open(opens_path, encoding="utf-8") as stream:
            for line in stream:
                email = (json.loads(line).get("email_address") or "").strip().casefold()
                if email:
                    emails.add(email)
        emails = sorted(emails)
        for index in range(0, len(emails), 5000):
            chunk = emails[index:index + 5000]
            contact_map.update(Contact.objects.filter(
                normalized_email__in=chunk).values_list("normalized_email", "id"))

    # Part numbers must stay unique across flushes of one run: reusing a
    # key overwrites the earlier S3 object while the manifest keeps both
    # entries (silent archive loss + manifest overcount).
    part_state = [0]

    def flush(buffer):
        groups, monthly, extremes = {}, {}, {}
        for encoded, info, contact_id, attributed in buffer:
            day = encoded["occurred_at"].date()
            groups.setdefault(("mailchimp", day), []).append(encoded)
            if not attributed:
                continue
            key = (contact_id, info[2], info[1])
            year_month = f"{day.year:04d}-{day.month:02d}"
            slot = monthly.setdefault((key, year_month), 0)
            monthly[(key, year_month)] = slot + 1
            slot2 = extremes.setdefault(contact_id, {})
            occurred = encoded["occurred_at"]
            slot2["first_open_at"] = min(slot2.get("first_open_at") or occurred, occurred)
            slot2["last_open_at"] = max(slot2.get("last_open_at") or occurred, occurred)
        if not dry_run:
            uploaded, batch_bytes, part_state[0] = upload_parquet_groups(
                client, manifest, groups, run_id, part_start=part_state[0])
            counts["uploaded"] += sum(entry["rows"] for entry in uploaded)
            counts["bytes"] += batch_bytes
            counts["files"] += len(uploaded)
            if not upload_only:
                bulk_add_monthly_opens(monthly)
                bulk_merge_open_extremes(extremes)
        else:
            counts["uploaded"] += sum(len(rows) for rows in groups.values())

    buffer = []
    with open(opens_path, encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            counts["rows_seen"] += 1
            info = campaign_map.get((row["campaign_id"], row["list_id"]))
            if info is None:
                counts["campaigns_unmapped"] += 1
                if dry_run:
                    continue
                info = (0, 0, 0)
            else:
                counts["campaigns_mapped"] += 1
            email = (row.get("email_address") or "").strip().casefold()
            contact_id = contact_map.get(email, 0) if email else 0
            # Fully attributed rows (known contact + mapped Relay campaign)
            # fold into the summaries; the rest is Parquet-only.
            attributed = bool(contact_id) and info != (0, 0, 0)
            if attributed:
                counts["contacts_matched"] += 1
            else:
                counts["contacts_unlinked"] += 1
            days.add(row["timestamp"][:10])
            buffer.append((encode_mailchimp_open(
                row, info if info != (0, 0, 0) else None, contact_id), info, contact_id, attributed))
            if len(buffer) >= BACKFILL_FLUSH_ROWS:
                flush(buffer)
                buffer = []
    flush(buffer)
    if not dry_run:
        manifest["updated_at"] = timezone.now().isoformat()
        save_manifest(client, manifest)
    logger.info("mailchimp opens backfill rows=%d files=%d bytes=%d",
                counts["rows_seen"], counts["files"], counts["bytes"])
    return {"dry_run": dry_run, "rows_seen": counts["rows_seen"], "uploaded_rows": counts["uploaded"],
            "bytes": counts["bytes"], "files": counts["files"], "days": len(days),
            "contacts_matched": counts["contacts_matched"],
            "contacts_unlinked": counts["contacts_unlinked"],
            "campaigns_mapped": counts["campaigns_mapped"],
            "campaigns_unmapped": counts["campaigns_unmapped"]}


# ---------------------------------------------------------------------------
# Reconcile: absolute monthly/extremes from PG events + opens files
# ---------------------------------------------------------------------------

def reconcile_engagement_summaries(*, opens_paths, dry_run=False, today=None, cutoff_days=2):
    """Set engagement summaries to absolute recomputed values (bulk).

    Expected monthly opens/clicks = PG-event GROUP BYs + opens-file folds;
    extremes = PG min/max merged with opens-file min/max. Absolute upsert
    (not additive), so rerunning yields identical values: this is the repair
    path for any partially folded state -- never re-run an additive fold to
    fix a partial fold. Returns a report; dry-run only diffs and reports.
    """
    from mailing.models import Contact  # noqa: PLC0415 - avoid import cycle at load

    campaign_map = mailchimp_campaign_map()
    # Contact map over all opens files (one batched resolve).
    emails = set()
    for path in opens_paths:
        with open(path, encoding="utf-8") as stream:
            for line in stream:
                email = (json.loads(line).get("email_address") or "").strip().casefold()
                if email:
                    emails.add(email)
    contact_map = {}
    emails = sorted(emails)
    for index in range(0, len(emails), 5000):
        chunk = emails[index:index + 5000]
        contact_map.update(Contact.objects.filter(
            normalized_email__in=chunk).values_list("normalized_email", "id"))

    expected_monthly, expected_extremes = {}, {}
    files_rows = 0
    for path in opens_paths:
        with open(path, encoding="utf-8") as stream:
            for line in stream:
                row = json.loads(line)
                files_rows += 1
                info = campaign_map.get((row["campaign_id"], row["list_id"]))
                if info is None:
                    continue
                email = (row.get("email_address") or "").strip().casefold()
                contact_id = contact_map.get(email, 0) if email else 0
                if not contact_id:
                    continue
                occurred = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
                if timezone.is_naive(occurred):
                    occurred = timezone.make_aware(occurred, timezone.utc)
                key = ((contact_id, info[2], info[1]),
                       f"{occurred.year:04d}-{occurred.month:02d}")
                slot = expected_monthly.setdefault(key, [0, 0])
                slot[0] += 1
                slot2 = expected_extremes.setdefault(contact_id, {})
                slot2["first_open_at"] = min(slot2.get("first_open_at") or occurred, occurred)
                slot2["last_open_at"] = max(slot2.get("last_open_at") or occurred, occurred)

    # PG side, streamed in chunks to bound memory (ORM: same SQL on PG/SQLite).
    # Cutoff: the scheduler owns days >= cutoff (it folds them exactly once
    # when they complete). Reconciling those days too could clobber a
    # concurrent scheduler fold, so monthly keys at/after the cutoff month
    # are skipped, and last_* extremes only move for contacts with no PG
    # activity since the cutoff. first_* moves are always safe (true minima
    # only decrease as older sources arrive, and the scheduler never lowers
    # them: new days are newer than any first instant it could set).
    cutoff = (today if today is not None else timezone.now().date()) - timedelta(days=cutoff_days)
    cutoff_start = timezone.make_aware(datetime.combine(cutoff, datetime.min.time()))
    cutoff_month = f"{cutoff.year:04d}-{cutoff.month:02d}"
    pg_scope = EmailEvent.objects.filter(
        contact__isnull=False, audience__isnull=False, client__isnull=False,
        event_type__in=ROLLUP_TYPES, created_at__lt=cutoff_start)
    for row in pg_scope.order_by().values(
            "contact_id", "audience_id", "client_id", month=TruncMonth("created_at")
    ).annotate(
        opens=Count("pk", filter=Q(event_type=EmailEventType.OPEN)),
        clicks=Count("pk", filter=Q(event_type=EmailEventType.CLICK)),
    ).iterator(chunk_size=5000):
        year_month = row["month"].strftime("%Y-%m")
        key = ((row["contact_id"], row["audience_id"], row["client_id"]), year_month)
        slot = expected_monthly.setdefault(key, [0, 0])
        slot[0] += row["opens"] or 0
        slot[1] += row["clicks"] or 0
    for row in EmailEvent.objects.filter(
            contact__isnull=False, event_type__in=ROLLUP_TYPES,
            created_at__lt=cutoff_start,
    ).order_by().values("contact_id").annotate(
        first_open=Min("created_at", filter=Q(event_type=EmailEventType.OPEN)),
        last_open=Max("created_at", filter=Q(event_type=EmailEventType.OPEN)),
        first_click=Min("created_at", filter=Q(event_type=EmailEventType.CLICK)),
        last_click=Max("created_at", filter=Q(event_type=EmailEventType.CLICK)),
        last_bounce=Max("created_at", filter=Q(event_type=EmailEventType.BOUNCE)),
        last_complaint=Max("created_at", filter=Q(event_type=EmailEventType.COMPLAINT)),
        last_unsubscribe=Max("created_at", filter=Q(event_type=EmailEventType.UNSUBSCRIBE)),
    ).iterator(chunk_size=5000):
        slot = expected_extremes.setdefault(row["contact_id"], {})
        for field, value, is_first in (
                ("first_open_at", row["first_open"], True),
                ("last_open_at", row["last_open"], False),
                ("first_click_at", row["first_click"], True),
                ("last_click_at", row["last_click"], False),
                ("last_bounce_at", row["last_bounce"], False),
                ("last_complaint_at", row["last_complaint"], False),
                ("last_unsubscribe_at", row["last_unsubscribe"], False)):
            if value is None:
                continue
            current = slot.get(field)
            if current is None or (value < current if is_first else value > current):
                slot[field] = value
    report = {"dry_run": dry_run, "file_rows": files_rows,
              "expected_monthly_keys": len(expected_monthly),
              "expected_contacts": len(expected_extremes),
              "monthly_updated": 0, "monthly_created": 0, "monthly_unchanged": 0,
              "extremes_updated": 0, "extremes_created": 0, "extremes_unchanged": 0,
              "diff_sample": []}
    items = list(expected_monthly.items())
    for index in range(0, len(items), 1000):
        chunk = items[index:index + 1000]
        # Months at/after the cutoff belong to the scheduler (it folds new
        # days exactly once); reconciling them could clobber a concurrent
        # scheduler fold, so they are skipped here (and contain no old opens).
        chunk = [(scope, year_month, values) for (scope, year_month), values in chunk
                 if year_month < cutoff_month]
        if not chunk:
            continue
        current = fetch_monthly_existing([(*scope, year_month) for scope, year_month, _ in chunk])
        to_update, to_create = [], []
        for scope, year_month, (opens, clicks) in chunk:
            key = (*scope, year_month)
            if key in current:
                row_id, cur_opens, cur_clicks = current[key]
                if (cur_opens, cur_clicks) == (opens, clicks):
                    report["monthly_unchanged"] += 1
                    continue
                to_update.append(ContactMonthlyEngagement(
                    id=row_id, contact_id=scope[0], audience_id=scope[1], client_id=scope[2],
                    year_month=year_month, opens=opens, clicks=clicks))
                report["monthly_updated"] += 1
            else:
                to_create.append(ContactMonthlyEngagement(
                    contact_id=scope[0], audience_id=scope[1], client_id=scope[2],
                    year_month=year_month, opens=opens, clicks=clicks))
                report["monthly_created"] += 1
        if dry_run:
            continue
        if to_update:
            ContactMonthlyEngagement.objects.bulk_update(to_update, ["opens", "clicks"])
        if to_create:
            ContactMonthlyEngagement.objects.bulk_create(to_create, batch_size=1000)
    if dry_run:
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM contact_monthly_engagement")
            report["monthly_rows_in_db"] = cursor.fetchone()[0]
            cursor.execute("SELECT count(*) FROM contact_engagement_summary")
            report["summaries_in_db"] = cursor.fetchone()[0]
    contact_ids = list(expected_extremes)
    # Contacts with PG activity since the cutoff belong to the scheduler for
    # recency: its folds keep their last_* current. Reconciling their last_*
    # could clobber a concurrent scheduler fold, so only first_* (true minima
    # the scheduler can never lower, since new days are newer) always write.
    recently_active = set(EmailEvent.objects.filter(
        created_at__gte=cutoff_start,
    ).values_list("contact_id", flat=True).distinct().iterator(chunk_size=5000))
    for index in range(0, len(contact_ids), 1000):
        chunk_ids = contact_ids[index:index + 1000]
        existing = ContactEngagementSummary.objects.filter(
            contact_id__in=chunk_ids).in_bulk(field_name="contact_id")
        to_update, to_create = [], []
        for contact_id in chunk_ids:
            slot = expected_extremes[contact_id]
            summary = existing.get(contact_id)
            if summary is None:
                to_create.append(ContactEngagementSummary(
                    contact_id=contact_id,
                    first_open_at=slot.get("first_open_at"),
                    last_open_at=slot.get("last_open_at"),
                    first_click_at=slot.get("first_click_at"),
                    last_click_at=slot.get("last_click_at"),
                    last_bounce_at=slot.get("last_bounce_at"),
                    last_complaint_at=slot.get("last_complaint_at"),
                    last_unsubscribe_at=slot.get("last_unsubscribe_at")))
                report["extremes_created"] += 1
                continue
            changed = False
            recent = contact_id in recently_active
            for field in ("first_open_at", "last_open_at", "first_click_at", "last_click_at",
                          "last_bounce_at", "last_complaint_at", "last_unsubscribe_at"):
                if slot.get(field) != getattr(summary, field):
                    if recent and not field.startswith("first_"):
                        # Scheduler-owned recency: its concurrent folds keep
                        # these current; reconciling them could clobber one.
                        continue
                    setattr(summary, field, slot.get(field))
                    changed = True
            if changed:
                summary.updated_at = timezone.now()
                to_update.append(summary)
                report["extremes_updated"] += 1
            else:
                report["extremes_unchanged"] += 1
        if not dry_run:
            if to_update:
                ContactEngagementSummary.objects.bulk_update(
                    to_update, ["first_open_at", "last_open_at", "first_click_at", "last_click_at",
                                "last_bounce_at", "last_complaint_at", "last_unsubscribe_at",
                                "updated_at"])
            if to_create:
                ContactEngagementSummary.objects.bulk_create(to_create, batch_size=1000)
    return report


# ---------------------------------------------------------------------------
# Archive: select -> Parquet -> upload -> verify -> manifest -> delete
# ---------------------------------------------------------------------------

def archive_cutoff(*, today=None, max_age_days=None):
    if max_age_days is None:
        max_age_days = settings.RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS
    today = today or timezone.now().date()
    return today - timedelta(days=max_age_days)


def run_event_archive(*, dry_run=False, max_rows=None, client=None, run_id=None, today=None,
                      heartbeat=None):
    """Move eligible raw events to S3 Parquet, then delete verified rows.

    Eligible = created before the cutoff day AND on a rolled-up UTC day.
    Batches are oldest-first; the run stops at the first batch touching an
    unrolled day (the rollup is behind) or at max_rows. Reads use a narrow
    values() projection (ARCHIVE_EVENT_COLUMNS) capped by the remaining
    max_rows budget, so neither the dry-run nor the delete path ever holds
    more than min(PARQUET_ROWS_PER_FILE, remaining) slim dicts plus their
    encoded form. Dry-run encodes in memory (no upload, no delete) and
    reports what would move. Returns a report dict; any verification
    failure raises before deletion. selected_rows/deleted_rows never exceed
    max_rows.
    """
    if max_rows is None:
        max_rows = settings.RELAY_EVENT_ARCHIVE_MAX_ROWS_PER_RUN
    max_rows = max(0, int(max_rows))
    cutoff = archive_cutoff(today=today)
    cutoff_start = timezone.make_aware(datetime.combine(cutoff, datetime.min.time()))
    rolled_days = set(EngagementRollupDay.objects.values_list("day", flat=True))
    unrolled_before_cutoff = sorted(
        day for day in pending_rollup_days(today=cutoff, limit=10000) if day < cutoff)
    if len(unrolled_before_cutoff) >= 10000:
        logger.warning("event archive waiting: rollup is far behind (%d days)", len(unrolled_before_cutoff))
        return {"dry_run": dry_run, "cutoff": cutoff.isoformat(), "eligible_rows": 0,
                "selected_rows": 0, "files": [], "deleted_rows": 0, "bytes_uploaded": 0,
                "waiting_on_rollup": True}
    unrolled = set(unrolled_before_cutoff)
    base = EmailEvent.objects.filter(created_at__lt=cutoff_start)
    if unrolled:
        # Oldest-first cursor pagination must skip unrolled days itself: the
        # first batch otherwise stops on the oldest unrolled day even when
        # rolled days with eligible rows exist later in the order.
        base = base.exclude(created_at__date__in=unrolled)
    base = base.order_by("created_at", "id")
    total_eligible = base.count()
    report = {
        "dry_run": dry_run,
        "cutoff": cutoff.isoformat(),
        "eligible_rows": total_eligible,
        "selected_rows": 0,
        "files": [],
        "deleted_rows": 0,
        "bytes_uploaded": 0,
    }
    run_id = run_id or timezone.now().strftime("%Y%m%dT%H%M%S")
    if client is None and not dry_run:
        client = archive_s3_client()
    manifest = None
    fetched = 0
    part = 0  # unique across chunks of one run (see upload_parquet_groups)
    last_seen = None  # (created_at, id) cursor
    while fetched < max_rows:
        remaining = max_rows - fetched
        # Bound the read by the remaining budget: a run with max_rows=10 must
        # never fetch (or delete) a full 50,000-row part.
        fetch_limit = min(PARQUET_ROWS_PER_FILE, remaining)
        chunk = base
        if last_seen is not None:
            at, pk = last_seen
            chunk = chunk.filter(Q(created_at__gt=at) | Q(created_at=at, id__gt=pk))
        rows = list(chunk.values(*ARCHIVE_EVENT_COLUMNS)[:fetch_limit])
        if not rows:
            break
        days = {row["created_at"].date() for row in rows}
        if not days <= rolled_days:
            # Oldest-first order: an unrolled day means the rollup is behind;
            # stop the run and leave everything (including newer rows) in place.
            break
        groups = {}
        for row in rows:
            groups.setdefault(
                (_archive_source_from_metadata(row.get("metadata")), row["created_at"].date()),
                [],
            ).append(row)
        verified_ids = []
        if dry_run:
            for (source, day), events in sorted(groups.items()):
                encoded = [encode_archived_row(event, source) for event in events]
                payload = events_to_parquet_bytes(encoded)
                report["selected_rows"] += len(events)
                report["estimated_bytes"] = report.get("estimated_bytes", 0) + len(payload)
                report.setdefault("groups", []).append(
                    {"source": source, "day": day.isoformat(), "rows": len(events)})
        else:
            try:
                encoded_groups, extras = {}, {}
                for (source, day), events in groups.items():
                    encoded_groups[(source, day)] = [
                        encode_archived_row(event, source) for event in events]
                    created = [event["created_at"] for event in events]
                    ids = [event["id"] for event in events]
                    extras[(source, day)] = {
                        "min_id": min(ids), "max_id": max(ids),
                        "min_at": min(created).isoformat(),
                        "max_at": max(created).isoformat(),
                    }
                if manifest is None:
                    manifest = load_manifest(client)
                uploaded, batch_bytes, part = upload_parquet_groups(
                    client, manifest, encoded_groups, run_id, extras=extras,
                    part_start=part)
                report["bytes_uploaded"] += batch_bytes
                report["files"].extend(uploaded)
                verified_ids = [event["id"] for events in groups.values() for event in events]
            except Exception:
                logger.exception("event archive upload failed; deleting nothing")
                raise
            ordered = sorted(verified_ids)
            deleted = 0
            for index in range(0, len(ordered), DELETE_CHUNK_ROWS):
                with transaction.atomic():
                    removed, _ = EmailEvent.objects.filter(
                        pk__in=ordered[index:index + DELETE_CHUNK_ROWS]).delete()
                    deleted += removed
            report["deleted_rows"] += deleted
            if deleted != len(ordered):
                logger.warning("event archive deleted %d of %d verified rows", deleted, len(ordered))
        fetched += len(rows)
        last_seen = (rows[-1]["created_at"], rows[-1]["id"])
        if heartbeat is not None:
            heartbeat()
        if len(rows) < fetch_limit:
            break
    if dry_run:
        return report
    if manifest is not None:
        manifest["updated_at"] = timezone.now().isoformat()
        save_manifest(client, manifest)
    if report["deleted_rows"]:
        OperatorAudit.objects.create(
            action=ARCHIVE_ACTION, target_type=ARCHIVE_TARGET, target_id=0,
            metadata={"run_id": run_id, "cutoff": report["cutoff"], "rows": report["deleted_rows"],
                      "bytes": report["bytes_uploaded"], "files": len(report["files"])},
        )
    logger.info("event_archive run=%s rows=%d bytes=%d files=%d", run_id, report["deleted_rows"],
                report["bytes_uploaded"], len(report["files"]))
    return report


# ---------------------------------------------------------------------------
# Rehydrate: load a date range back from the manifest
# ---------------------------------------------------------------------------

def rehydrate_event_range(*, since, until, dry_run=False, client=None, batch_size=1000):
    """Download manifest files for [since, until] and re-insert their rows.

    Original primary keys are reused (deleted ids sit below the sequence, so
    no collision); rows whose pk already exists are skipped and reported.
    Backfilled rows without a source pk (event_id 0, e.g. raw-archive
    opens) get fresh ids, matched on source_event_id to stay idempotent.
    Restores campaign/contact/client/audience links and original timestamps.
    """
    import pyarrow.parquet as _pq  # noqa: PLC0415 - heavy import only on demand

    if client is None:
        client = archive_s3_client()
    manifest = load_manifest(client)
    entries = manifest_files_for_range(manifest, since, until)
    report = {"dry_run": dry_run, "since": since.isoformat(), "until": until.isoformat(),
              "files": len(entries), "rows_seen": 0, "inserted": 0, "skipped_existing": 0}

    def build_event(row, pk):
        occurred = row["occurred_at"]
        if timezone.is_naive(occurred):
            occurred = timezone.make_aware(occurred, timezone.utc)
        return EmailEvent(
            id=pk,
            campaign_id=row["campaign_id"] or None,
            campaign_recipient_id=row["campaign_recipient_id"] or None,
            transactional_message_id=row["transactional_message_id"] or None,
            contact_id=row["contact_id"] or None,
            client_id=row["client_id"] or None,
            audience_id=row["audience_id"] or None,
            event_type=row["event_type"],
            provider_event_id=row["source_event_id"]
            if not row["source_event_id"].startswith("relay:") else "",
            url=row["url"] or "",
            ip=row["ip"] or None,
            country=row["country"] or None,
            city=row["city"] or None,
            metadata=json.loads(row["metadata_json"] or "{}"),
            created_at=occurred,
        ), occurred

    for entry in entries:
        payload = client.get_object(Bucket=archive_bucket(), Key=entry["key"])["Body"].read()
        if hashlib.sha256(payload).hexdigest() != entry["sha256"]:
            raise ValueError(f"archive file checksum mismatch for {entry['key']}")
        rows = _pq.read_table(io.BytesIO(payload)).to_pylist()
        report["rows_seen"] += len(rows)
        if dry_run:
            continue
        with_id = [row for row in rows if row["event_id"]]
        without_id = [row for row in rows if not row["event_id"]]
        existing_pks = set(EmailEvent.objects.filter(
            pk__in=[row["event_id"] for row in with_id]).values_list("pk", flat=True)) if with_id else set()
        existing_sources = set(EmailEvent.objects.filter(
            provider_event_id__in=[row["source_event_id"] for row in without_id]
        ).exclude(provider_event_id="").values_list("provider_event_id", flat=True)) if without_id else set()
        report["skipped_existing"] += len(existing_pks) + len([
            row for row in without_id if row["source_event_id"] in existing_sources])
        fresh_with_id = [row for row in with_id if row["event_id"] not in existing_pks]
        fresh_without_id = [row for row in without_id if row["source_event_id"] not in existing_sources]
        created = []
        for index in range(0, len(fresh_with_id), batch_size):
            chunk = fresh_with_id[index:index + batch_size]
            events = [build_event(row, row["event_id"])[0] for row in chunk]
            EmailEvent.objects.bulk_create(events, batch_size=batch_size)
            created.extend(zip(events, [row["occurred_at"] for row in chunk], strict=True))
        for index in range(0, len(fresh_without_id), batch_size):
            chunk = fresh_without_id[index:index + batch_size]
            events = [build_event(row, None)[0] for row in chunk]
            EmailEvent.objects.bulk_create(events, batch_size=batch_size)
            created.extend(zip(events, [row["occurred_at"] for row in chunk], strict=True))
        # Restore original timestamps (auto_now_add overrides bulk_create),
        # one UPDATE per distinct timestamp.
        wanted = {}
        for event, occurred in created:
            if timezone.is_naive(occurred):
                occurred = timezone.make_aware(occurred, timezone.utc)
            wanted.setdefault(occurred, []).append(event.pk)
        for occurred, ids in wanted.items():
            EmailEvent.objects.filter(pk__in=ids).update(created_at=occurred)
        report["inserted"] += len(created)
    logger.info("event_rehydrate since=%s until=%s inserted=%d skipped=%d files=%d",
                since, until, report["inserted"], report["skipped_existing"], len(entries))
    return report
