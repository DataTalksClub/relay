import logging
import os
import time

import psycopg
from django.core.management.base import BaseCommand, CommandError

from mailing.services.transactional_monitor import send_ops_smtp

logger = logging.getLogger(__name__)

RECIPIENTS = ("alexey@datatalks.club", "dev@dtcdev.click")
SOURCE = "alerts@dtcdev.click"
UTILIZATION_SQL = """
    SELECT sum(numbackends),
           current_setting('max_connections')::integer
    FROM pg_stat_database
    WHERE datname IS NOT NULL
"""
# numbackends is visible across databases to the app role. PostgreSQL includes
# database-associated background workers, so this signal is conservative.


def notify(used, limit, delivered):
    if used * 5 <= limit * 4:
        delivered.clear()
        return
    for recipient in RECIPIENTS:
        if recipient in delivered:
            continue
        try:
            send_ops_smtp(
                SOURCE, recipient, "connections above 80%",
                f"pg-relay reports {used} database backends against max_connections={limit}. "
                "Check PgBouncer and direct connections across both Relay databases.",
                subject_prefix="[OBS FIRING] Relay PostgreSQL",
            )
        except RuntimeError as exc:
            logger.error("relay_postgres_alert_delivery_failed error_type=%s", type(exc).__name__)
        else:
            delivered.add(recipient)
            logger.warning("relay_postgres_alert_sent used=%s max=%s recipient=%s", used, limit, recipient)


class Command(BaseCommand):
    help = "Alert ops on shared PostgreSQL connection utilization above 80%."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Read and report current utilization without mailing.")

    def handle(self, *args, **options):
        delivered = set()
        # A separate direct session keeps measuring when the pool is saturated.
        # Autocommit refreshes PostgreSQL's statistics snapshot on each sample.
        while True:
            try:
                with psycopg.connect(
                    os.environ["DATABASE_URL"], autocommit=True, connect_timeout=5,
                    options="-c statement_timeout=5000", prepare_threshold=None,
                ) as db:
                    while True:
                        used, limit = db.execute(UTILIZATION_SQL).fetchone()
                        if options["once"]:
                            self.stdout.write(f"postgres_database_backends={used} max_connections={limit}")
                            return
                        notify(used, limit, delivered)
                        time.sleep(15)
            except (KeyError, psycopg.Error) as exc:
                logger.error("relay_postgres_monitor_failed error_type=%s", type(exc).__name__)
                if options["once"]:
                    raise CommandError("Could not sample PostgreSQL connection utilization") from None
                time.sleep(15)
