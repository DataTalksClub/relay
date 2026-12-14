"""Start and probe the Coolify PgBouncer process using Relay's direct DSN."""

import os
import re
import sys
import tempfile
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict

PORT = 6432


def direct_connection_settings():
    settings = conninfo_to_dict(os.environ["DATABASE_URL"])
    if settings.keys() - {"host", "port", "dbname", "user", "password", "sslmode"}:
        raise ValueError("Unsupported direct database URL options for PgBouncer")
    for key in ("host", "dbname", "user"):
        if not re.fullmatch(r"[a-zA-Z0-9_.:-]+", settings.get(key, "")):
            raise ValueError(f"Invalid database {key} for PgBouncer")
    password = settings.get("password", "")
    if not password or any(ord(char) < 32 for char in password):
        raise ValueError("Invalid database password for PgBouncer")
    if settings.get("sslmode", "prefer") not in {"disable", "allow", "prefer", "require"}:
        raise ValueError("Unsupported database TLS mode for PgBouncer")
    return settings


def start(settings):
    web = int(os.environ["RELAY_PGBOUNCER_WEB_SERVERS"])
    workers = int(os.environ["RELAY_PGBOUNCER_WORKER_SERVERS"])
    clients = int(os.environ["RELAY_PGBOUNCER_MAX_CLIENTS"])
    lock_ms = int(os.environ.get("RELAY_WEB_DB_LOCK_TIMEOUT_MS", "2000"))
    statement_ms = int(os.environ.get("RELAY_WEB_DB_STATEMENT_TIMEOUT_MS", "15000"))
    if min(web, workers) <= 0 or clients < web + workers or min(lock_ms, statement_ms) < 0:
        raise ValueError("Invalid PgBouncer budgets or timeouts")

    # mkdtemp creates a private directory. Neither file is read by the app
    # containers, and the password never goes in the command line.
    config_dir = Path(tempfile.mkdtemp(prefix="relay-pgbouncer-"))
    userlist = config_dir / "users.txt"
    password = settings["password"].replace('"', '""')
    userlist.write_text(f'"{settings["user"]}" "{password}"\n')
    userlist.chmod(0o600)
    config_path = config_dir / "pgbouncer.ini"
    target = (
        f"host={settings['host']} port={int(settings.get('port', 5432))} "
        f"dbname={settings['dbname']} user={settings['user']} timezone=UTC"
    )
    config_path.write_text(f"""[databases]
relay_web = {target} pool_size={web} max_db_connections={web} connect_query='SET lock_timeout={lock_ms}; SET statement_timeout={statement_ms}'
relay_workers = {target} pool_size={workers} max_db_connections={workers}

[pgbouncer]
listen_addr = *
listen_port = {PORT}
unix_socket_dir =
auth_type = scram-sha-256
auth_file = {userlist}
stats_users = {settings['user']}
pool_mode = transaction
max_prepared_statements = 0
max_client_conn = {clients}
reserve_pool_size = 0
server_tls_sslmode = {settings.get('sslmode', 'prefer')}
server_idle_timeout = 60
server_connect_timeout = 5
server_login_retry = 3
query_wait_timeout = 20
log_connections = 0
log_disconnections = 0
""")
    os.execv("/usr/local/bin/pgbouncer", ["pgbouncer", str(config_path)])


def check(settings):
    address = {
        "host": "127.0.0.1",
        "port": PORT,
        "user": settings["user"],
        "password": settings["password"],
        "sslmode": "disable",
        "connect_timeout": 3,
    }
    for alias in ("relay_web", "relay_workers"):
        with psycopg.connect(**address, dbname=alias, autocommit=True) as db:
            database, role = db.execute("SELECT current_database(), current_user").fetchone()
            if (database, role) != (settings["dbname"], settings["user"]):
                raise ValueError("Unexpected PgBouncer backend identity")


if __name__ == "__main__":
    try:
        {"start": start, "check": check}[sys.argv[1]](direct_connection_settings())
    except (KeyError, ValueError, OSError, psycopg.Error) as exc:
        # Some libpq configuration errors include parts of the input DSN.
        sys.exit(f"Relay PgBouncer {sys.argv[1]} failed ({type(exc).__name__})")
