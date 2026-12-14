"""Index the uncorrelated SES-event lookup (campaign 558: 30-40 s per query).

The webhook reconciler scans ``email_events`` for
``campaign_recipient_id IS NULL AND transactional_message_id IS NULL AND
metadata->>'ses_message_id' IN (...)`` over ~6.2M rows / 8.5 GB with no
index. A plain CREATE INDEX would take a SHARE lock blocking event writes
for minutes on the big table, so this builds CONCURRENTLY (no blocking
writes, safe to run beside a send).

PROD PROCEDURE (must precede the deploy that enables this index):
1. Fresh ``pg_dump -Fc`` of the prod database.
2. Copy the dump to S3 (versioned bucket, retain the key in the deploy log).
3. Verified test restore into a scratch database (pg_restore + row counts on
   email_events / campaign_recipients) before running this migration.
4. Run this migration alone while NO campaign is SENDING (it takes no blocking
   locks, but the deploy itself must still be zero-downtime and must not run
   mid-send).

NOT via migrate_before_start: containers serialize on a session advisory
lock, and CREATE INDEX CONCURRENTLY waits for every open transaction —
including a sibling container's lock wait — which deadlocks (see 0060).
Run ``manage.py migrate mailing 0068`` manually once, after the backup above.
Safe to re-run: IF NOT EXISTS / DROP IF EXISTS.
"""

from django.db import migrations

INDEX_NAME = "email_evt_uncorr_ses_msg_idx"
INDEX_SQL = (
    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX_NAME} "
    "ON email_events ((metadata->>'ses_message_id')) "
    "WHERE campaign_recipient_id IS NULL AND transactional_message_id IS NULL"
)
DROP_SQL = f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX_NAME}"


def create_index(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(INDEX_SQL)
        cursor.execute("ANALYZE email_events")


def drop_index(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(DROP_SQL)


class Migration(migrations.Migration):
    # CONCURRENTLY cannot run inside a transaction.
    atomic = False

    dependencies = [
        ("mailing", "0067_emailevent_created_id_idx"),
    ]

    operations = [
        migrations.RunPython(create_index, drop_index, elidable=False),
    ]
