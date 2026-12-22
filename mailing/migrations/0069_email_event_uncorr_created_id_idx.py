"""Index the uncorrelated early-SES recovery scan on (created_at, id).

``reconcile_uncorrelated_ses_events`` and ``_uncorrelated_backlog`` scan
``email_events`` for uncorrelated SES events in the last 7 days
(``campaign_recipient_id IS NULL AND transactional_message_id IS NULL AND
provider_event_id <> '' AND created_at >= cutoff``).

Without a partial index on ``(created_at, id)``, PostgreSQL overestimates
the joint selectivity of ``campaign_recipient_id IS NULL AND
transactional_message_id IS NULL`` (~114k estimated vs ~110 actual) and picks
an ``Index Scan using email_events_pkey`` across all ~7.2M rows (8.5–15+ s,
hitting ``statement_timeout`` or burning the 10 s sweep budget before reaching
recent early-delivery events, causing ``ses_outcome_gap`` alerts).

Transactional (not CONCURRENTLY) for the same advisory-lock reason documented
in ``0068_email_event_uncorr_ses_msg_idx``; safe to re-run via ``IF NOT EXISTS``.
"""

from django.db import migrations

INDEX_NAME = "email_evt_uncorr_created_id_idx"
INDEX_SQL = (
    f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} "
    "ON email_events (created_at, id) "
    "WHERE campaign_recipient_id IS NULL "
    "AND transactional_message_id IS NULL "
    "AND provider_event_id <> ''"
)
DROP_SQL = f"DROP INDEX IF EXISTS {INDEX_NAME}"


def create_index(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
            WHERE c.relname = %s AND NOT i.indisvalid
            """,
            [INDEX_NAME],
        )
        if cursor.fetchone():
            cursor.execute(f"DROP INDEX IF EXISTS {INDEX_NAME}")
        cursor.execute(INDEX_SQL)
        cursor.execute("ANALYZE email_events")


def drop_index(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(DROP_SQL)


class Migration(migrations.Migration):
    dependencies = [
        ("mailing", "0068_email_event_uncorr_ses_msg_idx"),
    ]

    operations = [
        migrations.RunPython(create_index, drop_index, elidable=False),
    ]
