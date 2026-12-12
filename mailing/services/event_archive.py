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
from django.db import transaction
from django.db.models import Q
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


def event_email(event):
    metadata = event.metadata if isinstance(event.metadata, dict) else {}
    if metadata.get("provider") == "mailchimp":
        source = metadata.get("mailchimp")
        return source.get("email_address", "") if isinstance(source, dict) else ""
    contact = getattr(event, "contact", None)
    return getattr(contact, "normalized_email", "") if contact else ""


def encode_event(event, source):
    occurred = event.created_at
    if occurred is not None and timezone.is_naive(occurred):
        occurred = timezone.make_aware(occurred, timezone.utc)
    metadata = event.metadata if isinstance(event.metadata, dict) else {}
    url = event.url or ""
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
        if exc.response.get("Error", {}).get("Code") == "NoSuchKey":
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


@transaction.atomic
def rollup_engagement_day(day):
    """Fold one complete UTC day of events into the summary tables.

    Single streaming pass over the day's rows. Re-running a rolled day with
    its raw events intact yields identical values (monthly rows are replaced,
    summary extremes only move outward, link totals would double-count, so
    callers must not re-roll rolled days -- the ledger guarantees that).
    """
    start = timezone.make_aware(datetime.combine(day, datetime.min.time()))
    end = start + timedelta(days=1)
    year_month = f"{day.year:04d}-{day.month:02d}"
    monthly_counts = {}
    extremes = {}
    link_totals = {}
    link_identities = {}
    total = 0
    columns = ("contact_id", "audience_id", "client_id", "campaign_id", "url",
               "metadata", "created_at", "event_type")
    for contact_id, audience_id, client_id, campaign_id, url, metadata, created_at, event_type in (
            EmailEvent.objects.filter(created_at__gte=start, created_at__lt=end)
            .order_by().values_list(*columns).iterator(chunk_size=5000)):
        total += 1
        if event_type not in ROLLUP_TYPES:
            continue
        erased = isinstance(metadata, dict) and bool(
            metadata.get("erased") or metadata.get("source_history_erased"))
        if event_type in (EmailEventType.OPEN, EmailEventType.CLICK) and contact_id and not erased:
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
                identity or f"row:{campaign_id}:{url}:{total}")

    for (contact_id, audience_id, client_id), (opens, clicks) in monthly_counts.items():
        if opens or clicks:
            ContactMonthlyEngagement.objects.update_or_create(
                contact_id=contact_id, audience_id=audience_id, client_id=client_id,
                year_month=year_month, defaults={"opens": opens, "clicks": clicks},
            )
    for contact_id, slot in extremes.items():
        summary, _ = ContactEngagementSummary.objects.get_or_create(contact_id=contact_id)
        updates = {}
        for field, value in slot.items():
            if value is None:
                continue
            current = getattr(summary, field)
            if field.startswith("first_"):
                if current is None or value < current:
                    updates[field] = value
            elif current is None or value > current:
                updates[field] = value
        if updates:
            for field, value in updates.items():
                setattr(summary, field, value)
            summary.save(update_fields=[*updates, "updated_at"])
    for (campaign_id, url), count in link_totals.items():
        stat, _ = CampaignLinkStat.objects.get_or_create(campaign_id=campaign_id, url=url)
        # Totals accumulate exactly; uniques sum day-uniques (documented
        # approximation: a repeat cross-day clicker on one link counts twice).
        stat.total_clicks += count
        stat.unique_clickers += len(link_identities[(campaign_id, url)])
        stat.save(update_fields=["total_clicks", "unique_clickers", "updated_at"])

    EngagementRollupDay.objects.get_or_create(day=day)
    return {"day": str(day), "events": total}


def rollup_finished_engagement_days(*, today=None, max_days=None):
    """Roll up to max_days pending days, oldest first.

    Returns (days_done, events_folded). Never raises: a hygiene sweep must
    not take down the scheduler loop.
    """
    if max_days is None:
        max_days = settings.RELAY_ENGAGEMENT_ROLLUP_DAYS_PER_RUN
    done, folded = 0, 0
    try:
        for day in pending_rollup_days(today=today, limit=max_days):
            result = rollup_engagement_day(day)
            done += 1
            folded += result["events"]
    except Exception:
        logger.exception("engagement rollup failed; retrying next pass")
    return done, folded


# ---------------------------------------------------------------------------
# Archive: select -> Parquet -> upload -> verify -> manifest -> delete
# ---------------------------------------------------------------------------

def archive_cutoff(*, today=None, max_age_days=None):
    if max_age_days is None:
        max_age_days = settings.RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS
    today = today or timezone.now().date()
    return today - timedelta(days=max_age_days)


def run_event_archive(*, dry_run=False, max_rows=None, client=None, run_id=None, today=None):
    """Move eligible raw events to S3 Parquet, then delete verified rows.

    Eligible = created before the cutoff day AND on a rolled-up UTC day.
    Batches are oldest-first; the run stops at the first batch touching an
    unrolled day (the rollup is behind) or at max_rows. Dry-run encodes one
    batch in memory (no upload, no delete) and reports what would move.
    Returns a report dict; any verification failure raises before deletion.
    """
    if max_rows is None:
        max_rows = settings.RELAY_EVENT_ARCHIVE_MAX_ROWS_PER_RUN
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
    base = (EmailEvent.objects.filter(created_at__lt=cutoff_start)
            .select_related("contact", "campaign", "transactional_message")
            .order_by("created_at", "id"))
    total_eligible = base.exclude(created_at__date__in=unrolled).count() if unrolled else base.count()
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
    part = 0
    fetched = 0
    last_seen = None  # (created_at, id) cursor
    while fetched < max_rows:
        chunk = base
        if last_seen is not None:
            at, pk = last_seen
            chunk = chunk.filter(Q(created_at__gt=at) | Q(created_at=at, id__gt=pk))
        rows = list(chunk[:PARQUET_ROWS_PER_FILE])
        if not rows:
            break
        days = {event.created_at.date() for event in rows}
        if not days <= rolled_days:
            # Oldest-first order: an unrolled day means the rollup is behind;
            # stop the run and leave everything (including newer rows) in place.
            break
        groups = {}
        for event in rows:
            groups.setdefault((event_source(event), event.created_at.date()), []).append(event)
        verified_ids = []
        for (source, day), events in sorted(groups.items()):
            encoded = [encode_event(event, source) for event in events]
            payload = events_to_parquet_bytes(encoded)
            digest = hashlib.sha256(payload).hexdigest()
            if dry_run:
                report["selected_rows"] += len(events)
                report["estimated_bytes"] = report.get("estimated_bytes", 0) + len(payload)
                report.setdefault("groups", []).append(
                    {"source": source, "day": day.isoformat(), "rows": len(events)})
                continue
            key = parquet_key(source, day, run_id, part)
            part += 1
            client.put_object(Bucket=archive_bucket(), Key=key, Body=payload,
                              ContentType="application/octet-stream")
            check = client.get_object(Bucket=archive_bucket(), Key=key)["Body"].read()
            if hashlib.sha256(check).hexdigest() != digest:
                raise ValueError(f"archive upload verification failed for {key}")
            if manifest is None:
                manifest = load_manifest(client)
            manifest["files"].append({
                "key": key, "sha256": digest, "rows": len(events), "bytes": len(payload),
                "source": source, "day": day.isoformat(),
                "min_id": min(e.pk for e in events), "max_id": max(e.pk for e in events),
                "min_at": min(e.created_at for e in events).isoformat(),
                "max_at": max(e.created_at for e in events).isoformat(),
            })
            report["bytes_uploaded"] += len(payload)
            report["files"].append(manifest["files"][-1])
            verified_ids.extend(event.pk for event in events)
        if not dry_run:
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
        last_seen = (rows[-1].created_at, rows[-1].pk)
        if len(rows) < PARQUET_ROWS_PER_FILE:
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
    Restores campaign/contact/client/audience links and original timestamps.
    """
    import pyarrow.parquet as _pq  # noqa: PLC0415 - heavy import only on demand

    if client is None:
        client = archive_s3_client()
    manifest = load_manifest(client)
    entries = manifest_files_for_range(manifest, since, until)
    report = {"dry_run": dry_run, "since": since.isoformat(), "until": until.isoformat(),
              "files": len(entries), "rows_seen": 0, "inserted": 0, "skipped_existing": 0}
    for entry in entries:
        payload = client.get_object(Bucket=archive_bucket(), Key=entry["key"])["Body"].read()
        if hashlib.sha256(payload).hexdigest() != entry["sha256"]:
            raise ValueError(f"archive file checksum mismatch for {entry['key']}")
        rows = _pq.read_table(io.BytesIO(payload)).to_pylist()
        report["rows_seen"] += len(rows)
        if dry_run:
            continue
        pks = [row["event_id"] for row in rows]
        existing = set(EmailEvent.objects.filter(pk__in=pks).values_list("pk", flat=True))
        report["skipped_existing"] += len(existing)
        fresh = [row for row in rows if row["event_id"] not in existing]
        for index in range(0, len(fresh), batch_size):
            EmailEvent.objects.bulk_create([
                EmailEvent(
                    id=row["event_id"],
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
                )
                for row in fresh[index:index + batch_size]
            ], batch_size=batch_size)
        # Restore original timestamps (auto_now_add overrides bulk_create),
        # one UPDATE per distinct timestamp.
        wanted = {}
        for row in fresh:
            occurred = row["occurred_at"]
            if timezone.is_naive(occurred):
                occurred = timezone.make_aware(occurred, timezone.utc)
            wanted.setdefault(occurred, []).append(row["event_id"])
        for occurred, ids in wanted.items():
            EmailEvent.objects.filter(pk__in=ids).update(created_at=occurred)
        report["inserted"] += len(fresh)
    logger.info("event_rehydrate since=%s until=%s inserted=%d skipped=%d files=%d",
                since, until, report["inserted"], report["skipped_existing"], len(entries))
    return report
