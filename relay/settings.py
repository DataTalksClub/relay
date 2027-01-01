import json
import os
import sys
import warnings
from pathlib import Path
from urllib.parse import urlsplit

import dj_database_url
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / ".env")


def csv_env(name, default="", *, allow_empty=False):
    values = [value.strip() for value in os.environ.get(name, default).split(",") if value.strip()]
    if values or allow_empty:
        return values
    return [value.strip() for value in default.split(",") if value.strip()]


def bool_env(name, *, default):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes"}


def float_env(name, *, default):
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return float(value)


def int_env(name, *, default):
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return int(value)


DEBUG = bool_env("DEBUG", default=False)
TESTING = "test" in sys.argv or "pytest" in sys.argv[0]

DEV_FALLBACK_SECRET_KEY = "django-insecure-dev-only-do-not-use-in-production"
SECRET_KEY = os.environ.get("SECRET_KEY", "").strip()
if not SECRET_KEY:
    if TESTING:
        SECRET_KEY = DEV_FALLBACK_SECRET_KEY
    elif DEBUG:
        warnings.warn("SECRET_KEY is not set; using a development-only fallback.", RuntimeWarning, stacklevel=2)
        SECRET_KEY = DEV_FALLBACK_SECRET_KEY
    else:
        raise ImproperlyConfigured("SECRET_KEY must be set when DEBUG=False.")

ALLOWED_HOSTS = csv_env("ALLOWED_HOSTS", "localhost,127.0.0.1,testserver")
CSRF_TRUSTED_ORIGINS = csv_env("CSRF_TRUSTED_ORIGINS", "", allow_empty=True)
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
CSRF_FAILURE_VIEW = "relay.csrf.csrf_failure"
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
# Shared Cognito login, the only way into /admin/ and the operator UI on a
# deployed host. These describe one deployment: which user pool it trusts and
# which hostname that pool sends the operator back to. They used to fall back
# to the sandbox host and pool whenever DEBUG was off, which meant any other
# hostname sent operators to the sandbox callback and login failed there
# without anything in the app noticing. A deployed host now has to say who it
# is; DEBUG=False with these unset stops the process instead of guessing.
AUTH_BASE_URL = os.environ.get("AUTH_BASE_URL", "").rstrip("/")
AUTH_CLIENT_ID = os.environ.get("AUTH_CLIENT_ID", "")
AUTH_CALLBACK_URL = os.environ.get("AUTH_CALLBACK_URL", "")
AUTH_LOGOUT_URL = os.environ.get("AUTH_LOGOUT_URL", "")
AUTH_ISSUER = os.environ.get("AUTH_ISSUER", "").rstrip("/")
AUTH_JWKS_URL = os.environ.get("AUTH_JWKS_URL", f"{AUTH_ISSUER}/.well-known/jwks.json" if AUTH_ISSUER else "")
# The restricted deployment runner supplies only database settings and SECRET_KEY.
# This command checks DB ownership and migrations without serving HTTP.
_database_preflight = Path(sys.argv[0]).name == "manage.py" and sys.argv[1:2] == ["db_preflight"]
if not DEBUG and not TESTING and not _database_preflight:
    _missing_auth = sorted(
        name
        for name, value in (
            ("AUTH_BASE_URL", AUTH_BASE_URL),
            ("AUTH_CLIENT_ID", AUTH_CLIENT_ID),
            ("AUTH_CALLBACK_URL", AUTH_CALLBACK_URL),
            ("AUTH_ISSUER", AUTH_ISSUER),
        )
        if not value
    )
    if _missing_auth:
        raise ImproperlyConfigured(
            "Shared login is the only way into Relay's admin and operator UI, so these must be set "
            f"when DEBUG=False: {', '.join(_missing_auth)}. AUTH_CALLBACK_URL must point at this "
            "deployment's own hostname."
        )

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django_tasks",
    # Before django_tasks_db: relay's db_worker command overrides upstream's
    # with database self-healing (relay/management/commands/db_worker.py).
    "relay",
    "django_tasks_db",
    "taskdeck",
    "mailing",
    "jobs",
]

# Background tasks. Application code depends only on `django.tasks`; the
# backend below is a configuration choice, not an import anywhere in `mailing`.
TASKS = {
    "default": {
        "BACKEND": os.environ.get("TASKS_BACKEND", "django_tasks_db.backend.DatabaseBackend"),
        # "transactional" = single sends + bulk-transactional fan-out, consumed
        # by the `worker` service, which never runs campaign batches;
        # "campaign" = campaign batches, consumed by exactly ONE
        # `campaign-worker` process (the SES rate limiter is per-process, so
        # replicas would multiply the send rate -- see worker-contracts.md).
        # "default" stays registered and is drained by the `worker` service
        # alongside "transactional": jobs.execute_job, campaign test sends
        # and process_email_event still enqueue there, and pre-split READY
        # rows are migrated off it by mailing 0049 (never deleted).
        # "provider-events" = SES webhook + inbound mail so
        # bounce/complaint never wait behind a send
        # fan-out (F1 / t1126u); "tracking" = recipient opens/clicks and
        # deferred unsubscribes, so the web never writes them inline and they
        # never wait behind an SES backlog. db_worker --queue-name selects the lane.
        "QUEUES": ["default", "transactional", "campaign", "provider-events", "tracking"],
    }
}

# Transactional retries include the initial attempt; delayed tasks do not
# occupy a worker while waiting. Queue age uses created_at, never updated_at.
RELAY_TRANSACTIONAL_MAX_ATTEMPTS = max(1, int(os.environ.get("RELAY_TRANSACTIONAL_MAX_ATTEMPTS", "5")))
RELAY_TRANSACTIONAL_RETRY_BASE_SECONDS = max(1, int(os.environ.get("RELAY_TRANSACTIONAL_RETRY_BASE_SECONDS", "60")))
RELAY_TRANSACTIONAL_RETRY_MAX_SECONDS = max(1, int(os.environ.get("RELAY_TRANSACTIONAL_RETRY_MAX_SECONDS", "900")))
RELAY_TRANSACTIONAL_QUEUED_ALERT_MINUTES = max(1, int(os.environ.get("RELAY_TRANSACTIONAL_QUEUED_ALERT_MINUTES", "15")))
RELAY_TRANSACTIONAL_ALERT_REPEAT_SECONDS = max(
    1, int(os.environ.get("RELAY_TRANSACTIONAL_ALERT_REPEAT_SECONDS", "300"))
)
# Provider-events tasks (SES webhook, inbound mail) retry transient DB errors
# (deadlock, serialization failure, refused/closed connection, DNS miss):
# first in-process, then as delayed tasks with bounded exponential backoff
# (30s, 60s, ... capped at 15 min; ~30 min in total) so a transient error never
# leaves an event permanently FAILED. Attempts include the first one.
RELAY_PROVIDER_EVENT_DB_RETRY_ATTEMPTS = max(1, int(os.environ.get("RELAY_PROVIDER_EVENT_DB_RETRY_ATTEMPTS", "4")))
RELAY_PROVIDER_EVENT_MAX_ATTEMPTS = max(1, int(os.environ.get("RELAY_PROVIDER_EVENT_MAX_ATTEMPTS", "7")))
# Synchronous unsubscribe waits at most this long for the recipient row lock
# before handing the (durable) write to the tracking worker.
RELAY_UNSUBSCRIBE_LOCK_TIMEOUT_MS = max(100, int(os.environ.get("RELAY_UNSUBSCRIBE_LOCK_TIMEOUT_MS", "2000")))
# Max concurrent /webhooks/ses requests per web process; the rest get an
# immediate 503 + Retry-After (SNS redelivers) so webhooks can never take every
# thread from /t/* and /unsubscribe. 0 disables the endpoint cap.
RELAY_SES_WEBHOOK_MAX_CONCURRENCY = max(0, int(os.environ.get("RELAY_SES_WEBHOOK_MAX_CONCURRENCY", "2")))
# Queue-age alerting (scheduler): oldest runnable READY task per queue.
# Stuck-task detection (WP5). A campaign batch task RUNNING with no heartbeat
# for the lease is failed loudly (FAILED, "stale task" error) and the campaign
# gets an alert. The worker beats every HEARTBEAT seconds, so the lease must be
# several beats long.
RELAY_TASK_HEARTBEAT_SECONDS = max(1, int(os.environ.get("RELAY_TASK_HEARTBEAT_SECONDS", "30")))
RELAY_TASK_LEASE_SECONDS = max(RELAY_TASK_HEARTBEAT_SECONDS * 3, int(os.environ.get("RELAY_TASK_LEASE_SECONDS", "300")))
# Re-enqueue the still-PENDING recipients of a stale batch. OFF until WP1
# (claim/send/finalize, SES call outside the transaction) is deployed: before
# it, PENDING can mean "accepted by SES but rolled back", so a re-enqueue could
# send a duplicate. Off = report only.
RELAY_STALE_BATCH_AUTO_REENQUEUE = bool_env("RELAY_STALE_BATCH_AUTO_REENQUEUE", default=False)

RELAY_QUEUE_AGE_ALERT_SECONDS = {
    "provider-events": int(os.environ.get("RELAY_QUEUE_AGE_ALERT_PROVIDER_EVENTS_SECONDS", "120")),
    "tracking": int(os.environ.get("RELAY_QUEUE_AGE_ALERT_TRACKING_SECONDS", "300")),
    # Transactional mail must flow in seconds even mid-blast; the campaign
    # lane intentionally has no age alert (a READY backlog is normal during
    # a send -- progress is tracked per-recipient, not per-task).
    "transactional": int(os.environ.get("RELAY_QUEUE_AGE_ALERT_TRANSACTIONAL_SECONDS", "300")),
}
RELAY_SES_SQS_LAG_DEPTH_THRESHOLD = max(1, int(os.environ.get("RELAY_SES_SQS_LAG_DEPTH_THRESHOLD", "5000")))
# Stale RUNNING telemetry (read-only) for provider/tracking lanes. A RUNNING
# row whose worker died (deploy, OOM, host loss) stays RUNNING forever in
# django_tasks_db; queue age only watches READY and task_leases only handles
# campaign batches. This probe only aggregates and logs: no alerts, no task
# mutation, no replay. STALE seconds marks a task suspicious; HISTORIC seconds
# separates long-dead incidents (e.g. Nov 9-16 rows) from fresh ones.
RELAY_STALE_RUNNING_TASK_SECONDS = max(60, int(os.environ.get("RELAY_STALE_RUNNING_TASK_SECONDS", "3600")))
RELAY_STALE_RUNNING_TASK_HISTORIC_SECONDS = max(
    RELAY_STALE_RUNNING_TASK_SECONDS,
    int(os.environ.get("RELAY_STALE_RUNNING_TASK_HISTORIC_SECONDS", "86400")),
)
RELAY_STALE_RUNNING_TASK_LOG_COOLDOWN_SECONDS = max(
    60, int(os.environ.get("RELAY_STALE_RUNNING_TASK_LOG_COOLDOWN_SECONDS", "900"))
)
RELAY_PROVIDER_EVENT_RETRY_BASE_SECONDS = max(1, int(os.environ.get("RELAY_PROVIDER_EVENT_RETRY_BASE_SECONDS", "30")))
RELAY_PROVIDER_EVENT_RETRY_MAX_SECONDS = max(1, int(os.environ.get("RELAY_PROVIDER_EVENT_RETRY_MAX_SECONDS", "900")))
# Campaign SES-throttling retries include the first attempt. A batch that hits
# retryable SES throttling does not fail: the remaining PENDING recipients of
# that batch are requeued as a new task with run_after backoff (base, doubling,
# capped), so a transient rate-limit never fails mail that was never attempted.
RELAY_CAMPAIGN_THROTTLE_MAX_ATTEMPTS = max(1, int(os.environ.get("RELAY_CAMPAIGN_THROTTLE_MAX_ATTEMPTS", "8")))
RELAY_CAMPAIGN_THROTTLE_BASE_SECONDS = max(1, int(os.environ.get("RELAY_CAMPAIGN_THROTTLE_BASE_SECONDS", "30")))
RELAY_CAMPAIGN_THROTTLE_MAX_SECONDS = max(1, int(os.environ.get("RELAY_CAMPAIGN_THROTTLE_MAX_SECONDS", "900")))
RELAY_TRANSACTIONAL_ALERT_WEBHOOK_URL = os.environ.get("RELAY_TRANSACTIONAL_ALERT_WEBHOOK_URL", "").strip()

# Identifies this project in the taskdeck status contract and in TaskRun rows.
TASKDECK_PROJECT = "relay"

# Bearer token the cross-project console presents to read the status
# contract. Empty disables the endpoint entirely (it 404s), so a host that
# has not been given a token cannot leak operational detail.
TASKDECK_STATUS_TOKEN = os.environ.get("TASKDECK_STATUS_TOKEN", "")

# Bearer token for GET /internal/transfer/export and POST /internal/transfer/load.
# Empty disables both routes (they 404). The document contains contacts and
# client secrets, so leave this unset except during a migration.
RELAY_TRANSFER_TOKEN = os.environ.get("RELAY_TRANSFER_TOKEN", "")

# Recurring sends that something outside this service triggers on a timer.
#
# Transactional reminders are scheduled by their caller, which decides who
# receives a reminder and when. Relay's campaign scheduler does not take over
# those caller-owned reminder schedules. What was missing is
# that a schedule which silently stops firing looked exactly like a quiet
# period. Declaring the expectation here lets the status contract report the
# last run against it, so a missed sweep is visible.
#
# `template_key` is how a run is recognised: the batch task records it in the
# run's message. `cron` and `max_age_s` are what the trigger is *expected* to
# do -- keep them in step with the EventBridge rules in
# aws-infra main/cmp/cmp_deadline_reminder.tf, which are the source of truth.
TASKDECK_SCHEDULES = [
    {
        "name": "deadline-reminders",
        "template_key": "deadline-reminder",
        "cron": "0 9 * * *",
        "max_age_s": 60 * 60 * 26,  # daily, with room for a late or slow run
    },
]

# Coolify already distinguishes the dev service through its allowed hosts.
RELAY_NOINDEX = "dev.relay.datatalks.club" in ALLOWED_HOSTS

MIDDLEWARE = [
    "mailing.middleware.development_noindex",
    "mailing.middleware.DatabaseOutageMiddleware",
    "mailing.middleware.DropContentLengthOnNoContent",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # Local convenience only: with DEBUG on, every request is pre-authenticated
    # as the seeded superuser instead of hitting the admin login. Deployed
    # environments run with DEBUG off and authenticate through relay.oidc.
    "relay.dev_auth.DevAutoLoginMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "mailing.operator_scope.OperatorRecordScopeMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

if TESTING:
    MIDDLEWARE.remove("whitenoise.middleware.WhiteNoiseMiddleware")

ROOT_URLCONF = "relay.urls"

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "relay-default",
        "TIMEOUT": 300,
        "OPTIONS": {"MAX_ENTRIES": 2000},
    }
}

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "mailing.context_processors.operator_client_context",
            ],
        },
    },
]

WSGI_APPLICATION = "relay.wsgi.application"

DATABASES = {
    "default": dj_database_url.config(
        default=os.environ.get("DATABASE_URL", f"sqlite:///{BASE_DIR / 'db.sqlite3'}"),
        conn_max_age=600,
        conn_health_checks=True,
    )
}

if DATABASES["default"]["ENGINE"].endswith("postgresql"):
    # Fail fast and detect dead peers instead of hanging on a stale socket.
    # On 2026-10-22/23 Coolify recreated Postgres with a new IP; long-lived
    # workers kept sockets to the old one. connect_timeout bounds a connect to
    # an address that no longer answers; TCP keepalives make the kernel notice
    # an idle connection whose peer vanished (30s idle + 3 x 10s probes), so the
    # next health check reconnects through fresh DNS. No IP is ever pinned.
    DATABASES["default"].setdefault("OPTIONS", {})
    DATABASES["default"]["OPTIONS"] = {
        "connect_timeout": int(os.environ.get("RELAY_DB_CONNECT_TIMEOUT_SECONDS", "5")),
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 3,
    } | DATABASES["default"]["OPTIONS"]
    _pgbouncer_host = os.environ.get("RELAY_PGBOUNCER_HOST")
    # Web processes only (set by gunicorn.conf.py): a request never waits more
    # than this on a row lock. It fails loudly instead of pinning a thread
    # until every worker is busy and the proxy serves 503 (2026-11-09).
    _web_timeout_options = " ".join(
        f"-c {name}={value}"
        for name, value in (
            ("lock_timeout", int(os.environ.get("RELAY_WEB_DB_LOCK_TIMEOUT_MS", "0") or 0)),
            ("statement_timeout", int(os.environ.get("RELAY_WEB_DB_STATEMENT_TIMEOUT_MS", "0") or 0)),
        )
        if value > 0
    )
    if _pgbouncer_host:
        # DATABASE_URL stays direct for the deployment preflight and startup gate.
        # The two pool aliases keep web statement/lock limits off worker sessions.
        _pool_alias = os.environ.get("RELAY_PGBOUNCER_DATABASE", "relay_workers")
        if _pool_alias == "relay_web":
            _direct = DATABASES["default"]
            _direct_fallback = {
                "host": _direct["HOST"],
                "port": _direct["PORT"] or 5432,
                "dbname": _direct["NAME"],
                "sslmode": _direct["OPTIONS"].get("sslmode", "prefer"),
            }
            if _web_timeout_options:
                _direct_fallback["options"] = _web_timeout_options
            DATABASES["default"]["ENGINE"] = "relay.pooler_fallback.postgresql"
            DATABASES["default"]["DIRECT_FALLBACK"] = _direct_fallback
        DATABASES["default"].update(
            HOST=_pgbouncer_host,
            PORT="6432",
            NAME=_pool_alias,
            CONN_MAX_AGE=60,
            DISABLE_SERVER_SIDE_CURSORS=True,
        )
        DATABASES["default"]["OPTIONS"].update(prepare_threshold=None, sslmode="disable")
    elif _web_timeout_options:
        DATABASES["default"]["OPTIONS"]["options"] = (
            DATABASES["default"]["OPTIONS"].get("options", "") + " " + _web_timeout_options
        ).strip()
    # Opt in only on campaign workers. All sender threads in one process share
    # this bound (including the main worker and task heartbeat connections).
    _pool_max = int(os.environ.get("RELAY_DB_POOL_MAX_SIZE", "0"))
    if _pool_max:
        if not 3 <= _pool_max <= 6:
            raise ValueError("RELAY_DB_POOL_MAX_SIZE must be between 3 and 6")
        DATABASES["default"]["CONN_MAX_AGE"] = 0
        DATABASES["default"]["OPTIONS"]["pool"] = {
            "min_size": 0,
            "max_size": _pool_max,
            "max_idle": 30,
            "timeout": 10,
        }

# Long-running loops touch this after every iteration that reached the
# database; worker_healthcheck fails when it goes stale (see mailing/db_retry.py).
RELAY_DB_HEARTBEAT_FILE = os.environ.get("RELAY_DB_HEARTBEAT_FILE", "/tmp/relay-db-heartbeat")

if DATABASES["default"]["ENGINE"].endswith("sqlite3"):
    # On a single host this database has many writers: two gunicorn workers,
    # the task worker, and five queue workers. SQLite's default is to fail
    # immediately when another connection holds the write lock, which surfaces
    # as "database is locked" on a bulk send rather than as a wait.
    #
    # WAL lets readers continue while one writer works, `timeout` makes a
    # blocked writer wait instead of raising, and IMMEDIATE takes the write
    # lock when a write transaction opens rather than upgrading mid-way --
    # the upgrade is what turns two concurrent transactions into an error
    # neither can retry.
    #
    # None of this makes SQLite a good fit for this many writers. It buys room
    # until the move to Postgres; see docs/managed-database-migration.md.
    DATABASES["default"].setdefault("OPTIONS", {})
    DATABASES["default"]["OPTIONS"] |= {
        "timeout": 30,
        "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;",
        "transaction_mode": "IMMEDIATE",
    }

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Where the stock auth views send an already-authenticated visitor (e.g. after
# logging out locally, the admin login page bounces here). The OIDC flow keeps
# its own explicit return_to handling and never reads this.
LOGIN_REDIRECT_URL = "/"

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
if TESTING:
    STORAGES["staticfiles"] = {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

EMAIL_BACKEND = os.environ.get("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "newsletter@example.com")

AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")
AWS_SES_REGION = os.environ.get("AWS_SES_REGION", AWS_REGION)
# boto3 client transport: seconds per attempt, total attempts incl. the first (standard retry mode).
AWS_CONNECT_TIMEOUT = int_env("RELAY_AWS_CONNECT_TIMEOUT", default=5)
AWS_READ_TIMEOUT = int_env("RELAY_AWS_READ_TIMEOUT", default=5)
AWS_MAX_ATTEMPTS = int_env("RELAY_AWS_MAX_ATTEMPTS", default=3)
# SES send calls are not idempotent: keep them at one attempt (see mailing.aws._ses_config).
AWS_SES_SEND_MAX_ATTEMPTS = int_env("RELAY_AWS_SES_SEND_MAX_ATTEMPTS", default=1)
AWS_ENDPOINT_URL = os.environ.get("AWS_ENDPOINT_URL", "")
DMARC_READER_ROLE_ARN = os.environ.get("DMARC_READER_ROLE_ARN", "")
# Raw email_events older than RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS move to S3
# Parquet (scheduler-owned, daily). Summary tables in Postgres
# (ContactMonthlyEngagement, ContactEngagementSummary, CampaignLinkStat) keep
# stats, list-health and suppression working; S3 is the full-fidelity archive.
# The scheduler never deletes without an explicit opt-in: the archive only
# runs when this is true in the serving environment. Ship default-off; the
# coordinator enables it after reviewing a prod dry-run.
RELAY_EVENT_ARCHIVE_ENABLED = bool_env("RELAY_EVENT_ARCHIVE_ENABLED", default=False)
RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS = int_env("RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS", default=31)
RELAY_EVENT_ARCHIVE_S3_BUCKET = os.environ.get("RELAY_EVENT_ARCHIVE_S3_BUCKET", "aishippinglabs.com-ses-emails")
RELAY_EVENT_ARCHIVE_S3_PREFIX = os.environ.get("RELAY_EVENT_ARCHIVE_S3_PREFIX", "relay-event-archive/")
# Optional scoped role for archive S3 writes (DMARC pattern); empty means the
# runtime default chain (the scheduler's static keys on Contabo).
RELAY_EVENT_ARCHIVE_ROLE_ARN = os.environ.get("RELAY_EVENT_ARCHIVE_ROLE_ARN", "")
RELAY_EVENT_ARCHIVE_BATCH_ROWS = int_env("RELAY_EVENT_ARCHIVE_BATCH_ROWS", default=50000)
RELAY_EVENT_ARCHIVE_MAX_ROWS_PER_RUN = int_env("RELAY_EVENT_ARCHIVE_MAX_ROWS_PER_RUN", default=500000)
# Daily engagement rollup (feeds the summary tables) processes at most this
# many unrolled days per scheduler pass; the archive only deletes rolled days.
RELAY_ENGAGEMENT_ROLLUP_DAYS_PER_RUN = int_env("RELAY_ENGAGEMENT_ROLLUP_DAYS_PER_RUN", default=7)
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
try:
    _public_hostname = (urlsplit(PUBLIC_BASE_URL).hostname or "").lower().rstrip(".")
except ValueError as exc:
    raise ImproperlyConfigured("PUBLIC_BASE_URL must be a valid URL.") from exc
if DEBUG and _public_hostname in {"relay.datatalks.club", "origin.relay.datatalks.club"}:
    raise ImproperlyConfigured("DEBUG must be disabled when PUBLIC_BASE_URL targets Relay production.")
API_DOCS_BASE_URL = os.environ.get("RELAY_API_DOCS_BASE_URL", PUBLIC_BASE_URL).rstrip("/")
# Public base URL of the client site page that receives double opt-in confirm
# links. Relay appends `?token=...`; the token never carries a raw email.
SUBSCRIPTION_CONFIRM_BASE_URL = (
    os.environ.get("SUBSCRIPTION_CONFIRM_BASE_URL", "").strip().rstrip("/") or PUBLIC_BASE_URL
)
# Where "Block this sender" links in forwarded mail point. Empty means the
# console host from AUTH_CALLBACK_URL, which serves every Relay path.
INBOUND_BLOCK_LINK_BASE_URL = os.environ.get("INBOUND_BLOCK_LINK_BASE_URL", "").strip().rstrip("/")
# Static sites call these lists without a client API key. The value is parsed
# by mailing.services.public_lists. Empty disables the public routes' lists.
# Unset env falls back to the datatalks.club newsletter form (slugs only, no
# secrets); setting the variable replaces the default.
DEFAULT_PUBLIC_LISTS = (
    "dtc-newsletter org=datatalksclub client=dtc-newsletter audience=dtc "
    "category=newsletter template=newsletter-welcome optin=single"
)
RELAY_PUBLIC_LISTS = os.environ.get("RELAY_PUBLIC_LISTS", "").strip() or DEFAULT_PUBLIC_LISTS
RELAY_PUBLIC_SUBSCRIBE_ORIGINS = frozenset(
    csv_env("RELAY_PUBLIC_SUBSCRIBE_ORIGINS", "https://datatalks.club,https://www.datatalks.club", allow_empty=True)
)
RELAY_PUBLIC_SUBSCRIBE_EMAIL_LIMIT = int(os.environ.get("RELAY_PUBLIC_SUBSCRIBE_EMAIL_LIMIT", "3"))
RELAY_PUBLIC_SUBSCRIBE_EMAIL_WINDOW_SECONDS = int(os.environ.get("RELAY_PUBLIC_SUBSCRIBE_EMAIL_WINDOW_SECONDS", "3600"))
# Single-opt-in public lists also limit signups per client IP. The IP is the
# Nth entry from the right of X-Forwarded-For (N = trusted proxy hops). Prod is
# client -> CloudFront -> ALB -> app: the ALB appends the CloudFront edge, so
# the client is 2nd from the right.
RELAY_PUBLIC_SUBSCRIBE_IP_LIMIT = int(os.environ.get("RELAY_PUBLIC_SUBSCRIBE_IP_LIMIT", "10"))
RELAY_PUBLIC_SUBSCRIBE_IP_WINDOW_SECONDS = int(os.environ.get("RELAY_PUBLIC_SUBSCRIBE_IP_WINDOW_SECONDS", "3600"))
RELAY_PUBLIC_SUBSCRIBE_TRUSTED_PROXY_HOPS = int(os.environ.get("RELAY_PUBLIC_SUBSCRIBE_TRUSTED_PROXY_HOPS", "2"))
# Trusted proxy hops for client_ip() on tracking opens/clicks. Prod is
# client -> CloudFront -> Coolify Traefik -> gunicorn (2 hops).
RELAY_TRUSTED_PROXY_HOPS = int(
    os.environ.get("RELAY_TRUSTED_PROXY_HOPS", str(RELAY_PUBLIC_SUBSCRIBE_TRUSTED_PROXY_HOPS))
)
# Only enable if Cloudflare is confirmed in front of Relay and Traefik trusts
# only Cloudflare edges. Prod currently uses CloudFront (not Cloudflare).
RELAY_TRUST_CLOUDFLARE_HEADERS = bool_env("RELAY_TRUST_CLOUDFLARE_HEADERS", default=False)
# Offline MaxMind-format MMDB path for IP -> (country, city) resolution.
RELAY_GEOIP_DB_PATH = os.environ.get("RELAY_GEOIP_DB_PATH", "/app/geoip/dbip-city-lite.mmdb").strip()

# Lead capture pages for talks/workshops (mailing.lead_capture_views). Events
# are database rows (Django admin or `manage.py lead_event`); these settings
# only say where signups land and which host the links in emails/QR codes use.
# materials.dtcdev.click is a CloudFront distribution whose origin is
# relay.datatalks.club with origin path /m (see docs/lead-capture.md).
RELAY_LEADS_BASE_URL = os.environ.get("RELAY_LEADS_BASE_URL", "https://materials.dtcdev.click").strip().rstrip("/")
RELAY_LEADS_ORG = os.environ.get("RELAY_LEADS_ORG", "datatalksclub").strip()
RELAY_LEADS_CLIENT = os.environ.get("RELAY_LEADS_CLIENT", "talk-leads").strip()
RELAY_LEADS_AUDIENCE = os.environ.get("RELAY_LEADS_AUDIENCE", "talk-leads").strip()
RELAY_LEADS_CONFIRM_TEMPLATE = os.environ.get("RELAY_LEADS_CONFIRM_TEMPLATE", "lead-confirm").strip()
# A second submit inside this window sends nothing new ("check your inbox").
RELAY_LEADS_RESEND_SECONDS = int(os.environ.get("RELAY_LEADS_RESEND_SECONDS", "600"))
RELAY_LEADS_EMAIL_LIMIT = int(os.environ.get("RELAY_LEADS_EMAIL_LIMIT", "3"))
RELAY_LEADS_EMAIL_WINDOW_SECONDS = int(os.environ.get("RELAY_LEADS_EMAIL_WINDOW_SECONDS", "3600"))
# A talk room shares one NAT address, so the per-IP limit is generous.
RELAY_LEADS_IP_LIMIT = int(os.environ.get("RELAY_LEADS_IP_LIMIT", "120"))
RELAY_LEADS_IP_WINDOW_SECONDS = int(os.environ.get("RELAY_LEADS_IP_WINDOW_SECONDS", "3600"))
RELAY_LEADS_TOKEN_MAX_AGE_SECONDS = int(os.environ.get("RELAY_LEADS_TOKEN_MAX_AGE_SECONDS", str(365 * 24 * 3600)))
RELAY_LEADS_MAX_MATERIAL_BYTES = int(os.environ.get("RELAY_LEADS_MAX_MATERIAL_BYTES", str(25 * 1024 * 1024)))
AWS_SES_CONFIGURATION_SET = os.environ.get("AWS_SES_CONFIGURATION_SET", "")
# domain role=<arn> region=<region> configuration_set=<name>, separated by ';'
# or newlines. Domains absent from this list use email.send and the values above.
RELAY_SES_DOMAIN_ROUTES = os.environ.get("RELAY_SES_DOMAIN_ROUTES", "")
RELAY_SES_QUOTA_REGIONS = csv_env("RELAY_SES_QUOTA_REGIONS", "eu-west-1,us-east-1", allow_empty=True)
# Duplicate-send guard (mailing/services/send_dedupe.py). Identical rendered content
# (subject+bodies, per-recipient tokens removed) to the same client+address is blocked
# inside the window. Campaign mail: 30 days. Transactional: 15 minutes by default, per
# template override EmailTemplate.dedupe_window_seconds (0 = repeats always allowed).
DEDUPE_ENABLED = bool_env("RELAY_DEDUPE_ENABLED", default=True)
DEDUPE_CAMPAIGN_WINDOW_SECONDS = int_env("RELAY_DEDUPE_CAMPAIGN_WINDOW_SECONDS", default=30 * 86400)
DEDUPE_TRANSACTIONAL_WINDOW_SECONDS = int_env("RELAY_DEDUPE_TRANSACTIONAL_WINDOW_SECONDS", default=900)
# Fingerprint rows older than this are purged (purge_send_fingerprints); must exceed the windows.
DEDUPE_RETENTION_DAYS = int_env("RELAY_DEDUPE_RETENTION_DAYS", default=90)

# Global account-wide SES token bucket (mailing/ses_rate_limiter.py): every SES
# send path acquires a permit here, so K sender processes share one budget.
# Single speed knob: RELAY_CAMPAIGN_SEND_RATE_PER_SECOND (default 240/s, below
# the SES MaxSendRate of 250/s). It drives both the limiter budget and the
# per-worker sender concurrency (see CAMPAIGN_SEND_CONCURRENCY below), so one
# Relay setting controls the whole send speed. Legacy per-lane caps
# (RELAY_SES_MAX_SEND_RATE) are retired and ignored; a stale value only warns.
CAMPAIGN_SEND_RATE_PER_SECOND = float_env("RELAY_CAMPAIGN_SEND_RATE_PER_SECOND", default=240.0)
SES_ACCOUNT_MAX_SEND_RATE_PER_SECOND = float_env(
    "RELAY_SES_ACCOUNT_MAX_SEND_RATE",
    default=CAMPAIGN_SEND_RATE_PER_SECOND,
)
if os.environ.get("RELAY_SES_MAX_SEND_RATE", "").strip():
    warnings.warn(
        "RELAY_SES_MAX_SEND_RATE is retired and ignored; set "
        "RELAY_CAMPAIGN_SEND_RATE_PER_SECOND (or RELAY_SES_ACCOUNT_MAX_SEND_RATE).",
        RuntimeWarning,
        stacklevel=2,
    )
# Burst headroom in messages; 0 means rate/5 (never more than a second of sends).
SES_LIMITER_BURST_MESSAGES = float_env("RELAY_SES_LIMITER_BURST_MESSAGES", default=0.0)
# Sends of kind="transactional" may overdraw the bucket by this many messages,
# so a saturating campaign cannot starve transactional mail for longer than ~1 s.
SES_TRANSACTIONAL_RESERVE_PER_SECOND = float_env("RELAY_SES_TRANSACTIONAL_RESERVE_PER_SECOND", default=10.0)
# Fail-closed: a permit wait longer than this raises instead of sending.
SES_LIMITER_WAIT_TIMEOUT_SECONDS = float_env("RELAY_SES_LIMITER_WAIT_TIMEOUT_SECONDS", default=30.0)
SES_LIMITER_POLL_INTERVAL_SECONDS = float_env("RELAY_SES_LIMITER_POLL_INTERVAL_SECONDS", default=0.05)
# Throttling feedback (AIMD): on a Throttling response the shared rate is
# multiplied by 0.8 for 60 s, then recovers linearly to the base rate over 60 s.
SES_LIMITER_THROTTLE_FACTOR = float_env("RELAY_SES_LIMITER_THROTTLE_FACTOR", default=0.8)
SES_LIMITER_THROTTLE_PENALTY_SECONDS = float_env("RELAY_SES_LIMITER_THROTTLE_PENALTY_SECONDS", default=60.0)
SES_LIMITER_THROTTLE_RECOVERY_SECONDS = float_env("RELAY_SES_LIMITER_THROTTLE_RECOVERY_SECONDS", default=60.0)
SES_LIMITER_MIN_RATE_PER_SECOND = float_env("RELAY_SES_LIMITER_MIN_RATE_PER_SECOND", default=1.0)
# Best-effort clamp of the budget to the SES MaxSendRate (cached 5 min).
# Disabled automatically under test runners (settings.TESTING).
SES_LIMITER_DISCOVER_SES_QUOTA = bool_env("RELAY_SES_LIMITER_DISCOVER_SES_QUOTA", default=True)
# The legacy RELAY_SES_MAX_SEND_RATE env is retired: the global account bucket
# above (RELAY_SES_ACCOUNT_MAX_SEND_RATE) is the only enforcing limiter.
# (Removed 2026-12-07; it was already unread by every send path.)
# 100-message batches spent ~15% of their time in fixed per-batch overhead (thread +
# DB connection setup, last SES call tail); 500 reaches the limiter rate.
CAMPAIGN_EMAIL_BATCH_SIZE = int_env("RELAY_CAMPAIGN_EMAIL_BATCH_SIZE", default=500)
# Smaller campaigns are split into at least this many batch tasks (each no smaller
# than CAMPAIGN_MIN_BATCH_SIZE) so every campaign-worker replica sends: 2 per worker
# for the 8 prod replicas. Campaign 321 (1,416 recipients) ran as 3 tasks at 500.
CAMPAIGN_MIN_BATCH_TASKS = int_env("RELAY_CAMPAIGN_MIN_BATCH_TASKS", default=16)
CAMPAIGN_MIN_BATCH_SIZE = int_env("RELAY_CAMPAIGN_MIN_BATCH_SIZE", default=50)
# Send-now campaigns with more candidate contacts than this are queued by the
# scheduler instead of inside the web request (statement/CLI timeouts).
CAMPAIGN_SYNC_QUEUE_MAX_RECIPIENTS = int_env("RELAY_CAMPAIGN_SYNC_QUEUE_MAX_RECIPIENTS", default=10000)
# SES calls in flight per batch worker. The default derives from the single
# speed knob above so one setting controls both the limiter budget and the
# sender concurrency (8 prod workers share the budget; one thread sustains
# ~1/s at ~1 s per SES call worst case, so the default is at least rate/8).
# An explicit RELAY_CAMPAIGN_SEND_CONCURRENCY always wins (tests serialize
# with 1; an operator may raise it); prod deploy files deliberately do not
# set it, so the knob drives. The retired RELAY_SES_MAX_SEND_RATE stays
# ignored. Measured (fake SES, 240 ms/call,
# limiter off, pool 6): 16 threads x chunk 5 -> ~56/s per process,
# 22 x chunk 20 -> ~79/s, 24 x chunk 20 -> ~81/s, 32 x chunk 20 -> ~107/s.
# SendBulkEmail was rejected: every message is personalized MIME (per-recipient
# tracking tokens, merge vars, List-Unsubscribe headers), so a bulk call would
# still render per recipient while forcing a rewrite of per-recipient error
# classification and duplicate guards. Raising concurrency keeps identical
# delivery semantics. Prod runs 8 campaign workers x ~28 (~224 in flight),
# which covered the previous 220/s account budget at ~500 ms per SES call (Weekly #306
# load proofs 358/359 held ~130/s at 8x25/pool 3; pool queueing and claim
# commits were the remaining per-email cost).
_CAMPAIGN_SEND_CONCURRENCY_ENV = int_env("RELAY_CAMPAIGN_SEND_CONCURRENCY", default=0)
# 8 prod campaign workers share the budget; one thread sustains ~1/s at ~1 s
# per SES call worst case, so need at least rate/8 threads each (min 16, max 64).
_CAMPAIGN_CONCURRENCY_FOR_RATE = max(16, min(64, -(-int(CAMPAIGN_SEND_RATE_PER_SECOND) // 8)))
CAMPAIGN_SEND_CONCURRENCY = (
    _CAMPAIGN_SEND_CONCURRENCY_ENV if _CAMPAIGN_SEND_CONCURRENCY_ENV else _CAMPAIGN_CONCURRENCY_FOR_RATE
)
# Claim-send-finalize (mailing.services.campaign_sender): rows claimed per UPDATE, how long a
# SENDING claim may live before it becomes UNKNOWN, and how long a SIGTERM drain waits for
# in-flight SES calls (keep below the Docker stop timeout). Chunk 100 claims a
# 500-recipient batch in 5 transactions instead of 10: fewer claim commits,
# less lock_sql_ms per email at the same duplicate-protection granularity
# (Weekly #306: p50 lock_sql_ms ~950 ms at chunk 5, ~140 ms at chunk 20, ~85-218 ms
# at chunk 50 under 8x25 contention; the remaining cost is pool queueing and the hot bucket row).
CAMPAIGN_CLAIM_CHUNK = int_env("RELAY_CAMPAIGN_CLAIM_CHUNK", default=100)
CAMPAIGN_SEND_LEASE_SECONDS = int_env("RELAY_CAMPAIGN_SEND_LEASE_SECONDS", default=600)
CAMPAIGN_SEND_DRAIN_SECONDS = int_env("RELAY_CAMPAIGN_SEND_DRAIN_SECONDS", default=25)
# MIME build once per batch (mailing.mime_template) with per-recipient byte
# substitution. Set to 0 to use the per-message MIME builder instead.
RELAY_MIME_TEMPLATE_ENABLED = bool_env("RELAY_MIME_TEMPLATE_ENABLED", default=True)
SQS_TRANSACTIONAL_EMAIL_QUEUE_URL = os.environ.get("SQS_TRANSACTIONAL_EMAIL_QUEUE_URL", "")
SQS_CAMPAIGN_EMAIL_QUEUE_URL = os.environ.get("SQS_CAMPAIGN_EMAIL_QUEUE_URL", "")
SQS_EMAIL_EVENTS_QUEUE_URL = os.environ.get("SQS_EMAIL_EVENTS_QUEUE_URL", "")
SQS_SES_WEBHOOKS_QUEUE_URL = os.environ.get("SQS_SES_WEBHOOKS_QUEUE_URL", "")
SQS_AISL_SES_WEBHOOKS_QUEUE_URL = os.environ.get("SQS_AISL_SES_WEBHOOKS_QUEUE_URL", "")
AISL_SES_FORWARD_ENABLED = bool_env("AISL_SES_FORWARD_ENABLED", default=False)
AISL_SES_WEBHOOK_URL = os.environ.get("AISL_SES_WEBHOOK_URL", "https://aishippinglabs.com/api/ses-events")
AISL_SES_WEBHOOK_SECRET_ARN = os.environ.get("AISL_SES_WEBHOOK_SECRET_ARN", "")
AISL_SES_TOPIC_ARNS = tuple(
    filter(None, (value.strip() for value in os.environ.get("AISL_SES_TOPIC_ARNS", "").split(",")))
)

# Only transport IDs and acknowledgement status are logged by this adapter.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {"class": "logging.StreamHandler"},
        "aisl_ses_console": {"class": "logging.StreamHandler"},
    },
    "loggers": {
        "mailing": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": True,
        },
        "mailing.services.aisl_ses_forwarder": {
            "handlers": ["aisl_ses_console"],
            "level": "INFO",
            "propagate": False,
        },
    },
}
SQS_INBOUND_EMAIL_QUEUE_URL = os.environ.get("SQS_INBOUND_EMAIL_QUEUE_URL", "")
SQS_SANDBOX_SES_WEBHOOKS_QUEUE_URL = os.environ.get(
    "SQS_SANDBOX_SES_WEBHOOKS_QUEUE_URL",
    "https://sqs.eu-west-1.amazonaws.com/817685572750/relay-sandbox-ses-webhooks",
)
SQS_SANDBOX_INBOUND_EMAIL_QUEUE_URL = os.environ.get("SQS_SANDBOX_INBOUND_EMAIL_QUEUE_URL", "")
INBOUND_EMAIL_EVENTS_TOPIC_ARN = os.environ.get("INBOUND_EMAIL_EVENTS_TOPIC_ARN", "")
# INBOUND_EMAIL_IDEMPOTENCY_TABLE is deliberately not read any more. Idempotency
# is a unique constraint on inbound_messages.message_id, inside the transaction
# that was already happening, so it needs no table and cannot half-succeed. The
# env var is left set in deployed environments until nobody reads it.
INBOUND_EMAIL_ARTIFACT_PREFIX = os.environ.get("INBOUND_EMAIL_ARTIFACT_PREFIX", "processed/")
INBOUND_EMAIL_ROUTES = {
    address.strip().lower(): route.strip()
    for address, separator, route in (
        item.partition("=") for item in os.environ.get("INBOUND_EMAIL_ROUTES", "").split(",") if item.strip()
    )
    if separator and address.strip() and route.strip()
}
WORKER_STATUS_SYSTEMD_ENABLED = bool_env("RELAY_WORKER_STATUS_SYSTEMD_ENABLED", default=not TESTING)
WORKER_STATUS_SYSTEMD_TIMEOUT_SECONDS = float_env("RELAY_WORKER_STATUS_SYSTEMD_TIMEOUT_SECONDS", default=1.5)
RELAY_WEBHOOK_TIMEOUT_SECONDS = float_env("RELAY_WEBHOOK_TIMEOUT_SECONDS", default=30.0)
RELAY_WEBHOOK_MAX_TIMEOUT_SECONDS = float_env("RELAY_WEBHOOK_MAX_TIMEOUT_SECONDS", default=60.0)
RELAY_JOB_MAX_ATTEMPTS = int(os.environ.get("RELAY_JOB_MAX_ATTEMPTS", "5"))
RELAY_JOB_RETRY_BASE_SECONDS = float_env("RELAY_JOB_RETRY_BASE_SECONDS", default=5.0)
RELAY_WEBHOOK_MAX_LEASE_SECONDS = float_env("RELAY_WEBHOOK_MAX_LEASE_SECONDS", default=3600.0)
RELAY_WEBHOOK_MAX_INFLIGHT_PER_CLIENT = int(os.environ.get("RELAY_WEBHOOK_MAX_INFLIGHT_PER_CLIENT", "4"))
RELAY_WEBHOOK_RATE_LIMIT_PER_MINUTE = int(os.environ.get("RELAY_WEBHOOK_RATE_LIMIT_PER_MINUTE", "60"))
try:
    RELAY_TASK_ROLE_ARNS = json.loads(os.environ.get("RELAY_TASK_ROLE_ARNS", "{}"))
except json.JSONDecodeError as exc:
    raise ImproperlyConfigured("RELAY_TASK_ROLE_ARNS must be a JSON object.") from exc
if not isinstance(RELAY_TASK_ROLE_ARNS, dict):
    raise ImproperlyConfigured("RELAY_TASK_ROLE_ARNS must be a JSON object.")
RELAY_REQUIRE_TASK_ROLES = bool_env("RELAY_REQUIRE_TASK_ROLES", default=False)
TRANSACTIONAL_EMAIL_QUEUE_NAME = os.environ.get("TRANSACTIONAL_EMAIL_QUEUE_NAME", "transactional-email")
CAMPAIGN_EMAIL_QUEUE_NAME = os.environ.get("CAMPAIGN_EMAIL_QUEUE_NAME", "campaign-email")
SES_WEBHOOKS_QUEUE_NAME = os.environ.get("SES_WEBHOOKS_QUEUE_NAME", "ses-webhooks")
EMAIL_EVENTS_QUEUE_NAME = os.environ.get("EMAIL_EVENTS_QUEUE_NAME", "email-events")
CMP_WEBHOOK_URL = os.environ.get("CMP_WEBHOOK_URL", "").strip()
CMP_WEBHOOK_TOKEN = os.environ.get("CMP_WEBHOOK_TOKEN", "")
CMP_WEBHOOK_TIMEOUT_SECONDS = float_env("CMP_WEBHOOK_TIMEOUT_SECONDS", default=3.0)
CLIENT_CALLBACK_TIMEOUT_SECONDS = float_env("CLIENT_CALLBACK_TIMEOUT_SECONDS", default=3.0)
CLIENT_CALLBACK_MAX_ATTEMPTS = int(float_env("CLIENT_CALLBACK_MAX_ATTEMPTS", default=8))
CLIENT_CALLBACK_RETRY_BASE_SECONDS = float_env("CLIENT_CALLBACK_RETRY_BASE_SECONDS", default=60.0)
CLIENT_CALLBACK_RETRY_MAX_DELAY_SECONDS = float_env("CLIENT_CALLBACK_RETRY_MAX_DELAY_SECONDS", default=21600.0)
MAILCHIMP_TIMEOUT_SECONDS = float_env("MAILCHIMP_TIMEOUT_SECONDS", default=5.0)
SES_WEBHOOKS_SIGNATURE_MODE = os.environ.get(
    "SES_WEBHOOKS_SIGNATURE_MODE",
    "mock" if DEBUG or TESTING else "strict",
)
SES_WEBHOOKS_ALLOW_SUBSCRIPTION_CONFIRMATION = bool_env("SES_WEBHOOKS_ALLOW_SUBSCRIPTION_CONFIRMATION", default=False)
# F4: harden the public HTTP fallback. Bodies over this size are rejected
# before Django buffers them or any SNS signature work (cert fetch + verify),
# with HTTP 413. SNS always sends Content-Length; missing values are rejected.
SES_WEBHOOKS_MAX_BODY_BYTES = int_env("SES_WEBHOOKS_MAX_BODY_BYTES", default=256 * 1024)
# F4: optional TopicArn allowlist for the HTTP fallback. Empty allows any
# topic once the SNS signature verifies (backwards compatible); set this in
# production to the SES configuration-set topic ARN(s) so events from other
# AWS accounts' topics are rejected with 403.
SES_WEBHOOKS_ALLOWED_TOPIC_ARNS = csv_env("SES_WEBHOOKS_ALLOWED_TOPIC_ARNS", "", allow_empty=True)
SES_WEBHOOKS_CERT_CACHE_TTL_SECONDS = float_env("SES_WEBHOOKS_CERT_CACHE_TTL_SECONDS", default=3600.0)

# Transactional template test sends go only to these addresses (R1.3).
# Empty disables test-send entirely.
TRANSACTIONAL_TEST_SEND_ALLOWLIST = csv_env("TRANSACTIONAL_TEST_SEND_ALLOWLIST", "", allow_empty=True)
try:
    TRANSACTIONAL_TEST_SEND_SCOPED_ALLOWLIST = json.loads(
        os.environ.get("TRANSACTIONAL_TEST_SEND_SCOPED_ALLOWLIST") or "{}"
    )
except ValueError:
    TRANSACTIONAL_TEST_SEND_SCOPED_ALLOWLIST = {}

# Site host treated as internal by the markdown external-link rewriter
# (ported from the AISL email pipeline). Branding lives in per-client
# EmailLayout rows; there is no global brand name and no Relay fallback.
RELAY_EMAIL_SITE_BASE_URL = os.environ.get("RELAY_EMAIL_SITE_BASE_URL", "")

# No-history clients never page. Overrides keyed by client ID, without secrets.
RELAY_TRANSACTIONAL_MONITOR_ENABLED = os.environ.get("RELAY_TRANSACTIONAL_MONITOR_ENABLED", "1") == "1"
RELAY_TRANSACTIONAL_MONITOR_CLIENTS = json.loads(os.environ.get("RELAY_TRANSACTIONAL_MONITOR_CLIENTS", "{}"))
RELAY_TRANSACTIONAL_MONITOR_FROM = os.environ.get("RELAY_TRANSACTIONAL_MONITOR_FROM", "noreply@datatalks.club")
RELAY_TRANSACTIONAL_MONITOR_TO = os.environ.get("RELAY_TRANSACTIONAL_MONITOR_TO", "dev@dtcdev.click")
MIDDLEWARE.insert(1, "mailing.transactional_monitor_middleware.TransactionalMonitorMiddleware")

RELAY_TRANSACTIONAL_MONITOR_MSMTP_CONFIG = os.environ.get("RELAY_TRANSACTIONAL_MONITOR_MSMTP_CONFIG", "")

RELAY_SES_MONITOR_ENABLED = os.environ.get("RELAY_SES_MONITOR_ENABLED", "1") == "1"
RELAY_SES_OUTCOME_GAP_THRESHOLD = int(os.environ.get("RELAY_SES_OUTCOME_GAP_THRESHOLD", "1"))
RELAY_SES_OUTCOME_GAP_LOOKBACK_DAYS = int(os.environ.get("RELAY_SES_OUTCOME_GAP_LOOKBACK_DAYS", "7"))
RELAY_SES_EVENTS_TOPIC_NAME = os.environ.get("RELAY_SES_EVENTS_TOPIC_NAME", "relay-production-ses-events")
