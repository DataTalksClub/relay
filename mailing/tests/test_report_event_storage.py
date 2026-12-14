import json
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection

from mailing.management.commands import report_event_storage as report


@pytest.mark.django_db
def test_storage_catalog(django_assert_num_queries):
    if connection.vendor != "postgresql":
        with pytest.raises(CommandError, match="PostgreSQL"):
            call_command("report_event_storage")
        return
    with django_assert_num_queries(1):
        data = json.loads(call_command("report_event_storage"))
    assert data["total_bytes"] >= data["index_bytes"] > 0
    assert data["indexes"][0]["name"]
    assert "database_stats_reset" in data


def test_unknown_stats_remain_unknown():
    with patch.object(report, "connection", vendor="postgresql") as db:
        cursor = db.cursor.return_value.__enter__.return_value
        cursor.description = [("database_stats_reset",), ("indexes",), ("vacuum_age",)]
        cursor.fetchone.return_value = (None, '[{"scans": null}]', None)
        data = json.loads(call_command("report_event_storage"))
        assert data == {"indexes": [{"scans": None}], "database_stats_reset": None, "vacuum_age": None}
        cursor.fetchone.return_value = None
        with pytest.raises(CommandError, match="No visible"):
            call_command("report_event_storage")
        cursor.execute.side_effect = DatabaseError()
        with pytest.raises(CommandError, match="unavailable"):
            call_command("report_event_storage")
