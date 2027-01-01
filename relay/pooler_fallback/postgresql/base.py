"""PostgreSQL backend that connects directly while PgBouncer is unreachable.

A production release recreates the single PgBouncer container about a minute
before it is listening again, while the public web keeps serving.
"""

import logging

from django.db.backends.postgresql import base

logger = logging.getLogger(__name__)


class DatabaseWrapper(base.DatabaseWrapper):
    def get_new_connection(self, conn_params):
        try:
            return super().get_new_connection(conn_params)
        except base.Database.OperationalError:
            # CONN_MAX_AGE retires the direct connection, returning to the pooler.
            logger.warning("relay_pgbouncer_unreachable_using_direct_database")
            return super().get_new_connection({**conn_params, **self.settings_dict["DIRECT_FALLBACK"]})
