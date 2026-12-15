from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from queue import Queue
from threading import Event
from time import monotonic, sleep

import pytest
from django.core.cache.backends.locmem import LocMemCache
from django.core.management import call_command
from django.db import connection, connections, transaction
from django.urls import reverse
from django.utils import timezone

from mailing import views
from mailing.models import (
    Audience,
    CallbackEndpoint,
    Campaign,
    CampaignRecipient,
    CampaignRecipientSkipReason,
    CampaignRecipientStatus,
    CategoryPreference,
    Client,
    ClientApiKey,
    ClientCallback,
    CmpCallback,
    Contact,
    ContactSourceMetadata,
    ContactTag,
    EmailEvent,
    EmailEventType,
    EmailTemplate,
    EmailValidationStatus,
    Organization,
    RecipientList,
    RecipientListImportJob,
    RecipientListImportJobStatus,
    RecipientListMember,
    Subscription,
    SubscriptionStatus,
    Tag,
    TransactionalMessage,
    TransactionalMessageStatus,
)
from mailing.services import recipient_lists as rl_service
from mailing.services.auth import authenticate_bearer_token, check_api_key, create_client_api_key
from mailing.services.campaigns import snapshot_campaign_recipients
from mailing.services.recipient_lists import process_recipient_list_import_job

pytestmark = pytest.mark.django_db

API_KEY = "test-client-key"


@pytest.fixture
def organization():
    return Organization.objects.create(name="DataTalksClub", slug="datatalksclub")


@pytest.fixture
def audience(organization):
    return Audience.objects.create(organization=organization, name="DataTalksClub", slug="datatalks-club")


@pytest.fixture
def api_client_record(organization):
    client = Client.objects.create(
        organization=organization,
        name="DTC Courses",
        slug="dtc-courses",
    )
    create_client_api_key(client=client, name="Test key", raw_api_key=API_KEY)
    return client


@pytest.fixture
def other_org():
    return Organization.objects.create(name="AI Shipping Labs", slug="ai-shipping-labs")


@pytest.fixture
def other_audience(other_org):
    return Audience.objects.create(organization=other_org, name="AI Shipping Labs", slug="datatalks-club")


@pytest.fixture
def other_client(other_org):
    client = Client.objects.create(
        organization=other_org,
        name="AI Shipping Labs",
        slug="ai-shipping-labs",
    )
    create_client_api_key(client=client, name="Other key", raw_api_key="other-key")
    return client


def auth_headers(raw_key=API_KEY):
    return {"HTTP_AUTHORIZATION": f"Bearer {raw_key}"}


def post_json(django_client, url_name, payload, raw_key=API_KEY):
    return django_client.post(
        reverse(url_name),
        data=payload,
        content_type="application/json",
        **auth_headers(raw_key),
    )


def put_json(django_client, url_name, payload, *args, raw_key=API_KEY):
    return django_client.put(
        reverse(url_name, args=args),
        data=payload,
        content_type="application/json",
        **auth_headers(raw_key),
    )


def patch_json(django_client, url_name, payload, *args, raw_key=API_KEY):
    return django_client.patch(
        reverse(url_name, args=args),
        data=payload,
        content_type="application/json",
        **auth_headers(raw_key),
    )


def delete_json(django_client, url_name, payload, *args, raw_key=API_KEY):
    return django_client.delete(
        reverse(url_name, args=args),
        data=payload,
        content_type="application/json",
        **auth_headers(raw_key),
    )


def test_api_key_hash_helper_does_not_store_or_match_raw_key(api_client_record):
    api_key = ClientApiKey.objects.get(client=api_client_record, name="Test key")
    assert api_key.key_hash != API_KEY
    assert check_api_key(API_KEY, api_key.key_hash) is True
    assert check_api_key("wrong", api_key.key_hash) is False


def test_authentication_rejects_missing_unknown_and_inactive_clients(client, api_client_record):
    response = client.post(reverse("mailing:api_contacts"), data={}, content_type="application/json")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "missing_authorization"

    response = client.post(
        reverse("mailing:api_contacts"),
        data={},
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Token {API_KEY}",
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_authorization"

    response = post_json(client, "mailing:api_contacts", {}, raw_key="unknown-key")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"

    api_client_record.is_active = False
    api_client_record.save(update_fields=["is_active"])
    response = post_json(client, "mailing:api_contacts", {}, raw_key=API_KEY)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "inactive_client"
    assert Contact.objects.count() == 0


def test_authentication_helper_returns_active_client(api_client_record):
    result = authenticate_bearer_token(f"Bearer {API_KEY}")

    assert result.is_authenticated is True
    assert result.client.id == api_client_record.id
    api_key = ClientApiKey.objects.get(client=api_client_record, name="Test key")
    assert api_key.last_used_at is not None


def test_authentication_accepts_multiple_active_keys_and_rejects_revoked_key(api_client_record):
    second_key, second_raw = create_client_api_key(client=api_client_record, name="CI staging")

    assert authenticate_bearer_token(f"Bearer {API_KEY}").client == api_client_record
    assert authenticate_bearer_token(f"Bearer {second_raw}").client == api_client_record

    first_key = ClientApiKey.objects.get(client=api_client_record, name="Test key")
    first_key.revoked_at = timezone.now()
    first_key.save(update_fields=["revoked_at", "updated_at"])

    assert authenticate_bearer_token(f"Bearer {API_KEY}").error == "invalid_api_key"
    assert authenticate_bearer_token(f"Bearer {second_raw}").client == api_client_record
    second_key.refresh_from_db()
    assert second_key.last_used_at is not None


def test_contact_upsert_is_idempotent_and_scoped_to_authenticated_client(client, audience, api_client_record):
    payload = {
        "email": " Person@Example.COM ",
        "audience": audience.slug,
        "client": api_client_record.slug,
        "tags": ["ML Zoomcamp", "lead"],
        "status": "subscribed",
    }

    first = post_json(client, "mailing:api_contacts", payload)
    second = post_json(client, "mailing:api_contacts", payload)

    assert first.status_code == 200
    assert second.status_code == 200
    body = second.json()
    assert body["email"] == "person@example.com"
    assert body["verified"] is False
    assert body["client"]["status"] == SubscriptionStatus.SUBSCRIBED
    assert body["client"]["verified"] is False
    assert body["can_send_marketing"] is False
    assert body["can_send_transactional"] is True
    assert body["tags"] == ["lead", "ml-zoomcamp"]
    assert Contact.objects.count() == 1
    assert Subscription.objects.count() == 1
    assert Tag.objects.count() == 2
    assert ContactTag.objects.count() == 2


def test_recipient_list_member_upsert_creates_list_and_member_idempotently(client, audience, api_client_record):
    list_key = "ml-zoomcamp-2026:@e:@homework:homework-1"
    source_key = "homework-submission:42"
    payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "list": {
            "type": "homework_submitters",
            "name": "ML Zoomcamp 2026 Homework 1 submitters",
            "metadata": {"course": "ml-zoomcamp-2026", "homework": "homework-1"},
        },
        "member": {
            "email": " Learner@Example.COM ",
            "status": "active",
            "metadata": {"submission_id": 42},
        },
    }

    first = put_json(client, "mailing:api_recipient_list_member", payload, list_key, source_key)
    second = put_json(client, "mailing:api_recipient_list_member", payload, list_key, source_key)

    assert first.status_code == 200
    assert second.status_code == 200
    body = second.json()
    assert body["created"] is False
    assert body["recipient_list"]["key"] == list_key
    assert body["recipient_list"]["active_member_count"] == 1
    assert body["member"]["source_object_key"] == source_key
    assert body["member"]["email"] == "learner@example.com"
    assert Contact.objects.count() == 1
    assert set(RecipientList.objects.values_list("key", flat=True)) == {
        list_key,
        "ml-zoomcamp-2026:@e:@homework",
        "ml-zoomcamp-2026:@e",
        "ml-zoomcamp-2026",
        "<all>",
    }
    assert RecipientListMember.objects.count() == 5
    course_member = RecipientListMember.objects.get(recipient_list__key="ml-zoomcamp-2026")
    assert course_member.active is True
    assert course_member.source_object_key.startswith("cascade-contact:")
    assert course_member.metadata["membership_reasons"] == [
        {
            "list_key": list_key,
            "source_object_key": source_key,
        }
    ]

    get_response = client.get(
        reverse("mailing:api_recipient_list", args=[list_key]),
        {"audience": audience.slug, "client": api_client_record.slug},
        **auth_headers(),
    )
    assert get_response.status_code == 200
    assert get_response.json()["recipient_list"]["member_count"] == 1


def test_legacy_subscribe_if_missing_never_grants_consent(
    client, audience, api_client_record,
):
    unsubscribed = Contact.objects.create(email="leave-me@example.com", verified_at=timezone.now())
    existing = Subscription.objects.create(
        contact=unsubscribed,
        audience=audience,
        client=api_client_record,
        status=SubscriptionStatus.UNSUBSCRIBED,
    )
    globally_suppressed = Contact.objects.create(
        email="global-stop@example.com",
        verified_at=timezone.now(),
        global_unsubscribed_at=timezone.now(),
    )
    bounced = Contact.objects.create(
        email="hard-bounce@example.com",
        verified_at=timezone.now(),
        hard_bounced_at=timezone.now(),
    )
    complained = Contact.objects.create(
        email="complaint@example.com",
        verified_at=timezone.now(),
        complained_at=timezone.now(),
    )
    for key, email in [
        ("new-user", "new-user@example.com"),
        ("existing-optout", unsubscribed.email),
        ("global-optout", globally_suppressed.email),
        ("hard-bounce", bounced.email),
        ("complaint", complained.email),
    ]:
        response = put_json(
            client,
            "mailing:api_recipient_list_member",
            {
                "audience": audience.slug,
                "client": api_client_record.slug,
                "list": {"name": "AISHL snapshot"},
                "member": {
                    "email": email,
                    "status": "active",
                    "subscribe_if_missing": True,
                },
            },
            "aishl-test-snapshot",
            key,
        )
        assert response.status_code == 200

    created = Contact.objects.get(email="new-user@example.com")
    assert not Subscription.objects.filter(
        contact__in=[created, globally_suppressed, bounced, complained],
    ).exists()
    existing.refresh_from_db()
    assert existing.status == SubscriptionStatus.UNSUBSCRIBED
    globally_suppressed.refresh_from_db()
    assert globally_suppressed.global_unsubscribed_at is not None

    campaign = Campaign.objects.create(
        audience=audience,
        client=api_client_record,
        subject="AISHL test snapshot",
        status="draft",
        template_key="campaign-broadcast",
        recipient_list_key="aishl-test-snapshot",
        allow_unverified=True,
    )
    snapshot_campaign_recipients(campaign)
    by_email = {
        row.email: row
        for row in CampaignRecipient.objects.filter(campaign=campaign)
    }
    assert by_email["new-user@example.com"].skip_reason == CampaignRecipientSkipReason.SUPPRESSED
    assert by_email[unsubscribed.email].skip_reason == CampaignRecipientSkipReason.CLIENT_UNSUBSCRIBE
    assert by_email[globally_suppressed.email].skip_reason == CampaignRecipientSkipReason.GLOBAL_UNSUBSCRIBE
    assert by_email[bounced.email].skip_reason == CampaignRecipientSkipReason.HARD_BOUNCE
    assert by_email[complained.email].skip_reason == CampaignRecipientSkipReason.COMPLAINT



def test_recipient_list_members_endpoint_lists_scoped_members(client, audience, api_client_record):
    list_key = "ml-zoomcamp-2026:@e"
    payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "list": {"name": "ML Zoomcamp 2026 enrolled"},
        "member": {
            "email": "learner@example.com",
            "metadata": {"enrollment_id": 1},
        },
    }
    removed_payload = {
        **payload,
        "member": {
            "email": "removed@example.com",
            "metadata": {"enrollment_id": 2},
        },
    }
    assert put_json(client, "mailing:api_recipient_list_member", payload, list_key, "enrollment:1").status_code == 200
    assert put_json(client, "mailing:api_recipient_list_member", removed_payload, list_key, "enrollment:2").status_code == 200
    assert delete_json(
        client,
        "mailing:api_recipient_list_member",
        {"audience": audience.slug, "client": api_client_record.slug},
        list_key,
        "enrollment:2",
    ).status_code == 200

    active_response = client.get(
        reverse("mailing:api_recipient_list_members", args=[list_key]),
        {"audience": audience.slug, "client": api_client_record.slug},
        **auth_headers(),
    )
    all_response = client.get(
        reverse("mailing:api_recipient_list_members", args=[list_key]),
        {
            "audience": audience.slug,
            "client": api_client_record.slug,
            "include_removed": "true",
            "limit": "1",
        },
        **auth_headers(),
    )

    assert active_response.status_code == 200
    active_body = active_response.json()
    assert active_body["recipient_list"]["key"] == list_key
    assert active_body["count"] == 1
    assert active_body["has_more"] is False
    assert [member["source_object_key"] for member in active_body["members"]] == ["enrollment:1"]
    assert active_body["members"][0]["email"] == "learner@example.com"
    assert active_body["members"][0]["metadata"] == {"enrollment_id": 1}

    assert all_response.status_code == 200
    all_body = all_response.json()
    assert all_body["count"] == 1
    assert all_body["has_more"] is True
    assert all_body["members"][0]["source_object_key"] == "enrollment:1"


def test_recipient_list_reconcile_removes_cascaded_parent_reason(client, audience, api_client_record):
    list_key = "ml-zoomcamp-2026:@e:@homework:homework-1"
    payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "list": {
            "type": "homework_submitters",
            "name": "ML Zoomcamp 2026 Homework 1 submitters",
        },
        "members": [
            {
                "source_object_key": "homework-submission:1",
                "email": "learner@example.com",
                "metadata": {"submission_id": 1},
            }
        ],
    }
    bulk_response = client.post(
        reverse("mailing:api_recipient_list_bulk_upsert", args=[list_key]),
        data=payload,
        content_type="application/json",
        **auth_headers(),
    )
    assert bulk_response.status_code == 200

    reconcile_response = client.post(
        reverse("mailing:api_recipient_list_reconcile", args=[list_key]),
        data={**payload, "members": [], "remove_absent": True},
        content_type="application/json",
        **auth_headers(),
    )

    assert reconcile_response.status_code == 200
    assert reconcile_response.json()["removed_count"] == 1
    leaf_member = RecipientListMember.objects.get(recipient_list__key=list_key)
    course_member = RecipientListMember.objects.get(recipient_list__key="ml-zoomcamp-2026")
    assert leaf_member.active is False
    assert course_member.active is False
    assert course_member.metadata["membership_reasons"] == []


def test_recipient_list_reconcile_upserts_cascaded_parent_reason(client, audience, api_client_record):
    list_key = "ml-zoomcamp-2026:@e:@homework:homework-1"
    payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "list": {
            "type": "homework_submitters",
            "name": "ML Zoomcamp 2026 Homework 1 submitters",
        },
        "members": [
            {
                "source_object_key": "homework-submission:1",
                "email": "learner@example.com",
                "metadata": {"submission_id": 1},
            }
        ],
        "remove_absent": True,
    }

    response = client.post(
        reverse("mailing:api_recipient_list_reconcile", args=[list_key]),
        data=payload,
        content_type="application/json",
        **auth_headers(),
    )

    assert response.status_code == 200
    assert response.json()["upsert_count"] == 1
    assert response.json()["recipient_list"]["active_member_count"] == 1

    expected_ancestor_keys = [
        "ml-zoomcamp-2026:@e:@homework",
        "ml-zoomcamp-2026:@e",
        "ml-zoomcamp-2026",
        "<all>",
    ]
    for ancestor_key in expected_ancestor_keys:
        ancestor = RecipientList.objects.get(key=ancestor_key)
        member = RecipientListMember.objects.get(recipient_list=ancestor)
        assert ancestor.active_member_count == 1
        assert member.active is True
        assert member.source_object_key.startswith("cascade-contact:")
        assert member.metadata["membership_reasons"] == [
            {
                "list_key": list_key,
                "source_object_key": "homework-submission:1",
            }
        ]


def test_recipient_list_member_delete_removes_cascaded_parent_reason(client, audience, api_client_record):
    list_key = "ml-zoomcamp-2026:@e:@homework:homework-1"
    source_key = "homework-submission:1"
    payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "list": {
            "type": "homework_submitters",
            "name": "ML Zoomcamp 2026 Homework 1 submitters",
        },
        "member": {
            "email": "learner@example.com",
            "metadata": {"submission_id": 1},
        },
    }
    assert put_json(client, "mailing:api_recipient_list_member", payload, list_key, source_key).status_code == 200

    response = delete_json(
        client,
        "mailing:api_recipient_list_member",
        {"audience": audience.slug, "client": api_client_record.slug},
        list_key,
        source_key,
    )
    second_response = delete_json(
        client,
        "mailing:api_recipient_list_member",
        {"audience": audience.slug, "client": api_client_record.slug},
        list_key,
        source_key,
    )

    assert response.status_code == 200
    assert response.json()["removed"] is True
    assert response.json()["member"]["status"] == "removed"
    assert second_response.status_code == 200
    assert second_response.json()["removed"] is False
    leaf_member = RecipientListMember.objects.get(recipient_list__key=list_key)
    course_member = RecipientListMember.objects.get(recipient_list__key="ml-zoomcamp-2026")
    assert leaf_member.active is False
    assert course_member.active is False
    assert course_member.metadata["membership_reasons"] == []


def test_parent_membership_removal_preserves_active_child_cascade_reason(client, audience, api_client_record):
    parent_key = "ml-zoomcamp-2026"
    child_key = "ml-zoomcamp-2026:@e:@homework:homework-1"
    registration_key = "registration:1"
    submission_key = "homework-submission:1"
    parent_payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "list": {
            "type": "registrants",
            "name": "ML Zoomcamp 2026 registrants",
        },
        "member": {
            "source_object_key": registration_key,
            "email": "learner@example.com",
            "metadata": {"registration_id": 1},
        },
    }
    child_payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "list": {
            "type": "homework_submitters",
            "name": "Homework 1 submitters",
        },
        "member": {
            "source_object_key": submission_key,
            "email": "learner@example.com",
            "metadata": {"submission_id": 1},
        },
    }

    assert put_json(client, "mailing:api_recipient_list_member", parent_payload, parent_key, registration_key).status_code == 200
    assert put_json(client, "mailing:api_recipient_list_member", child_payload, child_key, submission_key).status_code == 200

    remove_payload = parent_payload | {
        "member": parent_payload["member"] | {"status": "removed"}
    }
    response = put_json(client, "mailing:api_recipient_list_member", remove_payload, parent_key, registration_key)

    assert response.status_code == 200
    parent_member = RecipientListMember.objects.get(recipient_list__key=parent_key)
    assert parent_member.active is True
    assert parent_member.removed_at is None
    assert parent_member.metadata["membership_reasons"] == [
        {
            "list_key": child_key,
            "source_object_key": submission_key,
        }
    ]


def test_parent_membership_delete_preserves_active_child_cascade_reason(client, audience, api_client_record):
    parent_key = "ml-zoomcamp-2026"
    child_key = "ml-zoomcamp-2026:@e:@homework:homework-1"
    registration_key = "registration:1"
    submission_key = "homework-submission:1"
    parent_payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "list": {
            "type": "registrants",
            "name": "ML Zoomcamp 2026 registrants",
        },
        "member": {
            "email": "learner@example.com",
            "metadata": {"registration_id": 1},
        },
    }
    child_payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "list": {
            "type": "homework_submitters",
            "name": "Homework 1 submitters",
        },
        "member": {
            "email": "learner@example.com",
            "metadata": {"submission_id": 1},
        },
    }

    assert put_json(client, "mailing:api_recipient_list_member", parent_payload, parent_key, registration_key).status_code == 200
    assert put_json(client, "mailing:api_recipient_list_member", child_payload, child_key, submission_key).status_code == 200

    response = delete_json(
        client,
        "mailing:api_recipient_list_member",
        {"audience": audience.slug, "client": api_client_record.slug},
        parent_key,
        registration_key,
    )

    assert response.status_code == 200
    assert response.json()["removed"] is True
    parent_member = RecipientListMember.objects.get(recipient_list__key=parent_key)
    assert parent_member.active is True
    assert parent_member.removed_at is None
    assert parent_member.metadata["membership_reasons"] == [
        {
            "list_key": child_key,
            "source_object_key": submission_key,
        }
    ]


def test_child_membership_removal_preserves_explicit_parent_membership(client, audience, api_client_record):
    parent_key = "ml-zoomcamp-2026"
    child_key = "ml-zoomcamp-2026:@e:@homework:homework-1"
    registration_key = "registration:1"
    submission_key = "homework-submission:1"
    parent_payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "list": {
            "type": "registrants",
            "name": "ML Zoomcamp 2026 registrants",
        },
        "member": {
            "source_object_key": registration_key,
            "email": "learner@example.com",
            "metadata": {"registration_id": 1},
        },
    }
    child_payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "list": {
            "type": "homework_submitters",
            "name": "Homework 1 submitters",
        },
        "member": {
            "source_object_key": submission_key,
            "email": "learner@example.com",
            "metadata": {"submission_id": 1},
        },
    }

    assert put_json(client, "mailing:api_recipient_list_member", parent_payload, parent_key, registration_key).status_code == 200
    assert put_json(client, "mailing:api_recipient_list_member", child_payload, child_key, submission_key).status_code == 200

    remove_payload = child_payload | {
        "member": child_payload["member"] | {"status": "removed"}
    }
    response = put_json(client, "mailing:api_recipient_list_member", remove_payload, child_key, submission_key)

    assert response.status_code == 200
    parent_member = RecipientListMember.objects.get(recipient_list__key=parent_key)
    child_member = RecipientListMember.objects.get(recipient_list__key=child_key)
    assert child_member.active is False
    assert parent_member.active is True
    assert parent_member.source_object_key == registration_key
    assert parent_member.metadata["membership_reasons"] == []


def test_missing_recipient_list_member_delete_is_idempotent(client, audience, api_client_record):
    response = delete_json(
        client,
        "mailing:api_recipient_list_member",
        {"audience": audience.slug, "client": api_client_record.slug},
        "ml-zoomcamp-2026:@e",
        "enrollment:1",
    )

    assert response.status_code == 200
    body = response.json()
    assert body["removed"] is False
    assert body["recipient_list"]["key"] == "ml-zoomcamp-2026:@e"
    assert body["member"]["source_object_key"] == "enrollment:1"
    assert body["member"]["status"] == "removed"
    assert RecipientList.objects.count() == 0
    assert RecipientListMember.objects.count() == 0


def test_recipient_list_keys_are_scoped_to_authenticated_client(
    client,
    audience,
    api_client_record,
    other_audience,
    other_client,
):
    list_key = "course-registrants:ml-zoomcamp-2026"
    payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "type": "registrants",
        "name": "ML Zoomcamp 2026 registrants",
    }
    other_payload = {
        "audience": other_audience.slug,
        "client": other_client.slug,
        "type": "registrants",
        "name": "Other registrants",
    }

    response = put_json(client, "mailing:api_recipient_list", payload, list_key)
    other_response = put_json(client, "mailing:api_recipient_list", other_payload, list_key, raw_key="other-key")

    assert response.status_code == 200
    assert other_response.status_code == 200
    assert RecipientList.objects.filter(key=list_key).count() == 2


def test_recipient_list_bulk_upsert_and_reconcile(client, audience, api_client_record):
    list_key = "course-registrants:ml-zoomcamp-2026"
    dry_run_key = "course-registrants:dry-run"
    base_payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "list": {
            "type": "registrants",
            "name": "ML Zoomcamp 2026 registrants",
        },
        "members": [
            {
                "source_object_key": "registration:1",
                "email": "one@example.com",
                "metadata": {"user_id": 1},
            },
            {
                "source_object_key": "registration:2",
                "email": "two@example.com",
                "metadata": {"user_id": 2},
            },
        ],
    }

    dry_run_response = client.post(
        reverse("mailing:api_recipient_list_reconcile", args=[dry_run_key]),
        data={**base_payload, "dry_run": True},
        content_type="application/json",
        **auth_headers(),
    )
    assert dry_run_response.status_code == 200
    assert dry_run_response.json()["dry_run"] is True
    assert RecipientList.objects.filter(key=dry_run_key).exists() is False

    bulk_response = client.post(
        reverse("mailing:api_recipient_list_bulk_upsert", args=[list_key]),
        data=base_payload,
        content_type="application/json",
        **auth_headers(),
    )
    assert bulk_response.status_code == 200
    assert bulk_response.json()["created_count"] == 2

    reconcile_payload = {
        **base_payload,
        "members": [base_payload["members"][0]],
        "remove_absent": True,
    }
    reconcile_response = client.post(
        reverse("mailing:api_recipient_list_reconcile", args=[list_key]),
        data=reconcile_payload,
        content_type="application/json",
        **auth_headers(),
    )

    assert reconcile_response.status_code == 200
    body = reconcile_response.json()
    assert body["removed_count"] == 1
    assert body["recipient_list"]["member_count"] == 2
    assert body["recipient_list"]["active_member_count"] == 1
    assert RecipientListMember.objects.get(source_object_key="registration:1").active is True
    removed = RecipientListMember.objects.get(source_object_key="registration:2")
    assert removed.active is False
    assert removed.removed_at is not None


def test_recipient_list_bulk_remove_validation_and_missing_list(client, audience, api_client_record):
    list_key = "course-waitlist:ml-zoomcamp-2026"
    url = reverse("mailing:api_recipient_list_bulk_remove", args=[list_key])
    base = {"audience": audience.slug, "client": api_client_record.slug}

    assert client.post(url, data={**base, "source_object_keys": []}, content_type="application/json", **auth_headers()).status_code == 400
    assert client.post(url, data={**base, "source_object_keys": "reg:1"}, content_type="application/json", **auth_headers()).status_code == 400
    too_many = [f"reg:{i}" for i in range(101)]
    too_many_resp = client.post(
        url,
        data={**base, "source_object_keys": too_many},
        content_type="application/json",
        **auth_headers(),
    )
    assert too_many_resp.status_code == 400
    assert too_many_resp.json()["error"]["fields"]["source_object_keys"] == "too_many"

    missing_resp = client.post(
        url,
        data={**base, "source_object_keys": ["reg:1", "reg:1", "reg:2"]},
        content_type="application/json",
        **auth_headers(),
    )
    assert missing_resp.status_code == 200
    body = missing_resp.json()
    assert body["requested_count"] == 3
    assert body["unique_count"] == 2
    assert body["removed_count"] == 0
    assert body["already_removed_count"] == 0
    assert body["absent_count"] == 2
    assert body["retained_active_count"] == 0
    assert RecipientList.objects.filter(key=list_key).exists() is False


def test_recipient_list_bulk_remove_validates_all_keys_before_mutation_and_isolates_scope(
    client,
    audience,
    api_client_record,
    other_audience,
    other_client,
):
    list_key = "course-waitlist:ml-zoomcamp-2026"
    assert put_json(
        client,
        "mailing:api_recipient_list_member",
        {
            "audience": audience.slug,
            "client": api_client_record.slug,
            "list": {"type": "custom", "name": "Waitlist"},
            "member": {"email": "one@example.com"},
        },
        list_key,
        "reg:1",
    ).status_code == 200
    assert put_json(
        client,
        "mailing:api_recipient_list_member",
        {
            "audience": other_audience.slug,
            "client": other_client.slug,
            "list": {"type": "custom", "name": "Other Waitlist"},
            "member": {"email": "other@example.com"},
        },
        list_key,
        "reg:1",
        raw_key="other-key",
    ).status_code == 200

    url = reverse("mailing:api_recipient_list_bulk_remove", args=[list_key])
    bad_key_resp = client.post(
        url,
        data={
            "audience": audience.slug,
            "client": api_client_record.slug,
            "source_object_keys": ["reg:1", "bad/key"],
        },
        content_type="application/json",
        **auth_headers(),
    )
    assert bad_key_resp.status_code == 400
    assert RecipientListMember.objects.get(recipient_list__client=api_client_record, source_object_key="reg:1").active is True

    wrong_scope_resp = client.post(
        url,
        data={
            "audience": other_audience.slug,
            "client": other_client.slug,
            "source_object_keys": ["reg:1"],
        },
        content_type="application/json",
        **auth_headers(),
    )
    assert wrong_scope_resp.status_code == 403
    assert RecipientListMember.objects.get(recipient_list__client=other_client, source_object_key="reg:1").active is True


def test_recipient_list_bulk_remove_retry_safe_preserves_unrelated_and_consent(client, audience, api_client_record):
    list_key = "course-waitlist:ml-zoomcamp-2026"
    bulk_upsert_url = reverse("mailing:api_recipient_list_bulk_upsert", args=[list_key])
    assert client.post(
        bulk_upsert_url,
        data={
            "audience": audience.slug,
            "client": api_client_record.slug,
            "list": {"type": "custom", "name": "Waitlist"},
            "members": [
                {"source_object_key": "reg:1", "email": "one@example.com"},
                {"source_object_key": "reg:2", "email": "two@example.com", "status": "removed"},
                {"source_object_key": "reg:keep", "email": "keep@example.com"},
            ],
        },
        content_type="application/json",
        **auth_headers(),
    ).status_code == 200

    contact_one = Contact.objects.get(email="one@example.com")
    sub = Subscription.objects.create(
        contact=contact_one,
        audience=audience,
        client=api_client_record,
        status=SubscriptionStatus.UNSUBSCRIBED,
    )

    url = reverse("mailing:api_recipient_list_bulk_remove", args=[list_key])
    payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "source_object_keys": ["reg:1", "reg:1", "reg:2", "reg:missing"],
    }
    first_resp = client.post(url, data=payload, content_type="application/json", **auth_headers())
    assert first_resp.status_code == 200
    first_body = first_resp.json()
    assert first_body["requested_count"] == 4
    assert first_body["unique_count"] == 3
    assert first_body["removed_count"] == 1
    assert first_body["already_removed_count"] == 1
    assert first_body["absent_count"] == 1
    assert first_body["retained_active_count"] == 0
    assert first_body["recipient_list"]["member_count"] == 3
    assert first_body["recipient_list"]["active_member_count"] == 1

    assert RecipientListMember.objects.get(recipient_list__key=list_key, source_object_key="reg:keep").active is True
    sub.refresh_from_db()
    assert sub.status == SubscriptionStatus.UNSUBSCRIBED
    assert TransactionalMessage.objects.count() == 0

    retry_resp = client.post(url, data=payload, content_type="application/json", **auth_headers())
    assert retry_resp.status_code == 200
    retry_body = retry_resp.json()
    assert retry_body["removed_count"] == 0
    assert retry_body["already_removed_count"] == 2
    assert retry_body["absent_count"] == 1
    assert retry_body["retained_active_count"] == 0
    assert retry_body["recipient_list"]["active_member_count"] == 1


def test_recipient_list_bulk_remove_preserves_inherited_reasons_and_deduplicates_count_refreshes(
    client,
    audience,
    api_client_record,
    monkeypatch,
):
    parent_key = "ml-zoomcamp-2026"
    child_hw_key = "ml-zoomcamp-2026:@e:@homework:homework-1"
    child_proj_key = "ml-zoomcamp-2026:@e:@project:project-1"

    assert client.post(
        reverse("mailing:api_recipient_list_bulk_upsert", args=[parent_key]),
        data={
            "audience": audience.slug,
            "client": api_client_record.slug,
            "list": {"type": "registrants", "name": "ML Zoomcamp 2026"},
            "members": [
                {"source_object_key": "reg:1", "email": "inherited-hw@example.com", "metadata": {"waitlist": True}},
                {"source_object_key": "reg:2", "email": "inherited-proj@example.com", "metadata": {"waitlist": True}},
                {"source_object_key": "reg:3", "email": "direct-only@example.com", "metadata": {"waitlist": True}},
                {"source_object_key": "reg:4", "email": "stay@example.com", "metadata": {"waitlist": True}},
            ],
        },
        content_type="application/json",
        **auth_headers(),
    ).status_code == 200

    assert put_json(
        client,
        "mailing:api_recipient_list_member",
        {
            "audience": audience.slug,
            "client": api_client_record.slug,
            "list": {"type": "homework_submitters", "name": "HW1"},
            "member": {"email": "inherited-hw@example.com", "metadata": {"submission_id": 1}},
        },
        child_hw_key,
        "hw:1",
    ).status_code == 200
    assert put_json(
        client,
        "mailing:api_recipient_list_member",
        {
            "audience": audience.slug,
            "client": api_client_record.slug,
            "list": {"type": "project_submitters", "name": "Proj1"},
            "member": {"email": "inherited-proj@example.com", "metadata": {"submission_id": 2}},
        },
        child_proj_key,
        "proj:2",
    ).status_code == 200

    refresh_calls = []
    original_refresh = rl_service.refresh_recipient_list_counts

    def spy_refresh(recipient_list):
        refresh_calls.append(recipient_list.key)
        return original_refresh(recipient_list)

    monkeypatch.setattr(rl_service, "refresh_recipient_list_counts", spy_refresh)

    resp = client.post(
        reverse("mailing:api_recipient_list_bulk_remove", args=[parent_key]),
        data={
            "audience": audience.slug,
            "client": api_client_record.slug,
            "source_object_keys": ["reg:1", "reg:2", "reg:3"],
        },
        content_type="application/json",
        **auth_headers(),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["removed_count"] == 3
    assert body["retained_active_count"] == 2
    assert body["recipient_list"]["member_count"] == 4
    assert body["recipient_list"]["active_member_count"] == 3

    # Touched lists: parent_key and <all>, each refreshed once despite 3 removals.
    assert sorted(refresh_calls) == ["<all>", parent_key]

    m1 = RecipientListMember.objects.get(recipient_list__key=parent_key, source_object_key="reg:1")
    assert m1.active is True
    assert m1.metadata == {"membership_reasons": [{"list_key": child_hw_key, "source_object_key": "hw:1"}]}

    m2 = RecipientListMember.objects.get(recipient_list__key=parent_key, source_object_key="reg:2")
    assert m2.active is True
    assert m2.metadata == {"membership_reasons": [{"list_key": child_proj_key, "source_object_key": "proj:2"}]}

    m3 = RecipientListMember.objects.get(recipient_list__key=parent_key, source_object_key="reg:3")
    assert m3.active is False
    assert m3.removed_at is not None

    root_list = RecipientList.objects.get(key="<all>", client=api_client_record, audience=audience)
    assert root_list.active_member_count == 3


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="requires PostgreSQL row locks")
@pytest.mark.parametrize("child_first", [True, False], ids=["child-first", "bulk-first"])
def test_recipient_list_bulk_remove_serializes_with_child_cascade(audience, api_client_record, child_first):
    parent_key = "course"
    enrollment_key = "course:enrollment"
    homework_key = "course:homework"
    scope = {"audience": audience.slug, "client": api_client_record.slug}
    member_data = {"email": "concurrent@example.com"}

    def upsert(list_key, source_key, member):
        return rl_service.upsert_recipient_list_member_for_client(
            list_key, source_key, scope | {"member": member}, api_client_record
        )

    def add_homework():
        return upsert(homework_key, "hw:1", member_data)

    def bulk_remove():
        return rl_service.bulk_remove_recipient_list_members_for_client(
            parent_key, scope | {"source_object_keys": ["reg:1"]}, api_client_record
        )

    upsert(parent_key, "reg:1", member_data | {"metadata": {"waitlist": True}})
    upsert(enrollment_key, "enrolled:1", member_data)

    first, second = (add_homework, bulk_remove) if child_first else (bulk_remove, add_homework)
    first_ready = Queue()
    second_ready = Queue()
    release_first = Event()

    def run_first():
        try:
            with transaction.atomic():
                result = first()
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    first_ready.put(cursor.fetchone()[0])
                assert release_first.wait(15)
            return result
        finally:
            connections.close_all()

    def run_second():
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '15s'")
                    cursor.execute("SELECT pg_backend_pid()")
                    second_ready.put(cursor.fetchone()[0])
                return second()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        first_result = workers.submit(run_first)
        try:
            first_pid = first_ready.get(timeout=10)
            second_result = workers.submit(run_second)
            second_pid = second_ready.get(timeout=10)
            deadline = monotonic() + 10
            with connection.cursor() as cursor:
                while monotonic() < deadline:
                    cursor.execute("SELECT pg_blocking_pids(%s)", [second_pid])
                    if first_pid in cursor.fetchone()[0]:
                        break
                    sleep(0.01)
                else:
                    pytest.fail("The second membership write did not wait for the first")
        finally:
            release_first.set()
        bulk_result = (second_result if child_first else first_result).result()
        (first_result if child_first else second_result).result()

    assert bulk_result["removed_count"] == 1
    assert bulk_result["retained_active_count"] == 1
    parent = RecipientList.objects.get(key=parent_key)
    member = parent.members.get(source_object_key="reg:1")
    assert member.active
    assert member.removed_at is None
    assert member.metadata == {
        "membership_reasons": [
            {"list_key": enrollment_key, "source_object_key": "enrolled:1"},
            {"list_key": homework_key, "source_object_key": "hw:1"},
        ],
    }
    assert parent.member_count == parent.active_member_count == 1

    root_list = RecipientList.objects.get(key="<all>", client=api_client_record, audience=audience)
    assert root_list.member_count == root_list.active_member_count == 1


def test_recipient_list_import_job_fetches_jsonl_and_updates_members(
    client,
    audience,
    api_client_record,
    monkeypatch,
):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self, _size):
            return b"\n".join(
                [
                    b'{"source_object_key":"registration:1","email":"one@example.com","metadata":{"user_id":1}}',
                    b'{"source_object_key":"registration:2","email":"two@example.com","metadata":{"user_id":2}}',
                ]
            )

    monkeypatch.setattr("mailing.services.recipient_lists.safe_urlopen", lambda *args, **kwargs: FakeResponse())
    list_key = "ml-zoomcamp-2026:@e"
    payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "source_url": "https://storage.example.com/import.jsonl?signature=abc",
        "idempotency_key": "cmp-import-1",
        "list": {
            "name": "ML Zoomcamp enrolled",
            "metadata": {"course_slug": "ml-zoomcamp-2026"},
        },
    }

    response = client.post(
        reverse("mailing:api_recipient_list_imports", args=[list_key]),
        data=payload,
        content_type="application/json",
        **auth_headers(),
    )
    replay = client.post(
        reverse("mailing:api_recipient_list_imports", args=[list_key]),
        data=payload,
        content_type="application/json",
        **auth_headers(),
    )

    assert response.status_code == 202
    assert replay.status_code == 200
    body = response.json()
    job_id = body["import_job"]["id"]
    assert body["created"] is True
    assert replay.json()["created"] is False
    assert replay.json()["import_job"]["id"] == job_id
    assert body["import_job"]["status"] == RecipientListImportJobStatus.PENDING

    job = process_recipient_list_import_job(job_id)

    assert job.status == RecipientListImportJobStatus.SUCCEEDED
    assert job.row_count == 2
    assert job.created_count == 2
    assert job.content_sha256
    assert RecipientList.objects.get(key=list_key).active_member_count == 2
    assert set(RecipientListMember.objects.filter(recipient_list__key=list_key).values_list("email", flat=True)) == {
        "one@example.com",
        "two@example.com",
    }

    detail = client.get(
        reverse("mailing:api_recipient_list_import", args=[list_key, job_id]),
        {"audience": audience.slug, "client": api_client_record.slug},
        **auth_headers(),
    )

    assert detail.status_code == 200
    detail_job = detail.json()["import_job"]
    assert detail_job["status"] == RecipientListImportJobStatus.SUCCEEDED
    assert detail_job["recipient_list"]["active_member_count"] == 2


def test_recipient_list_import_job_records_bad_rows_without_writes(
    client,
    audience,
    api_client_record,
    monkeypatch,
):
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self, _size):
            return b'{"source_object_key":"registration:1","email":"not-an-email"}'

    monkeypatch.setattr("mailing.services.recipient_lists.safe_urlopen", lambda *args, **kwargs: FakeResponse())
    list_key = "ml-zoomcamp-2026:@e"
    payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "source_url": "https://storage.example.com/import.jsonl",
    }

    response = client.post(
        reverse("mailing:api_recipient_list_imports", args=[list_key]),
        data=payload,
        content_type="application/json",
        **auth_headers(),
    )
    job = process_recipient_list_import_job(response.json()["import_job"]["id"])

    assert job.status == RecipientListImportJobStatus.FAILED
    assert job.failed_count == 1
    assert job.failed_rows[0]["line"] == 1
    assert RecipientListImportJob.objects.count() == 1
    assert RecipientList.objects.filter(key=list_key).exists() is False


def test_recipient_list_import_rejects_http_and_private_fetch_targets(
    client,
    audience,
    api_client_record,
):
    list_key = "ssrf-import"
    common_payload = {
        "audience": audience.slug,
        "client": api_client_record.slug,
        "list": {"name": "SSRF test"},
    }
    response = client.post(
        reverse("mailing:api_recipient_list_imports", args=[list_key]),
        data={**common_payload, "source_url": "http://127.0.0.1:8000/health/ready"},
        content_type="application/json",
        **auth_headers(),
    )

    assert response.status_code == 400
    assert response.json()["error"]["fields"]["source_url"] == "invalid"
    assert RecipientListImportJob.objects.count() == 0

    private_response = client.post(
        reverse("mailing:api_recipient_list_imports", args=[list_key]),
        data={**common_payload, "source_url": "https://127.0.0.1:8000/health/ready"},
        content_type="application/json",
        **auth_headers(),
    )
    assert private_response.status_code == 202
    job = process_recipient_list_import_job(private_response.json()["import_job"]["id"])

    assert job.status == RecipientListImportJobStatus.FAILED
    assert job.error == "fetch_failed: non_public_address"


def test_recipient_list_import_worker_command_processes_one_batch():
    out = StringIO()

    call_command("process_recipient_list_imports", "--once", stdout=out)

    assert "processed=0 succeeded=0 failed=0" in out.getvalue()


def test_contact_upsert_accepts_validation_and_suppression_inputs_idempotently(client, audience, api_client_record):
    payload = {
        "email": "person@example.com",
        "audience": audience.slug,
        "client": api_client_record.slug,
        "status": SubscriptionStatus.SUBSCRIBED,
        "verified": True,
        "email_validation": {
            "status": EmailValidationStatus.EXTERNALLY_VALIDATED,
            "reason": "provider hygiene import",
        },
        "suppression": {
            "global_unsubscribed": False,
            "hard_bounced": False,
            "complained": False,
        },
    }

    first = post_json(client, "mailing:api_contacts", payload)
    second = post_json(client, "mailing:api_contacts", payload)

    contact = Contact.objects.get()
    assert first.status_code == 200
    assert second.status_code == 200
    assert contact.email_validation_status == EmailValidationStatus.EXTERNALLY_VALIDATED
    assert contact.email_validation_reason == "provider hygiene import"
    assert contact.email_validated_at is not None
    assert contact.global_unsubscribed_at is None
    assert second.json()["contact_id"] == contact.id
    assert second.json()["email_validation"]["status"] == EmailValidationStatus.EXTERNALLY_VALIDATED
    assert Contact.objects.count() == 1
    assert Subscription.objects.count() == 1


def test_contact_sync_cannot_clear_suppressions(client, audience, api_client_record):
    scope = {"email": "stop@example.com", "audience": audience.slug, "client": api_client_record.slug}
    keys = ("global_unsubscribed", "hard_bounced", "complained")
    first = None
    for value in (True, True, False):
        response = post_json(client, "mailing:api_contacts", scope | {"suppression": dict.fromkeys(keys, value)})
        assert response.status_code == 200
        contact = Contact.objects.get()
        stamps = tuple(getattr(contact, key + "_at") for key in keys)
        assert all(stamps)
        if first is None:
            first = stamps
        assert stamps == first


def test_contact_preferences_api_reads_defaults_and_updates_categories(client, audience, api_client_record):
    get_response = client.get(
        reverse("mailing:api_contact_preferences"),
        {
            "email": "Learner@Example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "category_tags": "submission-results,deadline-reminders,course-updates",
        },
        **auth_headers(),
    )

    assert get_response.status_code == 200
    assert get_response.json()["categories"] == [
        {"tag": "submission-results", "label": "Submission Results", "enabled": True},
        {"tag": "deadline-reminders", "label": "Deadline Reminders", "enabled": True},
        {"tag": "course-updates", "label": "Course Updates", "enabled": True},
    ]

    put_response = put_json(
        client,
        "mailing:api_contact_preferences",
        {
            "email": "Learner@Example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "categories": [
                {
                    "tag": "submission-results",
                    "label": "Homework and project submissions",
                    "enabled": False,
                },
                {
                    "tag": "deadline-reminders",
                    "label": "Deadline reminders",
                    "enabled": True,
                },
            ],
        },
    )

    assert put_response.status_code == 200
    assert put_response.json()["email"] == "learner@example.com"
    assert put_response.json()["categories"] == [
        {
            "tag": "submission-results",
            "label": "Homework and project submissions",
            "enabled": False,
        },
        {
            "tag": "deadline-reminders",
            "label": "Deadline reminders",
            "enabled": True,
        },
    ]
    assert Contact.objects.get().normalized_email == "learner@example.com"
    assert CategoryPreference.objects.filter(enabled=False, tag="submission-results").exists()


def test_contact_preferences_expose_audience_unsubscribe_without_client_row(client, audience, api_client_record):
    gone = Contact.objects.create(email="gone@example.com")
    Subscription.objects.create(
        contact=gone, audience=audience, client=None, status=SubscriptionStatus.UNSUBSCRIBED
    )
    Contact.objects.create(email="fresh@example.com")

    def read(email):
        response = client.get(
            reverse("mailing:api_contact_preferences"),
            {"email": email, "audience": audience.slug, "client": api_client_record.slug},
            **auth_headers(),
        )
        assert response.status_code == 200
        return response.json()

    assert read("gone@example.com")["audience_unsubscribed"] is True
    assert read("fresh@example.com")["audience_unsubscribed"] is False
    assert read("nobody@example.com")["audience_unsubscribed"] is False
    assert read("gone@example.com")["client_unsubscribed"] is False
    assert not Subscription.objects.filter(client=api_client_record).exists()
    Subscription.objects.create(
        contact=gone, audience=audience, client=api_client_record, status=SubscriptionStatus.UNSUBSCRIBED
    )
    assert read("gone@example.com")["client_unsubscribed"] is True


def test_batch_preferences_match_single_reads_without_writes(
    client, audience, api_client_record, other_audience, other_client, django_assert_max_num_queries
):
    now = timezone.now()
    suppressed = Contact.objects.create(
        email="suppressed@example.com",
        global_unsubscribed_at=now,
        hard_bounced_at=now,
        complained_at=now,
    )
    audience_opt_out = Contact.objects.create(email="audience@example.com")
    client_opt_out = Contact.objects.create(email="client@example.com")
    foreign_opt_out = Contact.objects.create(email="foreign@example.com")
    other_local_client = Client.objects.create(organization=audience.organization, slug="other-local")
    for contact, opt_out_audience, opt_out_client in (
        (audience_opt_out, audience, None),
        (client_opt_out, audience, api_client_record),
        (foreign_opt_out, other_audience, None),
        (foreign_opt_out, audience, other_local_client),
    ):
        Subscription.objects.create(
            contact=contact, audience=opt_out_audience, client=opt_out_client,
            status=SubscriptionStatus.UNSUBSCRIBED,
        )
    for contact, preference_audience, preference_client in (
        (client_opt_out, audience, api_client_record),
        (foreign_opt_out, other_audience, other_client),
        (foreign_opt_out, audience, other_local_client),
    ):
        CategoryPreference.objects.create(
            contact=contact, audience=preference_audience, client=preference_client,
            tag="newsletter", enabled=False,
        )

    scope = {"audience": audience.slug, "client": api_client_record.slug}
    emails = [
        suppressed.email, audience_opt_out.email, client_opt_out.email,
        foreign_opt_out.email, "unknown@example.com", "  CLIENT@Example.COM  ",
    ]
    with django_assert_max_num_queries(11):
        response = post_json(
            client, "mailing:api_contact_preferences_batch", {**scope, "emails": emails * 16},
        )

    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    expected = []
    for email in emails:
        single = client.get(
            reverse("mailing:api_contact_preferences"),
            {**scope, "email": email, "category_tags": "newsletter"},
            **auth_headers(),
        )
        assert single.status_code == 200
        expected.append(single.json())

    results = response.json()["results"]
    assert results == expected * 16
    assert results[0]["suppression_reasons"] == ["global_unsubscribed", "hard_bounce", "complaint"]
    assert results[1]["audience_unsubscribed"] is True
    assert results[1]["client_unsubscribed"] is False
    assert results[2]["client_unsubscribed"] is True
    assert results[2]["categories"][0]["enabled"] is False
    assert results[3]["audience_unsubscribed"] is False
    assert results[3]["client_unsubscribed"] is False
    assert results[3]["categories"][0]["enabled"] is True
    assert results[4]["categories"][0]["enabled"] is True
    assert Contact.objects.count() == 4
    assert Subscription.objects.count() == 4
    assert CategoryPreference.objects.count() == 3
    assert not EmailEvent.objects.exists()


def test_batch_preferences_requires_client_auth_and_scope(
    client, audience, api_client_record, other_client, other_org
):
    foreign_only = Audience.objects.create(organization=other_org, slug="foreign-only")
    url_name = "mailing:api_contact_preferences_batch"
    url = reverse(url_name)
    scope = {"audience": audience.slug, "client": api_client_record.slug}
    payload = {**scope, "emails": ["synthetic@example.com"]}

    assert client.post(url, payload, content_type="application/json").status_code == 401
    assert post_json(client, url_name, payload, "relay_admin_invalid").status_code == 401
    assert post_json(client, url_name, payload, "other-key").status_code == 403
    foreign = post_json(client, url_name, {**payload, "audience": foreign_only.slug})
    assert foreign.status_code == 400
    assert foreign.json()["error"]["fields"] == {"audience": "not_found"}
    assert client.get(url, **auth_headers()).status_code == 405


def test_batch_preferences_rejects_bad_input_without_echoing_addresses(client, audience, api_client_record):
    url_name = "mailing:api_contact_preferences_batch"
    url = reverse(url_name)
    scope = {"audience": audience.slug, "client": api_client_record.slug}
    address = "synthetic@example.com"
    for fields, error_field in (
        ({"emails": address}, "emails"),
        ({"emails": []}, "emails"),
        ({"emails": [address] * 101}, "emails"),
        ({"emails": [address, "synthetic@example.invalid invalid"]}, "emails.1"),
        ({"emails": [address], "category_tags": ["tag"] * 21}, "category_tags"),
        ({"emails": [address], "category_tags": ["bad tag"]}, "category_tags"),
    ):
        response = post_json(client, url_name, {**scope, **fields})
        assert response.status_code == 400
        assert error_field in response.json()["error"]["fields"]
        assert b"synthetic@" not in response.content

    for body, status in ((b"\xff", 400), (b" " * (48 * 1024 + 1), 413)):
        response = client.post(url, body, content_type="application/json", **auth_headers())
        assert response.status_code == status


def test_batch_preferences_rate_limits_per_client(client, audience, api_client_record, other_client, monkeypatch):
    monkeypatch.setattr(views, "cache", LocMemCache("test-batch-preference-limiter", {}))
    monkeypatch.setattr(views, "CONTACT_PREFERENCE_BATCH_REQUESTS_PER_MINUTE", 1)
    now = timezone.now().replace(second=15)
    monkeypatch.setattr(views.timezone, "now", lambda: now)
    url_name = "mailing:api_contact_preferences_batch"
    payload = {"audience": audience.slug, "client": api_client_record.slug, "emails": ["synthetic@example.com"]}
    assert post_json(client, url_name, payload).status_code == 200
    blocked = post_json(client, url_name, payload)
    assert blocked.status_code == 429
    assert blocked["Retry-After"] == "45"

    other_audience = Audience.objects.create(organization=other_client.organization, slug="secondary")
    other_payload = {**payload, "audience": other_audience.slug, "client": other_client.slug}
    assert post_json(client, url_name, other_payload, "other-key").status_code == 200


def test_contact_preferences_reject_enabling_suppressed_contact(client, audience, api_client_record):
    contact = Contact.objects.create(email="suppressed@example.com", hard_bounced_at=timezone.now())

    response = put_json(
        client,
        "mailing:api_contact_preferences",
        {
            "email": contact.email,
            "audience": audience.slug,
            "client": api_client_record.slug,
            "categories": [
                {
                    "tag": "course-updates",
                    "label": "Course updates",
                    "enabled": True,
                }
            ],
        },
    )

    assert response.status_code == 409
    assert response.json()["error"]["fields"] == {
        "categories": "suppressed_contact_cannot_be_enabled",
    }


def test_contact_erase_deletes_live_state_and_anonymizes_history(client, audience, api_client_record):
    contact = Contact.objects.create(
        email="person@example.com",
        verified_at=timezone.now(),
        email_validation_status=EmailValidationStatus.EXTERNALLY_VALIDATED,
        email_validated_at=timezone.now(),
        global_unsubscribed_at=timezone.now(),
        hard_bounced_at=timezone.now(),
        complained_at=timezone.now(),
    )
    Subscription.objects.create(
        contact=contact,
        audience=audience,
        client=api_client_record,
        status=SubscriptionStatus.SUBSCRIBED,
    )
    CategoryPreference.objects.create(
        contact=contact,
        audience=audience,
        client=api_client_record,
        tag="course-updates",
        enabled=False,
    )
    tag = Tag.objects.create(audience=audience, name="Learner", slug="learner")
    ContactTag.objects.create(contact=contact, tag=tag)
    ContactSourceMetadata.objects.create(
        contact=contact,
        audience=audience,
        client=api_client_record,
        source="cmp",
        external_id="user:42",
        metadata={"email": "person@example.com"},
    )
    recipient_list = RecipientList.objects.create(
        audience=audience,
        client=api_client_record,
        key="ml-zoomcamp-2026",
        name="ML Zoomcamp 2026",
    )
    RecipientListMember.objects.create(
        recipient_list=recipient_list,
        contact=contact,
        email="person@example.com",
        source_object_key="user:42",
    )
    template = EmailTemplate.objects.create(
        client=api_client_record,
        key="submission-result",
        name="Submission result",
        subject="Result",
    )
    message = TransactionalMessage.objects.create(
        client=api_client_record,
        contact=contact,
        email="person@example.com",
        template=template,
        template_key=template.key,
        subject="Result",
        context={"email": "person@example.com"},
        metadata={"source": "cmp"},
    )
    campaign = Campaign.objects.create(
        audience=audience,
        client=api_client_record,
        subject="Course starts",
    )
    recipient = CampaignRecipient.objects.create(
        campaign=campaign,
        contact=contact,
        email="person@example.com",
    )
    event = EmailEvent.objects.create(
        campaign=campaign,
        campaign_recipient=recipient,
        transactional_message=message,
        contact=contact,
        audience=audience,
        client=api_client_record,
        event_type=EmailEventType.SENT,
        metadata={"email": "person@example.com"},
    )
    endpoint = CallbackEndpoint.objects.create(
        client=api_client_record,
        url="https://courses.example.com/webhook",
        signing_secret="callback-signing-secret",
    )
    callback = ClientCallback.objects.create(
        email_event=event,
        transactional_message=message,
        client=api_client_record,
        endpoint=endpoint,
        event_id="00000000-0000-5000-8000-000000000001",
        event_type="delivery.accepted",
        payload={},
        body="{}",
        body_hash="0" * 64,
        next_attempt_at=timezone.now(),
    )
    cmp_callback = CmpCallback.objects.create(
        email_event=event,
        contact=contact,
        audience=audience,
        client=api_client_record,
        event_id="evt_1",
        event_type="sent",
        callback_url="https://courses.example.com/webhook",
        payload={"email": "person@example.com"},
        next_attempt_at=timezone.now(),
    )

    response = post_json(
        client,
        "mailing:api_contact_erase",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["erased"] is True
    assert body["email"] == "person@example.com"
    assert body["counts"]["subscriptions_deleted"] == 1
    assert body["counts"]["recipient_list_members_deleted"] == 1
    contact.refresh_from_db()
    assert contact.email == f"erased-contact-{contact.id}@erased.invalid"
    assert contact.normalized_email == contact.email
    assert contact.verified_at is None
    assert contact.email_validation_status == EmailValidationStatus.UNKNOWN
    assert contact.global_unsubscribed_at is None
    assert Subscription.objects.filter(contact=contact).exists() is False
    assert CategoryPreference.objects.filter(contact=contact).exists() is False
    assert ContactTag.objects.filter(contact=contact).exists() is False
    assert ContactSourceMetadata.objects.filter(contact=contact).exists() is False
    assert RecipientListMember.objects.filter(contact=contact).exists() is False
    message.refresh_from_db()
    recipient.refresh_from_db()
    event.refresh_from_db()
    callback.refresh_from_db()
    cmp_callback.refresh_from_db()
    assert message.email == contact.email
    assert message.context == {}
    assert message.metadata == {"erased": True}
    assert recipient.email == contact.email
    assert event.metadata == {"erased": True}
    # Callback rows are redacted at creation, so erasure has nothing to scrub.
    assert callback.payload == {}
    assert cmp_callback.payload == {"erased": True}
    assert Contact.objects.filter(normalized_email="person@example.com").exists() is False

    second_response = post_json(
        client,
        "mailing:api_contact_erase",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
        },
    )

    assert second_response.status_code == 200
    assert second_response.json()["erased"] is False


def test_contact_upsert_verified_marks_subscription_not_global_contact(client, audience, api_client_record):
    response = post_json(
        client,
        "mailing:api_contacts",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "status": "subscribed",
            "verified": True,
        },
    )

    contact = Contact.objects.get()
    subscription = Subscription.objects.get()
    assert response.status_code == 200
    assert contact.verified_at is None
    assert subscription.verified_at is not None
    assert response.json()["can_send_marketing"] is True


def test_contact_upsert_verified_contact_is_campaign_eligible(client, audience, api_client_record):
    response = post_json(
        client,
        "mailing:api_contacts",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "status": "subscribed",
            "verified": True,
        },
    )
    campaign = Campaign.objects.create(
        audience=audience,
        client=api_client_record,
        subject="Course starts",
    )

    result = snapshot_campaign_recipients(campaign)

    recipient = CampaignRecipient.objects.get(campaign=campaign)
    assert response.status_code == 200
    assert result.recipient_count == 1
    assert result.skipped_count == 0
    assert recipient.email == "person@example.com"
    assert recipient.status == CampaignRecipientStatus.PENDING
    assert recipient.skip_reason == ""


def test_contact_tag_mutations_are_idempotent_and_campaign_filter_compatible(client, audience, api_client_record):
    contact = Contact.objects.create(email="person@example.com")
    Subscription.objects.create(
        contact=contact,
        audience=audience,
        client=api_client_record,
        status=SubscriptionStatus.SUBSCRIBED,
    )

    payload = {"audience": audience.slug, "client": api_client_record.slug, "tags": ["ML Zoomcamp", "lead"]}
    replace_first = put_json(client, "mailing:api_contact_tags", payload, contact.id)
    replace_second = put_json(client, "mailing:api_contact_tags", payload, contact.id)
    add_first = client.post(
        reverse("mailing:api_contact_tag", args=[contact.id, "data-engineering"]),
        data={"audience": audience.slug, "client": api_client_record.slug},
        content_type="application/json",
        **auth_headers(),
    )
    add_second = client.post(
        reverse("mailing:api_contact_tag", args=[contact.id, "data-engineering"]),
        data={"audience": audience.slug, "client": api_client_record.slug},
        content_type="application/json",
        **auth_headers(),
    )
    remove_first = delete_json(
        client,
        "mailing:api_contact_tag",
        {"audience": audience.slug, "client": api_client_record.slug},
        contact.id,
        "lead",
    )
    remove_second = delete_json(
        client,
        "mailing:api_contact_tag",
        {"audience": audience.slug, "client": api_client_record.slug},
        contact.id,
        "lead",
    )

    assert replace_first.status_code == 200
    assert replace_second.status_code == 200
    assert add_first.status_code == 200
    assert add_second.status_code == 200
    assert remove_first.status_code == 200
    assert remove_second.status_code == 200
    assert remove_second.json()["tags"] == ["data-engineering", "ml-zoomcamp"]
    assert list(
        ContactTag.objects.filter(contact=contact, tag__audience=audience)
        .values_list("tag__slug", flat=True)
        .order_by("tag__slug")
    ) == [
        "data-engineering",
        "ml-zoomcamp",
    ]
    campaign = Campaign.objects.create(
        audience=audience,
        client=api_client_record,
        subject="Course starts",
        include_tags=["ML Zoomcamp"],
        exclude_tags=["Lead"],
    )
    assert campaign.include_tags == ["ml-zoomcamp"]
    assert campaign.exclude_tags == ["lead"]


def test_contact_mutation_endpoints_update_verification_validation_and_suppression(
    client,
    audience,
    api_client_record,
):
    contact = Contact.objects.create(email="person@example.com")
    Subscription.objects.create(
        contact=contact,
        audience=audience,
        client=api_client_record,
        status=SubscriptionStatus.SUBSCRIBED,
    )
    scope = {"audience": audience.slug, "client": api_client_record.slug}

    verification = patch_json(
        client,
        "mailing:api_contact_verification",
        scope | {"verified": True},
        contact.id,
    )
    validation = patch_json(
        client,
        "mailing:api_contact_validation",
        scope | {"status": EmailValidationStatus.NO_MX, "reason": "external hygiene"},
        contact.id,
    )
    suppression = patch_json(
        client,
        "mailing:api_contact_suppression",
        scope | {"global_unsubscribed": True, "hard_bounced": True, "complained": False, "reason": "api"},
        contact.id,
    )
    suppression_repeat = patch_json(
        client,
        "mailing:api_contact_suppression",
        scope | {"global_unsubscribed": True, "hard_bounced": True, "complained": False, "reason": "api"},
        contact.id,
    )

    contact.refresh_from_db()
    subscription = Subscription.objects.get()
    assert verification.status_code == 200
    assert subscription.verified_at is not None
    assert contact.verified_at is not None
    assert validation.status_code == 200
    assert contact.email_validation_status == EmailValidationStatus.NO_MX
    assert contact.email_validation_reason == "external hygiene"
    assert contact.email_validated_at is not None
    assert suppression.status_code == 200
    assert suppression_repeat.status_code == 200
    assert contact.global_unsubscribed_at is not None
    assert contact.hard_bounced_at is not None
    assert contact.complained_at is None
    assert suppression.json()["can_send_marketing"] is False
    assert suppression.json()["can_send_transactional"] is False
    assert EmailEvent.objects.filter(event_type=EmailEventType.UNSUBSCRIBE).count() == 1
    assert EmailEvent.objects.filter(event_type=EmailEventType.BOUNCE).count() == 1


def test_contact_mutation_endpoints_reject_unscoped_contact_ids(client, audience, api_client_record, other_client):
    contact = Contact.objects.create(email="person@example.com")
    Subscription.objects.create(contact=contact, audience=audience, client=other_client)

    response = put_json(
        client,
        "mailing:api_contact_tags",
        {"audience": audience.slug, "client": api_client_record.slug, "tags": ["news"]},
        contact.id,
    )

    assert response.status_code == 404
    assert response.json()["error"]["fields"]["contact_id"] == "not_found"
    assert ContactTag.objects.count() == 0


def test_contact_status_returns_subscription_suppression_and_eligibility(client, audience, api_client_record):
    contact = Contact.objects.create(
        email="person@example.com",
        email_validation_status=EmailValidationStatus.VALID,
        email_validation_reason="imported hygiene check",
        email_validated_at=timezone.now(),
    )
    Subscription.objects.create(
        contact=contact,
        audience=audience,
        client=api_client_record,
        status=SubscriptionStatus.SUBSCRIBED,
    )

    response = client.get(
        reverse("mailing:api_contact_status"),
        {"email": "PERSON@example.com", "audience": audience.slug, "client": api_client_record.slug},
        **auth_headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["exists"] is True
    assert body["verified"] is False
    assert body["email_validation"]["status"] == EmailValidationStatus.VALID
    assert body["email_validation"]["reason"] == "imported hygiene check"
    assert body["email_validation"]["validated_at"] is not None
    assert body["global_unsubscribed"] is False
    assert body["hard_bounced"] is False
    assert body["complained"] is False
    assert body["client"]["subscribed"] is True
    assert body["can_send_marketing"] is False
    assert body["can_send_transactional"] is True

    contact.verified_at = timezone.now()
    contact.global_unsubscribed_at = timezone.now()
    contact.save(update_fields=["verified_at", "global_unsubscribed_at", "updated_at"])
    response = client.get(
        reverse("mailing:api_contact_status"),
        {"email": "person@example.com", "audience": audience.slug, "client": api_client_record.slug},
        **auth_headers(),
    )
    assert response.json()["global_unsubscribed"] is True
    assert response.json()["can_send_marketing"] is False
    assert response.json()["can_send_transactional"] is True

    contact.hard_bounced_at = timezone.now()
    contact.save(update_fields=["hard_bounced_at", "updated_at"])
    response = client.get(
        reverse("mailing:api_contact_status"),
        {"email": "person@example.com", "audience": audience.slug, "client": api_client_record.slug},
        **auth_headers(),
    )
    assert response.json()["hard_bounced"] is True
    assert response.json()["can_send_transactional"] is False

    contact.hard_bounced_at = None
    contact.global_unsubscribed_at = None
    contact.email_validation_status = EmailValidationStatus.MANUALLY_INVALID
    contact.email_validation_reason = "operator review"
    contact.save(
        update_fields=[
            "hard_bounced_at",
            "global_unsubscribed_at",
            "email_validation_status",
            "email_validation_reason",
            "updated_at",
        ]
    )
    response = client.get(
        reverse("mailing:api_contact_status"),
        {"email": "person@example.com", "audience": audience.slug, "client": api_client_record.slug},
        **auth_headers(),
    )
    assert response.json()["email_validation"]["status"] == EmailValidationStatus.MANUALLY_INVALID
    assert response.json()["email_validation"]["reason"] == "operator review"
    assert response.json()["can_send_marketing"] is False


def test_status_lookup_does_not_expose_contact_without_authenticated_client_subscription(
    client,
    audience,
    api_client_record,
):
    Contact.objects.create(email="person@example.com", verified_at=timezone.now())

    response = client.get(
        reverse("mailing:api_contact_status"),
        {"email": "person@example.com", "audience": audience.slug, "client": api_client_record.slug},
        **auth_headers(),
    )

    assert response.status_code == 200
    assert response.json()["exists"] is False
    assert response.json()["email_validation"]["status"] == EmailValidationStatus.UNKNOWN
    assert response.json()["can_send_transactional"] is False


def test_subscribe_creates_or_restores_authenticated_client_subscription(client, audience, api_client_record):
    contact = Contact.objects.create(email="person@example.com")
    Subscription.objects.create(
        contact=contact,
        audience=audience,
        client=api_client_record,
        status=SubscriptionStatus.UNSUBSCRIBED,
        unsubscribe_reason="old",
    )

    response = post_json(
        client,
        "mailing:api_subscribe",
        {"email": "person@example.com", "audience": audience.slug, "client": api_client_record.slug, "tags": ["news"]},
    )

    subscription = Subscription.objects.get()
    assert response.status_code == 200
    assert subscription.status == SubscriptionStatus.SUBSCRIBED
    assert subscription.unsubscribe_reason == ""
    assert response.json()["client"]["verified"] is True
    assert response.json()["tags"] == ["news"]


def test_unsubscribe_supports_client_audience_and_global_scopes_idempotently(client, audience, api_client_record):
    contact = Contact.objects.create(email="person@example.com")
    Subscription.objects.create(contact=contact, audience=audience, client=api_client_record)

    first = post_json(
        client,
        "mailing:api_unsubscribe",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "scope": "client",
            "reason": "api_request",
        },
    )
    second = post_json(
        client,
        "mailing:api_unsubscribe",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "scope": "client",
            "reason": "api_request",
        },
    )
    subscription = Subscription.objects.get(client=api_client_record)
    assert first.status_code == 200
    assert second.status_code == 200
    assert subscription.status == SubscriptionStatus.UNSUBSCRIBED
    assert subscription.unsubscribe_reason == "api_request"
    assert Subscription.objects.filter(client=api_client_record).count() == 1

    response = post_json(
        client,
        "mailing:api_unsubscribe",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "scope": "audience",
            "reason": "audience_request",
        },
    )
    assert response.status_code == 200
    audience_subscription = Subscription.objects.get(client__isnull=True)
    assert audience_subscription.status == SubscriptionStatus.UNSUBSCRIBED
    assert audience_subscription.unsubscribe_reason == "audience_request"

    response = post_json(
        client,
        "mailing:api_unsubscribe",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "scope": "global",
            "reason": "global_request",
        },
    )
    contact.refresh_from_db()
    assert response.status_code == 200
    assert contact.global_unsubscribed_at is not None


def test_subscribe_with_category_enables_canonical_preference(client, audience, api_client_record):
    payload = {"email": "person@example.com", "audience": audience.slug, "client": api_client_record.slug}

    first = post_json(client, "mailing:api_subscribe", payload | {"category": "events"})
    second = post_json(client, "mailing:api_subscribe", payload | {"category": "events"})

    assert first.status_code == 200
    assert second.status_code == 200
    preference = CategoryPreference.objects.get()
    assert preference.tag == "events"
    assert preference.label == "Events"
    assert preference.enabled is True
    assert Subscription.objects.get(client=api_client_record).status == SubscriptionStatus.SUBSCRIBED


def test_subscribe_without_category_creates_no_preferences(client, audience, api_client_record):
    response = post_json(
        client,
        "mailing:api_subscribe",
        {"email": "person@example.com", "audience": audience.slug, "client": api_client_record.slug},
    )

    assert response.status_code == 200
    assert CategoryPreference.objects.count() == 0
    assert Subscription.objects.get(client=api_client_record).status == SubscriptionStatus.SUBSCRIBED


def test_subscribe_with_unknown_category_is_rejected_without_mutation(client, audience, api_client_record):
    response = post_json(
        client,
        "mailing:api_subscribe",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "category": "webinars",
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"category": "unknown"}
    assert CategoryPreference.objects.count() == 0
    assert Subscription.objects.count() == 0


def test_unsubscribe_with_category_disables_preference_in_scope_only(
    client,
    audience,
    api_client_record,
    other_audience,
    other_client,
):
    contact = Contact.objects.create(email="person@example.com")
    CategoryPreference.objects.create(
        contact=contact,
        audience=other_audience,
        client=other_client,
        tag="events",
        enabled=True,
    )

    subscribed = post_json(
        client,
        "mailing:api_subscribe",
        {"email": "person@example.com", "audience": audience.slug, "client": api_client_record.slug, "category": "events"},
    )
    unsubscribed = post_json(
        client,
        "mailing:api_unsubscribe",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "scope": "client",
            "category": "events",
            "reason": "opted_out",
        },
    )

    assert subscribed.status_code == 200
    assert unsubscribed.status_code == 200
    scoped = CategoryPreference.objects.get(contact=contact, audience=audience, client=api_client_record)
    assert scoped.tag == "events"
    assert scoped.enabled is False
    assert scoped.updated_reason == "opted_out"
    foreign = CategoryPreference.objects.get(contact=contact, audience=other_audience, client=other_client)
    assert foreign.enabled is True


def test_unsubscribe_rejects_transactional_category_opt_out(client, audience, api_client_record):
    contact = Contact.objects.create(email="person@example.com")
    preference = CategoryPreference.objects.create(
        contact=contact,
        audience=audience,
        client=api_client_record,
        tag="transactional",
        enabled=True,
    )

    response = post_json(
        client,
        "mailing:api_unsubscribe",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "scope": "client",
            "category": "transactional",
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["fields"] == {"category": "transactional_cannot_be_disabled"}
    preference.refresh_from_db()
    assert preference.enabled is True


def test_subscribe_accepts_transactional_category_as_always_on(client, audience, api_client_record):
    response = post_json(
        client,
        "mailing:api_subscribe",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "category": "transactional",
        },
    )

    assert response.status_code == 200
    preference = CategoryPreference.objects.get()
    assert preference.tag == "transactional"
    assert preference.enabled is True


def test_contact_history_is_scoped_and_does_not_expose_tokens_or_secrets(client, audience, api_client_record):
    contact = Contact.objects.create(email="person@example.com")
    Subscription.objects.create(contact=contact, audience=audience, client=api_client_record)
    campaign = Campaign.objects.create(audience=audience, client=api_client_record, subject="Newsletter")
    recipient = CampaignRecipient.objects.create(
        campaign=campaign,
        contact=contact,
        email=contact.email,
        status=CampaignRecipientStatus.SENT,
        tracking_token_hash="hashed-tracking-token",
        unsubscribe_token_hash="hashed-unsubscribe-token",
        sent_at=timezone.now(),
        open_count=1,
        click_count=1,
    )
    template = EmailTemplate.objects.create(
        client=api_client_record,
        key="welcome",
        name="Welcome",
        subject="Welcome",
        is_transactional=True,
    )
    message = TransactionalMessage.objects.create(
        client=api_client_record,
        contact=contact,
        email=contact.email,
        template=template,
        template_key=template.key,
        status=TransactionalMessageStatus.SENT,
        idempotency_key="client-event-1",
        subject="Welcome",
        context={"verification_url": "https://example.test/verify/raw-token"},
        metadata={"api_key": API_KEY},
    )
    EmailEvent.objects.create(
        campaign=campaign,
        campaign_recipient=recipient,
        contact=contact,
        client=api_client_record,
        audience=audience,
        event_type=EmailEventType.CLICK,
        url="https://example.test/account?token=raw-token",
        metadata={"scope": "client", "api_key": API_KEY, "source": "ses"},
    )
    EmailEvent.objects.create(
        transactional_message=message,
        contact=contact,
        client=api_client_record,
        event_type=EmailEventType.SENT,
        metadata={"ses_message_id": "ses-123", "secret": "hidden"},
    )

    response = client.get(
        reverse("mailing:api_contact_history", args=[contact.id]),
        {"audience": audience.slug, "client": api_client_record.slug, "limit": "1"},
        **auth_headers(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["contact_id"] == contact.id
    assert body["campaign_recipients"][0]["id"] == recipient.id
    assert body["transactional_messages"][0]["id"] == message.id
    assert body["events"][0]["metadata"] == {"ses_message_id": "ses-123"}
    serialized = str(body)
    assert "hashed-tracking-token" not in serialized
    assert "hashed-unsubscribe-token" not in serialized
    assert "raw-token" not in serialized
    assert API_KEY not in serialized
    assert "secret" not in serialized
    assert body["next_cursor"] is not None


def test_api_errors_are_json_only_and_never_login_redirect(client, api_client_record):
    response = client.get(reverse("mailing:api_contacts"), follow=False)

    assert response.status_code == 401
    assert response.headers["Content-Type"].startswith("application/json")
    assert response.json()["error"]["code"] == "missing_authorization"

    response = client.get(reverse("mailing:api_contact_status"), follow=False)
    assert response.status_code == 401
    assert response.headers["Content-Type"].startswith("application/json")
    assert "Location" not in response.headers


def test_old_api_v1_routes_are_not_registered(client, api_client_record):
    headers = auth_headers()

    contacts = client.post("/api/v1/contacts", data={}, content_type="application/json", **headers)
    status = client.get(
        "/api/v1/contacts/status",
        {"email": "person@example.com", "audience": "datatalks-club", "client": api_client_record.slug},
        **headers,
    )
    transactional = client.post("/api/v1/transactional/send", data={}, content_type="application/json", **headers)

    assert contacts.status_code == 404
    assert status.status_code == 404
    assert transactional.status_code == 404


def test_cross_organization_slugs_are_rejected_without_mutation(
    client,
    other_audience,
    other_client,
    api_client_record,
):
    response = post_json(
        client,
        "mailing:api_contacts",
        {
            "email": "person@example.com",
            "audience": other_audience.slug,
            "client": other_client.slug,
            "status": "subscribed",
        },
    )

    assert response.status_code == 403
    assert response.json()["error"]["fields"]["client"] == "forbidden"
    assert Contact.objects.count() == 0
    assert Subscription.objects.count() == 0
    assert ContactTag.objects.count() == 0


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"email": "not-email", "audience": "datatalks-club", "client": "dtc-courses"}, "email"),
        ({"email": "person@example.com", "client": "dtc-courses"}, "audience"),
        ({"email": "person@example.com", "audience": "datatalks-club"}, "client"),
        (
            {"email": "person@example.com", "audience": "datatalks-club", "client": "dtc-courses", "status": "bad"},
            "status",
        ),
        (
            {"email": "person@example.com", "audience": "datatalks-club", "client": "dtc-courses", "tags": "news"},
            "tags",
        ),
    ],
)
def test_validation_errors_are_structured_and_do_not_partially_mutate(
    client,
    audience,
    api_client_record,
    payload,
    field,
):
    response = post_json(client, "mailing:api_contacts", payload)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "validation_error"
    assert field in response.json()["error"]["fields"]
    assert Contact.objects.count() == 0
    assert Subscription.objects.count() == 0
    assert ContactTag.objects.count() == 0


def test_verification_only_updates_active_membership(client, audience, api_client_record):
    for status in (SubscriptionStatus.SUBSCRIBED, SubscriptionStatus.PENDING, SubscriptionStatus.UNSUBSCRIBED):
        contact = Contact.objects.create(email=f"{status}@example.com")
        subscription = Subscription.objects.create(
            contact=contact, audience=audience, client=api_client_record, status=status
        )
        payload = {"email": contact.email, "audience": audience.slug, "client": api_client_record.slug, "verified": True}
        assert post_json(client, "mailing:api_contacts", payload).status_code == 200
        subscription.refresh_from_db()
        assert subscription.status == status
        assert bool(subscription.verified_at) == (status == SubscriptionStatus.SUBSCRIBED)
        assert Contact.objects.get(pk=contact.pk).verified_at is None


def test_api_upsert_omitted_status_never_creates_subscription(client, audience, api_client_record):
    response = post_json(
        client,
        "mailing:api_contacts",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
        },
    )

    assert response.status_code == 200
    assert Subscription.objects.count() == 0


def test_api_upsert_omitted_status_preserves_pending_subscription(client, audience, api_client_record):
    contact = Contact.objects.create(email="person@example.com", normalized_email="person@example.com")
    Subscription.objects.create(
        contact=contact,
        audience=audience,
        client=api_client_record,
        status=SubscriptionStatus.PENDING,
    )

    response = post_json(
        client,
        "mailing:api_contacts",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
        },
    )

    subscription = Subscription.objects.get()
    assert response.status_code == 200
    assert subscription.status == SubscriptionStatus.PENDING


def test_api_upsert_subscribed_does_not_promote_pending(client, audience, api_client_record):
    contact = Contact.objects.create(email="person@example.com", normalized_email="person@example.com")
    Subscription.objects.create(
        contact=contact,
        audience=audience,
        client=api_client_record,
        status=SubscriptionStatus.PENDING,
    )

    response = post_json(
        client,
        "mailing:api_contacts",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "status": "subscribed",
            "verified": True,
        },
    )

    subscription = Subscription.objects.get()
    assert response.status_code == 200
    assert subscription.status == SubscriptionStatus.PENDING


@pytest.mark.parametrize("requested", ["subscribed", "pending", "unsubscribed", None])
def test_generic_upsert_preserves_optout(client, audience, api_client_record, requested):
    contact = Contact.objects.create(email="person@example.com")
    when = timezone.now()
    subscription = Subscription.objects.create(
        contact=contact, audience=audience, client=api_client_record,
        status=SubscriptionStatus.UNSUBSCRIBED, unsubscribed_at=when,
        unsubscribe_reason="member request",
    )
    payload = {
        "email": contact.email, "audience": audience.slug, "client": api_client_record.slug,
        "verified": True,
    }
    if requested is not None:
        payload["status"] = requested
    response = post_json(client, "mailing:api_contacts", payload)
    assert response.status_code == 200
    subscription.refresh_from_db()
    assert subscription.status == SubscriptionStatus.UNSUBSCRIBED
    assert subscription.unsubscribed_at == when
    assert subscription.unsubscribe_reason == "member request"
    assert not EmailEvent.objects.filter(contact=contact, event_type="subscribe").exists()


def test_api_upsert_subscribed_creates_absent_subscription(client, audience, api_client_record):
    Contact.objects.create(email="person@example.com", normalized_email="person@example.com")

    response = post_json(
        client,
        "mailing:api_contacts",
        {
            "email": "person@example.com",
            "audience": audience.slug,
            "client": api_client_record.slug,
            "status": "subscribed",
            "verified": True,
        },
    )

    subscription = Subscription.objects.get()
    assert response.status_code == 200
    assert subscription.status == SubscriptionStatus.SUBSCRIBED
    assert subscription.verified_at is not None
