"""Global account-wide SES token bucket backed by one Postgres row per account/region.

Every SES send path (campaign batches, transactional mail, test sends,
monitor alerts) acquires a permit here via :func:`acquire_ses_permit`, so any
number of sender processes share a single budget instead of each pacing
locally. Permits are weighted by recipient count; the caller passes ``cost``.

Fail-closed: a database error raises :class:`SesRateLimiterUnavailable` (never
a silent send), and a wait past the configured timeout raises
:class:`SesRateLimiterTimeout`. Both are retryable at the task layer.

Throttling feedback (AIMD): :func:`report_ses_throttling` multiplies the
shared rate by 0.8 for 60 s; afterwards the rate recovers linearly to the
base rate over 60 s. The pure helpers (:func:`effective_rate`,
:func:`feedback_penalty`) take explicit timestamps so tests can use a fake
clock; the DB layer converts datetimes to epoch seconds for them.
"""

import logging
import threading
import time
from datetime import timedelta

from django.conf import settings
from django.db.models import F
from django.db.models.functions import Greatest
from django.db.utils import DatabaseError, IntegrityError
from django.utils import timezone

from mailing.db_pool import release_pooled_connection
from mailing.models import SesRateLimitBucket

logger = logging.getLogger(__name__)

BULK = "bulk"
TRANSACTIONAL = "transactional"
KINDS = (BULK, TRANSACTIONAL)

THROTTLING_CODES = frozenset({
    "Throttling",
    "ThrottlingException",
    "ThrottledException",
    "RequestThrottled",
    "RequestLimitExceeded",
    "ThrottlingRateExceeded",
    "TooManyRequestsException",
    "BandwidthLimitExceeded",
    "PriorRequestNotComplete",
})

# Momentary lock contention is not an outage: another sender holds the bucket
# row (Postgres waits on the row lock; SQLite raises). Retry these until the
# permit deadline, which still fails closed via SesRateLimiterTimeout. Anything
# else (refused connection, dead socket, missing table) fails closed at once.
_LOCK_CONTENTION_MARKERS = (
    "database is locked",
    "database table is locked",
    "deadlock detected",
    "lock timeout",
    "could not obtain lock",
)


def _is_lock_contention(exc):
    return isinstance(exc, DatabaseError) and any(
        marker in str(exc).lower() for marker in _LOCK_CONTENTION_MARKERS
    )

# Cache for the best-effort SES MaxSendRate discovery (monotonic expiry, value).
_account_quota_cache = {"expires": 0.0, "value": None}
ACCOUNT_QUOTA_CACHE_SECONDS = 300.0

# Short-lived in-process bulk token lease to avoid per-message Postgres row
# contention across high-concurrency sender threads while preserving the global
# Postgres budget, transactional reserve, and AIMD throttling feedback.
# Lease sizing: at the 240/s account budget with 8 campaign workers, a 48-token
# 1 s lease means each process hits the shared bucket row about twice a second
# (~16 UPDATEs/s total) instead of on every message (~200/s); grants never
# exceed the bucket refill, and a crashed process only loses its in-memory
# tokens (under-send, never over-send).
_BULK_LEASE_TTL_SECONDS = 1.0
_bulk_lease_lock = threading.Lock()
_bulk_leases = {}


def reset_bulk_leases():
    """Clear in-process bulk token leases (e.g., on throttling feedback or in tests)."""
    with _bulk_lease_lock:
        for entry in _bulk_leases.values():
            entry["tokens"] = 0
            entry["expires_at"] = 0.0


class SesRateLimiterError(RuntimeError):
    """Base class for limiter errors; never raised directly."""


class SesRateLimiterUnavailable(SesRateLimiterError):
    """The limiter's database is unavailable: fail closed, do not send."""


class SesRateLimiterTimeout(SesRateLimiterUnavailable):
    """No permit became available before the configured wait timeout."""


def bucket_key(*, region=None):
    """One bucket per SES account/region; routes without their own row share it.

    Distinct (role, region) pairs conservatively share the default row until a
    per-route key is threaded through, so the shared budget is never exceeded.
    """
    return f"ses-v1:{region or settings.AWS_SES_REGION}"


def limiter_config():
    """Snapshot of the limiter settings (re-read per call for override_settings)."""
    base_rate = max(0.0, float(getattr(settings, "SES_ACCOUNT_MAX_SEND_RATE_PER_SECOND", 0) or 0))
    burst = float(getattr(settings, "SES_LIMITER_BURST_MESSAGES", 0) or 0)
    if burst <= 0:
        burst = base_rate / 5.0
    reserve = max(0.0, float(getattr(settings, "SES_TRANSACTIONAL_RESERVE_PER_SECOND", 0) or 0))
    if base_rate > 0 and reserve >= base_rate:
        logger.error(
            "ses_rate_limit_reserve_clamped reserve_per_s=%.1f base_rate_per_s=%.1f",
            reserve, base_rate,
        )
        reserve = max(0.0, base_rate - 1.0)
    timeout = max(0.0, float(getattr(settings, "SES_LIMITER_WAIT_TIMEOUT_SECONDS", 30) or 0))
    poll_interval = max(0.001, float(getattr(settings, "SES_LIMITER_POLL_INTERVAL_SECONDS", 0.05) or 0.05))
    return {
        "base_rate": base_rate,
        "capacity": max(1.0, burst),
        "reserve": reserve,
        "timeout": timeout,
        "poll_interval": poll_interval,
        "penalty_factor": float(getattr(settings, "SES_LIMITER_THROTTLE_FACTOR", 0.8)),
        "penalty_seconds": max(1.0, float(getattr(settings, "SES_LIMITER_THROTTLE_PENALTY_SECONDS", 60) or 60)),
        "recovery_seconds": max(1.0, float(getattr(settings, "SES_LIMITER_THROTTLE_RECOVERY_SECONDS", 60) or 60)),
        "min_rate": max(0.1, float(getattr(settings, "SES_LIMITER_MIN_RATE_PER_SECOND", 1.0) or 1.0)),
    }


def effective_rate(base_rate, penalty_factor, now_ts, penalty_expires_ts, recovery_seconds):
    """Shared send rate after AIMD state: penalized, then linear recovery."""
    if penalty_factor >= 1.0 or penalty_expires_ts is None or now_ts < penalty_expires_ts:
        return base_rate * penalty_factor
    progress = min(1.0, (now_ts - penalty_expires_ts) / max(1.0, recovery_seconds))
    return base_rate * (penalty_factor + (1.0 - penalty_factor) * progress)


def feedback_penalty(current_effective_rate, base_rate, *, factor=0.8, min_rate=1.0):
    """Penalty factor to store on a Throttling response (multiplicative)."""
    if base_rate <= 0:
        return 1.0
    return max(min_rate / base_rate, (current_effective_rate * factor) / base_rate)


def _discover_account_max_rate():
    """Best-effort SES MaxSendRate for the account/region; None when unknown."""
    if getattr(settings, "TESTING", False):
        return None
    if not getattr(settings, "SES_LIMITER_DISCOVER_SES_QUOTA", True):
        return None
    now_monotonic = time.monotonic()
    if now_monotonic < _account_quota_cache["expires"]:
        return _account_quota_cache["value"]
    value = None
    try:
        from mailing.aws import aws_client  # noqa: PLC0415 - avoid import cycle

        response = aws_client("sesv2", region_name=settings.AWS_SES_REGION).get_account()
        value = float(response.get("SendQuota", {}).get("MaxSendRate") or 0) or None
    except Exception as exc:  # noqa: BLE001 - discovery is best-effort; configured rate stands
        logger.warning("ses_rate_limit_quota_discovery_failed error_type=%s", type(exc).__name__)
    _account_quota_cache.update(expires=now_monotonic + ACCOUNT_QUOTA_CACHE_SECONDS, value=value)
    return value


def resolve_base_rate(config):
    """Configured budget, clamped to the discovered SES MaxSendRate when known."""
    base_rate = config["base_rate"]
    discovered = _discover_account_max_rate()
    if discovered and discovered < base_rate:
        logger.error(
            "ses_rate_limit_clamped_to_ses_quota configured_per_s=%.1f ses_max_send_rate=%.1f",
            base_rate, discovered,
        )
        return discovered
    return base_rate


def _to_ts(value):
    return value.timestamp() if value is not None else None


def _lease_entry(bucket):
    with _bulk_lease_lock:
        entry = _bulk_leases.get(bucket)
        if entry is None:
            entry = {"tokens": 0, "expires_at": 0.0, "base_rate": 0.0, "refill_lock": threading.Lock()}
            _bulk_leases[bucket] = entry
        return entry


def _take_leased_token(bucket, base_rate):
    now = time.monotonic()
    with _bulk_lease_lock:
        entry = _bulk_leases.get(bucket)
        if (
            entry is not None
            and entry["tokens"] >= 1
            and now < entry["expires_at"]
            and entry["base_rate"] == base_rate
        ):
            entry["tokens"] -= 1
            return True
    return False


def _acquire_from_db(bucket, cost, max_lease, kind, config, deadline, timeout):
    conflicts = 0
    try:
        while True:
            try:
                granted, sleep_hint = _try_acquire_once(bucket, cost, max_lease, kind, config)
            except DatabaseError as exc:
                remaining = deadline - time.monotonic()
                if _is_lock_contention(exc) and remaining > 0:
                    logger.debug(
                        "ses_rate_limit_lock_contention bucket=%s kind=%s error_type=%s",
                        bucket, kind, type(exc).__name__,
                    )
                    release_pooled_connection()
                    time.sleep(min(config["poll_interval"], max(remaining, 0.001)))
                    continue
                logger.error(
                    "ses_rate_limit_unavailable bucket=%s kind=%s cost=%s error_type=%s",
                    bucket, kind, cost, type(exc).__name__,
                )
                raise SesRateLimiterUnavailable(
                    f"SES rate limiter database unavailable; not sending (bucket={bucket})"
                ) from exc
            if granted > 0:
                return granted
            if sleep_hint < 0:
                # Lost a race with another sender: re-read immediately (bounded).
                conflicts += 1
                if conflicts < 50:
                    continue
                sleep_hint = config["poll_interval"]
                conflicts = 0
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                waited = config["timeout"] if timeout is None else timeout
                logger.error(
                    "ses_rate_limit_wait_timeout bucket=%s kind=%s cost=%s timeout_s=%.1f",
                    bucket, kind, cost, waited,
                )
                raise SesRateLimiterTimeout(
                    f"SES rate limiter permit wait timed out; not sending (bucket={bucket})"
                )
            release_pooled_connection()
            time.sleep(min(max(sleep_hint, 0.001), config["poll_interval"], max(remaining, 0.001)))
    finally:
        release_pooled_connection()


def acquire_ses_permit(*, cost=1, kind=BULK, timeout=None, key=None):
    """Block until the bucket grants ``cost`` tokens; fail closed on timeout/DB error.

    kind="transactional" may overdraw the bucket by the configured reserve, so
    a saturating campaign delays transactional mail by ~1 s at most. Raises
    :class:`SesRateLimiterTimeout` past the deadline and
    :class:`SesRateLimiterUnavailable` when the limiter's database errors.

    Hot path is two statements and no transaction: one SELECT plus one
    conditional UPDATE guarded by optimistic concurrency (the row must still
    hold the tokens we read). A lost race re-reads instead of over-issuing.
    For high-rate bulk sends, each process leases a short-lived batch of
    tokens under a local refill lock so sender threads do not contend on the
    single bucket row for every message.
    """
    if kind not in KINDS:
        raise ValueError(f"unknown limiter kind: {kind!r}")
    cost = max(1, int(cost))
    config = limiter_config()
    if config["base_rate"] <= 0:
        return
    bucket = key or bucket_key()
    deadline = time.monotonic() + (config["timeout"] if timeout is None else max(0.0, timeout))
    lease_max = min(48, int(config["base_rate"] // 5)) if (kind == BULK and cost == 1 and timeout is None) else 1
    if lease_max > 1:
        if _take_leased_token(bucket, config["base_rate"]):
            return
        entry = _lease_entry(bucket)
        with entry["refill_lock"]:
            if _take_leased_token(bucket, config["base_rate"]):
                return
            granted = _acquire_from_db(bucket, 1, lease_max, kind, config, deadline, timeout)
            if granted > 1:
                with _bulk_lease_lock:
                    entry["tokens"] = granted - 1
                    entry["expires_at"] = time.monotonic() + _BULK_LEASE_TTL_SECONDS
                    entry["base_rate"] = config["base_rate"]
            return
    _acquire_from_db(bucket, cost, cost, kind, config, deadline, timeout)


def _try_acquire_once(bucket, cost, max_cost, kind, config):
    """Single refill-and-consume attempt.

    Returns (granted_count, sleep_hint); a negative sleep_hint means the row
    moved under us (lost optimistic-concurrency race) and the caller should
    re-read. No transaction is held: the SELECT runs in autocommit and the
    UPDATE only applies when the row still holds exactly the tokens we read, so
    concurrent senders can never over-issue. Shortage performs no write at all
    (the next attempt recomputes the refill from the stored timestamp).
    """
    row = SesRateLimitBucket.objects.filter(key=bucket).values(
        "tokens", "last_refill", "penalty_factor", "penalty_expires_at",
    ).first()
    if row is None:
        _ensure_bucket(bucket, config)
        return 0, -1.0
    now = timezone.now()
    base_rate = resolve_base_rate(config)
    now_ts = now.timestamp()
    rate = effective_rate(
        base_rate, row["penalty_factor"], now_ts, _to_ts(row["penalty_expires_at"]), config["recovery_seconds"]
    )
    if row["penalty_factor"] < 1.0:
        rate = max(rate, config["min_rate"])
    elapsed = max(0.0, (now - row["last_refill"]).total_seconds())
    tokens = min(config["capacity"], row["tokens"] + elapsed * rate)
    recovered = (
        row["penalty_factor"] < 1.0
        and row["penalty_expires_at"] is not None
        and now_ts >= _to_ts(row["penalty_expires_at"]) + config["recovery_seconds"]
    )
    overdraft = config["reserve"] if kind == TRANSACTIONAL else 0.0
    needed = cost - overdraft
    if tokens < needed:
        deficit = needed - tokens
        return 0, deficit / rate if rate > 0 else config["poll_interval"]
    take = cost if max_cost <= cost else min(max_cost, max(cost, int(tokens)))
    update_fields = {
        "tokens": tokens - take,
        "last_refill": now,
        "base_rate": base_rate,
        "capacity": config["capacity"],
    }
    if recovered:
        update_fields["penalty_factor"] = 1.0
        update_fields["penalty_expires_at"] = None
    updated = SesRateLimitBucket.objects.filter(key=bucket, tokens=row["tokens"]).update(**update_fields)
    if not updated:
        return 0, -1.0
    return take, 0.0


def _ensure_bucket(bucket, config):
    now = timezone.now()
    try:
        row, _ = SesRateLimitBucket.objects.get_or_create(
            key=bucket,
            defaults={
                "tokens": config["capacity"],
                "capacity": config["capacity"],
                "base_rate": config["base_rate"],
                "penalty_factor": 1.0,
                "penalty_expires_at": None,
                "last_refill": now,
            },
        )
        return row
    except IntegrityError:
        row = SesRateLimitBucket.objects.filter(key=bucket).first()
        if row is None:
            raise
        return row


def report_ses_throttling(*, key=None):
    """AIMD feedback: multiply the shared rate by 0.8 for 60 s. Logged loudly.

    A single atomic UPDATE (multiplicative, floored), so concurrent feedback
    from several sender processes compounds instead of last-writer-wins.
    """
    config = limiter_config()
    if config["base_rate"] <= 0:
        logger.debug("ses_rate_limit_feedback_ignored_limiter_disabled")
        return
    bucket = key or bucket_key()
    reset_bulk_leases()
    try:
        base_rate = resolve_base_rate(config)
        floor = config["min_rate"] / base_rate if base_rate > 0 else 1.0
        now = timezone.now()
        update_kwargs = {
            "penalty_factor": Greatest(F("penalty_factor") * config["penalty_factor"], floor),
            "penalty_expires_at": now + timedelta(seconds=config["penalty_seconds"]),
            "base_rate": base_rate,
            "updated_at": now,
        }
        if not SesRateLimitBucket.objects.filter(key=bucket).update(**update_kwargs):
            _ensure_bucket(bucket, config)
            SesRateLimitBucket.objects.filter(key=bucket).update(**update_kwargs)
        state = SesRateLimitBucket.objects.filter(key=bucket).values(
            "penalty_factor", "penalty_expires_at", "base_rate",
        ).first()
        factor = state["penalty_factor"] if state else 1.0
        penalized = base_rate * factor
    except DatabaseError as exc:
        logger.error(
            "ses_rate_limit_feedback_unavailable bucket=%s error_type=%s",
            bucket, type(exc).__name__,
        )
        raise SesRateLimiterUnavailable(
            f"SES rate limiter database unavailable; not sending (bucket={bucket})"
        ) from exc
    logger.error(
        "ses_rate_limit_throttling_feedback bucket=%s shared_rate_per_s=%.1f base_rate_per_s=%.1f "
        "penalty_factor=%.2f penalty_s=%.0f",
        bucket, penalized, base_rate, factor, config["penalty_seconds"],
    )
