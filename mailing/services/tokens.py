import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import timezone as dt_timezone

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from mailing.models import CampaignRecipient

TOKEN_BYTES = 32

# Double opt-in verification tokens are stateless: the scope is signed into
# the token instead of stored, so no model or migration is involved. The
# payload carries only ids and the category name, never a raw email, so the
# confirm URL stays free of addresses.
SUBSCRIPTION_VERIFICATION_SALT = "mailing.subscriptions.category_verification"
SUBSCRIPTION_VERIFICATION_TOKEN_MAX_AGE_SECONDS = 60 * 60 * 48


@dataclass(frozen=True)
class CampaignRecipientTokens:
    tracking_token: str | None
    unsubscribe_token: str | None


def issue_subscription_verification_token(*, contact_id, audience_id, client_id, category):
    payload = {
        "contact_id": contact_id,
        "audience_id": audience_id,
        "client_id": client_id,
        "category": category,
        # Precise issue time lets confirmation refuse stale tokens replayed
        # after a newer unsubscribe or opt-out.
        "issued_at": timezone.now().isoformat(),
    }
    return signing.TimestampSigner(salt=SUBSCRIPTION_VERIFICATION_SALT).sign_object(payload)


def read_subscription_verification_token(token):
    """Return the signed payload for a valid, unexpired token, else None.

    Any failure -- malformed, tampered, foreign salt, or expired -- returns
    None so callers fail closed with a single opaque error.
    """
    if not isinstance(token, str) or not token.strip():
        return None
    signer = signing.TimestampSigner(salt=SUBSCRIPTION_VERIFICATION_SALT)
    try:
        payload = signer.unsign_object(
            token,
            max_age=SUBSCRIPTION_VERIFICATION_TOKEN_MAX_AGE_SECONDS,
        )
    except signing.BadSignature:
        return None
    if not isinstance(payload, dict):
        return None
    expected_keys = {"contact_id", "audience_id", "client_id", "category"}
    if not expected_keys <= set(payload) or not set(payload) <= expected_keys | {"issued_at"}:
        return None
    if not all(isinstance(payload[key], int) for key in expected_keys - {"category"}):
        return None
    if not isinstance(payload["category"], str):
        return None
    issued_at = payload.get("issued_at")
    if issued_at is not None and not isinstance(issued_at, str):
        return None
    return payload


def subscription_token_issued_at(payload):
    """Return the token's precise issue time, or None for legacy tokens."""
    raw = payload.get("issued_at")
    if raw is None:
        return None
    parsed = parse_datetime(raw)
    if parsed is None:
        return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, dt_timezone.utc)
    return parsed


def token_hash(raw_token):
    try:
        token_bytes = raw_token.encode("ascii")
    except UnicodeEncodeError:
        return None
    return hashlib.sha256(token_bytes).hexdigest()


def generate_raw_token():
    return secrets.token_urlsafe(TOKEN_BYTES)


TEST_UNSUBSCRIBE_PREFIX = "test-"


def _test_unsubscribe_mac(nonce):
    message = b"relay-test-unsubscribe:v1\0" + nonce.encode("ascii")
    return hmac.new(settings.SECRET_KEY.encode("utf-8"), message, hashlib.sha256).hexdigest()[:32]


def generate_test_unsubscribe_token():
    """Self-validating unsubscribe token for test sends (no CampaignRecipient row exists)."""
    nonce = secrets.token_urlsafe(16)
    return f"{TEST_UNSUBSCRIBE_PREFIX}{nonce}.{_test_unsubscribe_mac(nonce)}"


def is_test_unsubscribe_token(raw_token):
    if not isinstance(raw_token, str) or not raw_token.startswith(TEST_UNSUBSCRIBE_PREFIX):
        return False
    nonce, _, mac = raw_token[len(TEST_UNSUBSCRIBE_PREFIX):].rpartition(".")
    if not nonce or not nonce.isascii() or not mac:
        return False
    return hmac.compare_digest(_test_unsubscribe_mac(nonce), mac)


@transaction.atomic
def ensure_campaign_recipient_tokens(recipient, *, locked=False):
    """Create missing token hashes; return the raw tokens that were minted.

    ``locked=True`` means the caller already holds the row's FOR UPDATE lock in
    this transaction and passes a freshly loaded instance, so the second
    SELECT FOR UPDATE is skipped.
    """
    if not locked:
        recipient = CampaignRecipient.objects.select_for_update().get(pk=recipient.pk)
    tracking_token = None
    unsubscribe_token = None

    updates = []
    if not recipient.tracking_token_hash:
        tracking_token = generate_raw_token()
        tracking_hash = token_hash(tracking_token)
        recipient.tracking_token_hash = tracking_hash
        updates.append("tracking_token_hash")
    if not recipient.unsubscribe_token_hash:
        unsubscribe_token = generate_raw_token()
        unsubscribe_hash = token_hash(unsubscribe_token)
        recipient.unsubscribe_token_hash = unsubscribe_hash
        updates.append("unsubscribe_token_hash")
    if updates:
        recipient.save(update_fields=[*updates, "updated_at"])

    return CampaignRecipientTokens(
        tracking_token=tracking_token,
        unsubscribe_token=unsubscribe_token,
    )


def get_recipient_by_tracking_token(raw_token):
    return _get_recipient_by_token_hash(raw_token, "tracking_token_hash")


def get_recipient_by_unsubscribe_token(raw_token):
    return _get_recipient_by_token_hash(raw_token, "unsubscribe_token_hash")


def _get_recipient_by_token_hash(raw_token, hash_field):
    if not raw_token:
        return None
    hashed_token = token_hash(raw_token)
    if hashed_token is None:
        return None
    return (
        CampaignRecipient.objects.select_related(
            "campaign",
            "campaign__client",
            "campaign__audience",
            "contact",
        )
        .filter(**{hash_field: hashed_token})
        .first()
    )
