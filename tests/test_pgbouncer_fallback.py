import pytest
from django.db.backends.postgresql import base

from relay.pooler_fallback.postgresql.base import DatabaseWrapper
from tests.test_runtime_settings import _run_settings

DIRECT = {"host": "db.internal", "port": 5432, "dbname": "relay", "sslmode": "prefer"}
POOLED = {"host": "pooler", "port": "6432", "dbname": "relay_web", "sslmode": "disable", "user": "relay"}


def _connect(monkeypatch, refused_hosts):
    attempts = []

    def connect(self, conn_params):
        attempts.append(conn_params)
        if conn_params["host"] in refused_hosts:
            raise base.Database.OperationalError("connection refused")
        return conn_params["host"]

    monkeypatch.setattr(base.DatabaseWrapper, "get_new_connection", connect)
    wrapper = DatabaseWrapper({"DIRECT_FALLBACK": DIRECT})
    return lambda: wrapper.get_new_connection(POOLED), attempts


def test_reachable_pooler_is_used(monkeypatch):
    connect, attempts = _connect(monkeypatch, refused_hosts=set())
    assert connect() == "pooler"
    assert attempts == [POOLED]


def test_unreachable_pooler_falls_back_to_the_direct_database(monkeypatch):
    connect, attempts = _connect(monkeypatch, refused_hosts={"pooler"})
    assert connect() == "db.internal"
    assert attempts[-1] == {**POOLED, **DIRECT}


def test_database_outage_still_raises(monkeypatch):
    connect, _ = _connect(monkeypatch, refused_hosts={"pooler", "db.internal"})
    with pytest.raises(base.Database.OperationalError):
        connect()


def test_only_the_web_pool_gets_a_direct_fallback():
    env = {
        "DATABASE_URL": "postgresql://relay:test@db.internal/relay",
        "RELAY_PGBOUNCER_HOST": "relay-pgbouncer-prod",
        "RELAY_WEB_DB_LOCK_TIMEOUT_MS": "2000",
        "RELAY_WEB_DB_STATEMENT_TIMEOUT_MS": "15000",
    }
    web = _run_settings(
        {**env, "RELAY_PGBOUNCER_DATABASE": "relay_web"},
        "from relay.settings import DATABASES; db = DATABASES['default']; "
        "assert db['ENGINE'] == 'relay.pooler_fallback.postgresql'; "
        "assert db['DIRECT_FALLBACK'] == {'host': 'db.internal', 'port': 5432, 'dbname': 'relay', "
        "'sslmode': 'prefer', 'options': '-c lock_timeout=2000 -c statement_timeout=15000'}",
    )
    assert web.returncode == 0, web.stderr
    worker = _run_settings(
        env,
        "from relay.settings import DATABASES; db = DATABASES['default']; "
        "assert db['ENGINE'] == 'django.db.backends.postgresql' and 'DIRECT_FALLBACK' not in db",
    )
    assert worker.returncode == 0, worker.stderr
