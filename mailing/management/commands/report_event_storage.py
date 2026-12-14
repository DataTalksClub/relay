"""Read only PostgreSQL catalog statistics for the Relay event relation."""

import json

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, connection

STORAGE_SQL = """
SELECT current_timestamp AS observed_at, d.stats_reset AS database_stats_reset,
       current_setting('track_counts') AS track_counts,
       pg_table_size(t.relid) AS table_bytes,
       pg_indexes_size(t.relid) AS index_bytes,
       pg_total_relation_size(t.relid) AS total_bytes,
       t.n_live_tup AS estimated_live, t.n_dead_tup AS estimated_dead,
       current_timestamp - greatest(t.last_vacuum, t.last_autovacuum) AS vacuum_age,
       current_timestamp - greatest(t.last_analyze, t.last_autoanalyze) AS analyze_age,
       (SELECT jsonb_agg(jsonb_build_object(
            'name', i.indexrelname, 'bytes', pg_relation_size(i.indexrelid),
            'scans', i.idx_scan, 'tuples_read', i.idx_tup_read
        ) ORDER BY i.indexrelname)
        FROM pg_stat_user_indexes i WHERE i.relid = t.relid) AS indexes
FROM pg_stat_user_tables t
LEFT JOIN pg_stat_database d ON d.datname = current_database()
WHERE t.relid = to_regclass('email_events')
"""


class Command(BaseCommand):
    help = "Print email_events size and usage estimates as JSON without scanning events."
    requires_system_checks = []

    def handle(self, *args, **options):
        if connection.vendor != "postgresql":
            raise CommandError("Event storage statistics require PostgreSQL.")
        try:
            with connection.cursor() as cursor:
                cursor.execute(STORAGE_SQL)
                row = cursor.fetchone()
                if row is None:
                    raise CommandError("No visible email_events catalog entry.")
                result = dict(zip((col[0] for col in cursor.description), row, strict=True))
        except DatabaseError as exc:
            raise CommandError("Event storage statistics unavailable.") from exc
        # Django can return jsonb as raw text outside the ORM.
        if isinstance(result["indexes"], str):
            result["indexes"] = json.loads(result["indexes"])
        return json.dumps(result, default=str, sort_keys=True)
