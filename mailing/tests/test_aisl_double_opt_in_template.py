import json
from pathlib import Path

import pytest
from django.conf import settings
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse

from mailing.models import (
    Audience,
    Client,
    EmailTemplate,
    Organization,
    TransactionalMessage,
    TransactionalRequestMinute,
)
from mailing.services.auth import create_client_api_key
from mailing.services.transactional_versions import publish_transactional_template
from mailing.tests.layout_starters import publish_test_layouts

pytestmark = pytest.mark.django_db(transaction=True)


@override_settings(SUBSCRIPTION_CONFIRM_BASE_URL="https://aishippinglabs.com/subscribe/confirm")
def test_aisl_newsletter_double_opt_in_template_imports_and_verifies(client):
    organization = Organization.objects.create(name="AI Shipping Labs", slug="aisl")
    Audience.objects.create(organization=organization, name="AI Shipping Labs", slug="aisl")
    aisl_client = Client.objects.create(
        organization=organization,
        name="AI Shipping Labs Website",
        slug="aisl-website",
        default_sender_id="noreply",
        sender_emails=[{"id": "noreply", "email": "AI Shipping Labs <noreply@aishippinglabs.com>"}],
    )
    publish_test_layouts()
    raw_key = "test-aisl-key"
    create_client_api_key(client=aisl_client, name="aisl-deployment", raw_api_key=raw_key)

    template_dir = Path(settings.BASE_DIR) / "templates" / "aisl-website"
    call_command("import_templates", "--dir", str(template_dir), "--client", "aisl-website")

    template = EmailTemplate.objects.get(client=aisl_client, key="newsletter-double-opt-in")
    version = publish_transactional_template(template)
    assert version.version == 1
    assert template.is_transactional is True
    assert template.is_active is True

    response = client.post(
        reverse("mailing:api_request_verification"),
        data=json.dumps({
            "email": "subscriber@example.com",
            "audience": "aisl",
            "client": "aisl-website",
            "category": "newsletter",
            "template_key": "newsletter-double-opt-in",
        }),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {raw_key}",
    )

    assert response.status_code == 200
    assert response.json()["template_key"] == "newsletter-double-opt-in"
    assert TransactionalMessage.objects.filter(client=aisl_client, template=template).count() == 1
    metric = TransactionalRequestMinute.objects.get(client=aisl_client)
    assert metric.missing_template == 0
    assert metric.errors == 0
