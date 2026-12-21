import json
from unittest.mock import patch

from datamailer_cli import cli


def test_campaign_list_uses_admin_api():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"items": []})) as request:
        assert cli.main(["operator", "campaigns", "list", "--url", "https://relay.test", "--api-key", "relay_admin_test"]) == 0
    request.assert_called_once_with("GET", "/api/admin/campaigns", payload=None, query=None)


def test_campaign_list_passes_filters_and_pagination_when_specified():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"items": []})) as request:
        assert cli.main([
            "operator", "campaigns", "list", "--client-id", "8", "--status", "sent",
            "--query", "307", "--offset", "100", "--limit", "50",
            "--url", "https://relay.test", "--api-key", "relay_admin_test",
        ]) == 0
    request.assert_called_once_with(
        "GET", "/api/admin/campaigns", payload=None,
        query={"client_id": 8, "status": "sent", "query": "307", "offset": 100, "limit": 50},
    )


def test_campaign_queue_requires_explicit_confirmation(capsys):
    result = cli.main(["operator", "campaigns", "queue", "--id", "7", "--url", "https://relay.test", "--api-key", "relay_admin_test"])
    assert result == 1
    assert "--confirm" in capsys.readouterr().err


def test_campaign_queue_posts_confirmation():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"queued": 1})) as request:
        assert cli.main(["operator", "campaigns", "queue", "--id", "7", "--confirm", "--url", "https://relay.test", "--api-key", "relay_admin_test"]) == 0
    request.assert_called_once_with("POST", "/api/admin/campaigns/7/queue", payload={"confirm": True}, query=None)


def test_archive_export_sends_page_parameters():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"rows": []})) as request:
        assert cli.main(["operator", "archive", "export", "--resource-name", "contacts", "--offset", "20", "--limit", "50", "--url", "https://relay.test", "--api-key", "relay_admin_test"]) == 0
    request.assert_called_once_with(
        "GET", "/api/admin/transfer/export", payload=None,
        query={"offset": 20, "limit": 50, "resource": "contacts"},
    )


def test_campaign_recipients_use_explicit_client_and_audience_scope():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"recipients": []})) as request:
        result = cli.main([
            "operator", "campaigns", "recipients", "--client-id", "3", "--client-slug", "website",
            "--audience", "weekly", "--key", "issue-42", "--url", "https://relay.test",
            "--api-key", "relay_admin_test",
        ])
    assert result == 0
    request.assert_called_once_with(
        "GET", "/api/admin/clients/3/campaigns/issue-42/recipients", payload=None,
        query={"client": "website", "audience": "weekly"},
    )


def test_newsletter_block_type_list_uses_admin_scoped_api():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"block_types": []})) as request:
        result = cli.main([
            "operator", "newsletters", "block-types", "--client-id", "3", "--url", "https://relay.test",
            "--api-key", "relay_admin_test",
        ])
    assert result == 0
    request.assert_called_once_with(
        "GET", "/api/admin/clients/3/newsletter-block-types", payload=None, query=None
    )


def test_recipient_list_members_use_client_scope_and_limit():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"members": []})) as request:
        result = cli.main([
            "operator", "lists", "members", "--client-id", "3", "--client-slug", "website",
            "--audience", "weekly", "--key", "daily-sync", "--limit", "75", "--include-removed",
            "--url", "https://relay.test", "--api-key", "relay_admin_test",
        ])
    assert result == 0
    request.assert_called_once_with(
        "GET", "/api/admin/clients/3/recipient-lists/daily-sync/members", payload=None,
        query={"client": "website", "audience": "weekly", "limit": 75, "include_removed": "true"},
    )


def test_contact_state_update_requires_confirmation(capsys):
    result = cli.main([
        "operator", "contacts", "state", "--id", "12",
        "--url", "https://relay.test", "--api-key", "relay_admin_test",
    ])
    assert result == 1
    assert "--confirm" in capsys.readouterr().err


def test_complaints_list_filters_contact_search_to_complained_contacts():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"items": []})) as request:
        result = cli.main(["operator", "complaints", "list", "--url", "https://relay.test", "--api-key", "relay_admin_test"])
    assert result == 0
    request.assert_called_once_with(
        "GET", "/api/admin/contacts", payload=None, query={"suppression": "complained"}
    )


def test_regular_template_create_uses_operator_write_api(tmp_path):
    data_file = tmp_path / "template.json"
    data_file.write_text('{"client_id": 3, "key": "welcome", "name": "Welcome", "subject": "Hi"}')
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(201, {"id": 19})) as request:
        result = cli.main([
            "operator", "templates", "create", "--data-file", str(data_file), "--url", "https://relay.test",
            "--api-key", "relay_admin_test",
        ])
    assert result == 0
    request.assert_called_once_with(
        "POST", "/api/admin/templates",
        payload={"client_id": 3, "key": "welcome", "name": "Welcome", "subject": "Hi"}, query=None,
    )


def test_regular_template_delete_requires_confirmation(capsys):
    result = cli.main([
        "operator", "templates", "delete", "--id", "19", "--url", "https://relay.test",
        "--api-key", "relay_admin_test",
    ])
    assert result == 1
    assert "--confirm" in capsys.readouterr().err


UUID = "6f9619ff-8b86-d011-b42d-00c04fc964ff"


def test_schedule_show_uses_uuid_path():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"id": UUID})) as request:
        result = cli.main([
            "operator", "schedules", "show", "--uuid", UUID,
            "--url", "https://relay.test", "--api-key", "relay_admin_test",
        ])
    assert result == 0
    request.assert_called_once_with("GET", f"/api/admin/schedules/{UUID}", payload=None, query=None)


def test_job_retry_requires_confirmation(capsys):
    result = cli.main([
        "operator", "jobs", "retry", "--uuid", UUID,
        "--url", "https://relay.test", "--api-key", "relay_admin_test",
    ])
    assert result == 1
    assert "--confirm" in capsys.readouterr().err


def test_job_retry_posts_confirmed_retry():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"id": UUID})) as request:
        result = cli.main([
            "operator", "jobs", "retry", "--uuid", UUID, "--confirm",
            "--url", "https://relay.test", "--api-key", "relay_admin_test",
        ])
    assert result == 0
    request.assert_called_once_with("POST", f"/api/admin/jobs/{UUID}/retry", payload={}, query=None)


def test_dead_letter_list_uses_admin_resource():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"items": []})) as request:
        result = cli.main(["operator", "dead-letters", "list", "--url", "https://relay.test", "--api-key", "relay_admin_test"])
    assert result == 0
    request.assert_called_once_with("GET", "/api/admin/dead-letters", payload=None, query=None)


def test_dead_letter_retry_rejects_invalid_uuid(capsys):
    result = cli.main([
        "operator", "dead-letters", "retry", "--uuid", "not-a-uuid", "--confirm",
        "--url", "https://relay.test", "--api-key", "relay_admin_test",
    ])
    assert result == 1
    assert "--uuid" in capsys.readouterr().err


def test_email_activity_list_filters_by_client():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"items": []})) as request:
        result = cli.main([
            "operator", "events", "list", "--client-id", "3",
            "--url", "https://relay.test", "--api-key", "relay_admin_test",
        ])
    assert result == 0
    request.assert_called_once_with("GET", "/api/admin/events", payload=None, query={"client_id": 3})


def test_stats_workers_reports_service_health():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"workers": []})) as request:
        result = cli.main(["operator", "stats", "workers", "--url", "https://relay.test", "--api-key", "relay_admin_test"])
    assert result == 0
    request.assert_called_once_with("GET", "/api/admin/workers", payload=None, query=None)


def test_audience_overview_uses_overview_endpoint():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"overview": {}})) as request:
        result = cli.main([
            "operator", "lists", "overview", "--id", "5",
            "--url", "https://relay.test", "--api-key", "relay_admin_test",
        ])
    assert result == 0
    request.assert_called_once_with("GET", "/api/admin/audiences/5/overview", payload=None, query=None)


def test_campaign_recipient_assume_sent_posts_with_confirmation():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"id": 8})) as request:
        result = cli.main([
            "operator", "campaigns", "assume-sent", "--id", "4", "--recipient-id", "8", "--confirm",
            "--url", "https://relay.test", "--api-key", "relay_admin_test",
        ])
    assert result == 0
    request.assert_called_once_with("POST", "/api/admin/campaigns/4/recipients/8/assume-sent", payload={}, query=None)


def test_contact_csv_export_prints_raw_csv():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"raw": "email\nx@y.z\n"})) as request:
        result = cli.main([
            "operator", "contacts", "csv-export", "--client-id", "3", "--query", "x@y.z",
            "--audience", "dtc", "--client-slug", "newsletter",
            "--url", "https://relay.test", "--api-key", "relay_admin_test",
        ])
    assert result == 0
    request.assert_called_once_with(
        "GET", "/api/admin/clients/3/contacts.csv", payload=None, query={"q": "x@y.z", "audience": "dtc", "client": "newsletter"},
    )


def test_contact_csv_import_requires_dry_run_or_confirmation(tmp_path, capsys):
    data_file = tmp_path / "contacts.csv.json"
    data_file.write_text('{"csv": "email\\nx@y.z\\n"}')
    result = cli.main([
        "operator", "contacts", "csv-import", "--client-id", "3", "--data-file", str(data_file),
        "--url", "https://relay.test", "--api-key", "relay_admin_test",
    ])
    assert result == 1
    assert "--confirm" in capsys.readouterr().err

    dry_run_file = tmp_path / "contacts-dry.json"
    dry_run_file.write_text('{"csv": "email\\nx@y.z\\n", "dry_run": true}')
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"created": 1})) as request:
        result = cli.main([
            "operator", "contacts", "csv-import", "--client-id", "3", "--data-file", str(dry_run_file),
            "--url", "https://relay.test", "--api-key", "relay_admin_test",
        ])
    assert result == 0
    request.assert_called_once_with(
        "POST", "/api/admin/clients/3/contacts/imports/csv",
        payload={"csv": "email\nx@y.z\n", "dry_run": True}, query=None,
    )


def test_messages_list_pages_and_filters_by_status():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"items": []})) as request:
        result = cli.main([
            "operator", "messages", "list", "--status", "bounced", "--client-id", "4", "--offset", "200",
            "--url", "https://relay.test", "--api-key", "relay_admin_test",
        ])
    assert result == 0
    request.assert_called_once_with(
        "GET", "/api/admin/transactional-messages", payload=None,
        query={"offset": 200, "limit": 200, "client_id": 4, "status": "bounced"},
    )


CONN = ["--url", "https://relay.test", "--api-key", "relay_admin_test"]


def test_subscription_delete_defaults_to_dry_run():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"dry_run": True})) as request:
        assert cli.main(["operator", "subscriptions", "delete", "--client-id", "2", "--ids", "11, 12", *CONN]) == 0
    request.assert_called_once_with(
        "POST", "/api/admin/clients/2/subscriptions/delete", payload={"ids": [11, 12], "dry_run": True}, query=None
    )


def test_subscription_delete_with_confirm_sends_confirm():
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"deleted": 2})) as request:
        assert cli.main(["operator", "subscriptions", "delete", "--client-id", "2", "--ids", "11,12", "--confirm", *CONN]) == 0
    request.assert_called_once_with(
        "POST", "/api/admin/clients/2/subscriptions/delete", payload={"ids": [11, 12], "confirm": True}, query=None
    )


def test_subscription_delete_rejects_bad_ids_before_calling_api(capsys):
    for bad in ("", "1,,2", "a,2", "0", "-3", "4,4"):
        with patch("datamailer_cli.api.DatamailerClient.request") as request:
            assert cli.main(["operator", "subscriptions", "delete", "--client-id", "2", "--ids", bad, *CONN]) == 1
        request.assert_not_called()
    assert "--ids" in capsys.readouterr().err


def test_subscription_delete_requires_client_id(capsys):
    with patch("datamailer_cli.api.DatamailerClient.request") as request:
        assert cli.main(["operator", "subscriptions", "delete", "--ids", "1", "--confirm", *CONN]) == 1
    request.assert_not_called()
    assert "--client-id" in capsys.readouterr().err


def test_full_csv_export_writes_private_file(tmp_path, capsys):
    output = tmp_path / "backup.csv"
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"raw": "email\nsynthetic@example.invalid\n"})) as request:
        assert cli.main([
            "operator", "contacts", "csv-export", "--client-id", "8",
            "--audience", "dtc", "--client-slug", "dtc-newsletter", "--full",
            "--output", str(output), "--url", "https://relay.test", "--api-key", "relay_admin_test",
        ]) == 0
    assert output.stat().st_mode & 0o777 == 0o600
    assert output.read_text() == "email\nsynthetic@example.invalid\n"
    assert capsys.readouterr().out == ""
    assert request.call_args.kwargs["query"] == {
        "audience": "dtc", "client": "dtc-newsletter", "full": "true",
    }


def test_csv_export_requires_audience_and_client_slug(capsys):
    with patch("datamailer_cli.api.DatamailerClient.request") as request:
        assert cli.main(["operator", "contacts", "csv-export", "--client-id", "8"]) == 1
    request.assert_not_called()
    assert "--audience" in capsys.readouterr().err


def test_csv_export_does_not_overwrite_existing_backup(tmp_path, capsys):
    output = tmp_path / "backup.csv"
    output.write_text("original")
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"raw": "email\n"})):
        assert cli.main([
            "operator", "contacts", "csv-export", "--client-id", "8",
            "--audience", "dtc", "--client-slug", "dtc-newsletter",
            "--output", str(output), "--url", "https://relay.test", "--api-key", "relay_admin_test",
        ]) == 1
    assert output.read_text() == "original"
    assert capsys.readouterr().out == ""


def test_contacts_tag_welcome_requires_confirmation(capsys, tmp_path):
    data_file = tmp_path / "welcome.json"
    data_file.write_text('{"audience": "dtc-courses", "tag": "ml-zoomcamp-2026"}')
    result = cli.main([
        "operator", "contacts", "tag-welcome", "--client-id", "3",
        "--data-file", str(data_file), "--url", "https://relay.test",
        "--api-key", "relay_admin_test",
    ])
    assert result == 1
    assert "--confirm" in capsys.readouterr().err


def test_contacts_tag_welcome_posts_to_admin_scoped_endpoint(tmp_path):
    data_file = tmp_path / "welcome.json"
    data_file.write_text(
        '{"audience": "dtc-courses", "client": "dtc-courses", "tag": "ml-zoomcamp-2026", '
        '"template_key": "registration-welcome", "idempotency_key": "welcome:001", '
        '"context": {"course_name": "ML Zoomcamp"}, "emails": ["learner@example.com"]}'
    )
    with patch(
        "datamailer_cli.api.DatamailerClient.request", return_value=(202, {"enqueued_count": 1})
    ) as request:
        result = cli.main([
            "operator", "contacts", "tag-welcome", "--client-id", "3", "--confirm",
            "--data-file", str(data_file), "--url", "https://relay.test",
            "--api-key", "relay_admin_test",
        ])
    assert result == 0
    request.assert_called_once_with(
        "POST", "/api/admin/clients/3/contacts/tag-welcome-send",
        payload={
            "audience": "dtc-courses",
            "client": "dtc-courses",
            "tag": "ml-zoomcamp-2026",
            "template_key": "registration-welcome",
            "idempotency_key": "welcome:001",
            "context": {"course_name": "ML Zoomcamp"},
            "emails": ["learner@example.com"],
        },
        query=None,
    )


def _orphan_request(tmp_path, body=None):
    path = tmp_path / f"orphan-{len(list(tmp_path.iterdir()))}.json"
    path.write_text(json.dumps(body or {"email": "orphan@example.invalid", "reason": "case approval"}))
    return str(path)


def test_suppression_orphan_erase_is_a_dry_run_without_confirm(tmp_path):
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"eligible": True})) as request:
        assert cli.main(["operator", "contacts", "erase-suppression-orphan", "--data-file", _orphan_request(tmp_path), *CONN]) == 0
    request.assert_called_once_with(
        "POST", "/api/admin/contacts/erase-suppression-orphan",
        payload={"email": "orphan@example.invalid", "reason": "case approval", "dry_run": True}, query=None,
    )


def test_suppression_orphan_erase_confirm_sends_the_dry_run_contact_id(tmp_path):
    with patch("datamailer_cli.api.DatamailerClient.request", return_value=(200, {"erased": True})) as request:
        assert cli.main([
            "operator", "contacts", "erase-suppression-orphan", "--data-file", _orphan_request(tmp_path),
            "--id", "41", "--confirm", *CONN,
        ]) == 0
    request.assert_called_once_with(
        "POST", "/api/admin/contacts/erase-suppression-orphan",
        payload={"email": "orphan@example.invalid", "reason": "case approval", "contact_id": 41, "confirm": True},
        query=None,
    )


def test_suppression_orphan_erase_refuses_incomplete_requests_before_calling_api(tmp_path, capsys):
    cases = [
        ["--confirm"],  # missing --id
        ["--data-file", _orphan_request(tmp_path, {"email": "orphan@example.invalid"})],
        ["--data-file", _orphan_request(tmp_path, {"email": "o@example.invalid", "reason": "r", "confirm": True})],
    ]
    for extra in cases:
        args = extra if "--data-file" in extra else ["--data-file", _orphan_request(tmp_path), *extra]
        with patch("datamailer_cli.api.DatamailerClient.request") as request:
            assert cli.main(["operator", "contacts", "erase-suppression-orphan", *args, *CONN]) == 1
        request.assert_not_called()
    assert "--id" in capsys.readouterr().err
