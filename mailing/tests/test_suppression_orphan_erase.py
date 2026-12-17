"""Operator-only erasure of a suppression-only orphan contact (synthetic data only).

Reproduces the gap seen in case 0efd037c: a client global unsubscribe creates a
contact with no client relationship, so scoped erasure returns erased=false and
the row stays. Ordinary scoped erasure must keep refusing it; the explicit
operator mode removes exactly that one row after a dry run and confirmation.
"""

import json

import pytest
from django.contrib.auth import get_user_model
from django.test import Client as HttpClient
from django.urls import reverse
from django.utils import timezone

from mailing.models import (
    Audience,
    Client,
    Contact,
    OperatorAudit,
    Organization,
    SendFingerprint,
    Subscription,
    SubscriptionStatus,
)
from mailing.services import suppression_orphan
from mailing.services.admin_auth import create_admin_api_key
from mailing.services.auth import create_client_api_key
from mailing.services.suppression_orphan import OrphanEraseInvalid, erase_suppression_orphan

pytestmark = pytest.mark.django_db

ORPHAN = "Orphan.Synthetic@Example.TEST"
CONTROL = "control.synthetic@example.test"
CLIENT_KEY = "synthetic-client-key"
URL = "admin_api:contact_erase_suppression_orphan"


@pytest.fixture
def world():
    user = get_user_model().objects.create_user("ops", is_staff=True)
    key, token = create_admin_api_key(user=user, name="ops")
    org = Organization.objects.create(name="Synthetic", slug="synthetic")
    client = Client.objects.create(organization=org, name="Synthetic", slug="synthetic")
    audience = Audience.objects.create(organization=org, name="Synthetic", slug="synthetic")
    create_client_api_key(client=client, name="Synthetic", raw_api_key=CLIENT_KEY)
    control = Contact.objects.create(email=CONTROL, global_unsubscribed_at=timezone.now())
    Subscription.objects.create(contact=control, client=client, audience=audience, status=SubscriptionStatus.UNSUBSCRIBED)
    return {
        "admin": HttpClient(enforce_csrf_checks=True, HTTP_AUTHORIZATION=f"Bearer {token}"),
        "public": HttpClient(HTTP_AUTHORIZATION=f"Bearer {CLIENT_KEY}"),
        "user": user,
        "key": key,
        "client": client,
        "audience": audience,
        "control": control,
    }


def client_post(world, name, payload):
    return world["public"].post(reverse(name), data=json.dumps(payload), content_type="application/json")


def global_unsubscribe(world, email=ORPHAN):
    response = client_post(world, "mailing:api_unsubscribe", {
        "email": email, "audience": world["audience"].slug, "client": world["client"].slug, "scope": "global",
    })
    assert response.status_code == 200
    return Contact.objects.get(normalized_email=email.strip().casefold())


def admin_post(world, payload, http=None):
    return (http or world["admin"]).post(reverse(URL), data=json.dumps(payload), content_type="application/json")


def snapshot(contact):
    return list(Contact.objects.filter(pk=contact.pk).values())


def test_gap_global_unsubscribe_orphan_is_refused_by_scoped_erase_and_keeps_suppression(world):
    orphan = global_unsubscribe(world)
    assert not Subscription.objects.filter(contact=orphan).exists()

    scope = {"email": ORPHAN, "audience": world["audience"].slug, "client": world["client"].slug}
    public = client_post(world, "mailing:api_contact_erase", scope)
    scoped_admin = world["admin"].post(
        reverse("admin_api:scoped_api_contact_erase", args=[world["client"].id]),
        data=json.dumps(scope), content_type="application/json",
    )

    for response in (public, scoped_admin):
        assert response.status_code == 200
        assert response.json()["erased"] is False
    # Ordinary erasure preserves the suppression row, so the address stays unmailable.
    orphan.refresh_from_db()
    assert orphan.global_unsubscribed_at is not None and orphan.normalized_email == ORPHAN.casefold()


def test_dry_run_then_confirm_deletes_exactly_the_orphan_row_and_audits_without_address(world):
    orphan = global_unsubscribe(world)
    control_before = snapshot(world["control"])
    subscriptions_before = list(Subscription.objects.values())

    preview = admin_post(world, {"email": ORPHAN, "reason": "case 0efd037c owner approval", "dry_run": True})
    assert preview.status_code == 200
    plan = preview.json()
    assert plan["eligible"] is True and plan["erased"] is False and plan["contact_id"] == orphan.pk
    assert plan["suppression"] == ["global_unsubscribed_at"]
    assert plan["related"] == {} and plan["unlinked"] == {}
    assert Contact.objects.filter(pk=orphan.pk).exists()

    done = admin_post(world, {"email": ORPHAN, "reason": "case 0efd037c owner approval",
                              "contact_id": plan["contact_id"], "confirm": True})
    assert done.status_code == 200
    result = done.json()
    assert result["erased"] is True and result["rows_deleted"] == 1 and result["verified_absent"] is True
    assert result["subscriptions_created"] == 0
    assert not Contact.objects.filter(normalized_email=ORPHAN.casefold()).exists()
    assert snapshot(world["control"]) == control_before
    assert list(Subscription.objects.values()) == subscriptions_before

    audits = list(OperatorAudit.objects.order_by("id"))
    assert [audit.action for audit in audits] == [suppression_orphan.DRY_RUN_ACTION, suppression_orphan.ACTION]
    for audit in audits:
        assert audit.actor == world["user"] and audit.target_type == "contact" and audit.target_id == orphan.pk
        assert audit.metadata["admin_key_id"] == world["key"].id
        assert audit.metadata["reason"] == "case 0efd037c owner approval"
    assert audits[1].metadata["erased"] is True and audits[1].metadata["rows_deleted"] == 1
    for text in (preview.content.decode(), done.content.decode(), json.dumps([a.metadata for a in audits])):
        assert "example.test" not in text.casefold()

    # A retry finds nothing and changes nothing.
    retry = admin_post(world, {"email": ORPHAN, "reason": "retry", "contact_id": orphan.pk, "confirm": True})
    assert retry.status_code == 409 and retry.json()["refusal"] == "not_found"
    assert OperatorAudit.objects.filter(action=suppression_orphan.ACTION, target_id=0).count() == 1


def test_confirm_requires_matching_contact_id_from_dry_run(world):
    orphan = global_unsubscribe(world)
    missing = admin_post(world, {"email": ORPHAN, "reason": "r", "confirm": True})
    assert missing.status_code == 400 and missing.json()["error"]["fields"] == {"contact_id": "required_with_confirm"}
    wrong = admin_post(world, {"email": ORPHAN, "reason": "r", "contact_id": world["control"].pk, "confirm": True})
    assert wrong.status_code == 409 and wrong.json()["refusal"] == "contact_mismatch"
    assert Contact.objects.filter(pk=orphan.pk).exists()
    assert OperatorAudit.objects.get().metadata["refusal"] == "contact_mismatch"


@pytest.mark.parametrize("payload, field", [
    ({"email": ORPHAN, "reason": "r"}, None),  # neither flag: dry run by default
    ({"email": ORPHAN, "reason": "r", "dry_run": False}, "confirm"),
    ({"email": ORPHAN, "reason": "r", "dry_run": True, "confirm": True, "contact_id": 1}, "dry_run"),
    ({"email": ORPHAN, "reason": "r", "confirm": "yes", "contact_id": 1}, "confirm"),
    ({"email": "%@example.test", "reason": "r", "dry_run": True}, "email"),
    ({"email": f"{ORPHAN},{CONTROL}", "reason": "r", "dry_run": True}, "email"),
    ({"email": ORPHAN, "reason": " ", "dry_run": True}, "reason"),
    ({"email": ORPHAN, "reason": f"remove {ORPHAN.lower()} now", "dry_run": True}, "reason"),
    ({"email": ORPHAN, "reason": "r", "dry_run": True, "subscribe": True}, "subscribe"),
])
def test_request_validation(world, payload, field):
    orphan = global_unsubscribe(world)
    response = admin_post(world, payload)
    if field is None:
        assert response.status_code == 200 and response.json()["dry_run"] is True
    else:
        assert response.status_code in {400, 409} and field in json.dumps(response.json()["error"])
    assert Contact.objects.filter(pk=orphan.pk).exists()


def test_client_keys_cannot_reach_the_operator_route(world):
    orphan = global_unsubscribe(world)
    response = admin_post(world, {"email": ORPHAN, "reason": "r", "contact_id": orphan.pk, "confirm": True},
                          http=world["public"])
    assert response.status_code == 401
    assert Contact.objects.filter(pk=orphan.pk).exists() and not OperatorAudit.objects.exists()


def test_exact_match_only(world):
    orphan = global_unsubscribe(world)
    for near in ("orphan.synthetic@example.tes", "rphan.synthetic@example.test", "orphan.synthetic+x@example.test"):
        response = admin_post(world, {"email": near, "reason": "r", "dry_run": True})
        assert response.json()["refusal"] == "not_found"
    # Case and surrounding whitespace are normalized exactly as on write.
    response = admin_post(world, {"email": f"  {ORPHAN.upper()} ", "reason": "r", "dry_run": True})
    assert response.json()["contact_id"] == orphan.pk


def test_ordinary_contacts_are_refused(world):
    # Suppressed but still related to a client (the scoped erase covers it).
    response = admin_post(world, {"email": CONTROL, "reason": "r", "contact_id": world["control"].pk, "confirm": True})
    assert response.status_code == 409
    assert response.json()["refusal"] == "has_related_rows"
    assert response.json()["related"] == {"mailing.subscription": 1}
    # Not suppressed at all.
    plain = Contact.objects.create(email="plain.synthetic@example.test")
    response = admin_post(world, {"email": plain.email, "reason": "r", "contact_id": plain.pk, "confirm": True})
    assert response.json()["refusal"] == "not_suppressed"
    # Address still held by a row without a contact foreign key.
    orphan = global_unsubscribe(world)
    SendFingerprint.objects.create(client=world["client"], email=ORPHAN.casefold(), state="sent", content_hash="x",
                                  reserved_at=timezone.now())
    response = admin_post(world, {"email": ORPHAN, "reason": "r", "contact_id": orphan.pk, "confirm": True})
    assert response.json()["refusal"] == "address_in_unlinked_rows"
    assert Contact.objects.filter(pk__in=[world["control"].pk, plain.pk, orphan.pk]).count() == 3
    assert OperatorAudit.objects.filter(action=suppression_orphan.ACTION).count() == 3


def test_delete_guard_rolls_back_when_more_than_one_row_would_go(world, monkeypatch):
    orphan = global_unsubscribe(world)
    real_delete = suppression_orphan.Contact.objects.none().__class__.delete

    def inflated(queryset):
        deleted, per_model = real_delete(queryset)
        return deleted + 1, {**per_model, "mailing.Other": 1}

    monkeypatch.setattr(suppression_orphan.Contact.objects.none().__class__, "delete", inflated)
    response = admin_post(world, {"email": ORPHAN, "reason": "r", "contact_id": orphan.pk, "confirm": True})
    assert response.status_code == 409 and response.json()["refusal"] == "delete_count_mismatch"
    assert Contact.objects.filter(pk=orphan.pk).exists()
    assert OperatorAudit.objects.get().metadata["refusal"] == "delete_count_mismatch"


def test_service_rejects_malformed_requests_without_side_effects(world):
    with pytest.raises(OrphanEraseInvalid):
        erase_suppression_orphan(email=None, reason="r")
    assert not OperatorAudit.objects.exists()
