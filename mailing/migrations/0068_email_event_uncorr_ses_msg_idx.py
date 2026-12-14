"""Index the uncorrelated SES-event lookup (campaign 558: 30-40 s per query).

The webhook reconciler scans ``email_events`` for
``campaign_recipient_id IS NULL AND transactional_message_id IS NULL AND
metadata->>'ses_message_id' IN (...)`` over ~6.2M rows / 8.5 GB with no
index.

Not CONCURRENTLY: containers start together and run migrate_before_start,
which serializes them on a session advisory lock. CREATE INDEX CONCURRENTLY
waits for every open transaction — including a sibling container's
transaction blocked on that advisory lock — which deadlocks. CI run
49283500386 hit exactly this: process 83 ran CONCURRENTLY while holding the
advisory lock and process 84 blocked on SELECT pg_advisory_lock, and
Postgres reported deadlock (advisory ExclusiveLock vs virtual-transaction
ShareLock). The startup gate now polls with pg_try_advisory_lock so waiters
never block in the database, and deadlocks are retried as busy locks, but
the index itself stays transactional like 0060: a plain build takes a SHARE
lock (event writes wait, they do not fail) and rolls back cleanly with the
migration transaction. Prefer running while NO campaign is SENDING on a
large table; safe to re-run via IF NOT EXISTS.
"""

from django.db import migrations

INDEX_NAME = "email_evt_uncorr_ses_msg_idx"
INDEX_SQL = (
    f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} "
    "ON email_events ((metadata->>'ses_message_id')) "
    "WHERE campaign_recipient_id IS NULL AND transactional_message_id IS NULL"
)
DROP_SQL = f"DROP INDEX IF EXISTS {INDEX_NAME}"


def create_index(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        # A failed earlier CONCURRENTLY build leaves an INVALID index behind;
        # drop it so IF NOT EXISTS does not keep the broken one.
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
        ("mailing", "0067_emailevent_created_id_idx"),
    ]

    operations = [
        migrations.RunPython(create_index, drop_index, elidable=False),
    ]
