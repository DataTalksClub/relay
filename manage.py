#!/usr/bin/env python
"""Django's command-line utility for administrative tasks."""

import os
import sys


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "relay.settings")
    if len(sys.argv) > 1 and sys.argv[1] in {"migrate", "migrate_before_start", "db_preflight"}:
        # Migration and ownership checks hold session-level advisory locks.
        os.environ.pop("RELAY_PGBOUNCER_HOST", None)
        os.environ.pop("RELAY_DB_POOL_MAX_SIZE", None)
    from django.core.management import execute_from_command_line

    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()
