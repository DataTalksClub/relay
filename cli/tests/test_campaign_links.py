import socket
import urllib.request

import pytest
from datamailer_cli import cli

from conftest import FakeServer

CAMPAIGN_KEY = "cmp-registration-production-ai-agents-generative-media-10ac3865"


@pytest.fixture
def server(monkeypatch):
    fake = FakeServer()
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)
    return fake


def test_campaign_links_prints_clicks_by_url(server, capsys):
    server.route(
        "GET",
        f"/api/campaigns/{CAMPAIGN_KEY}/links",
        lambda _payload: (
            200,
            {
                "campaign": CAMPAIGN_KEY,
                "links": [
                    {"url": "https://example.com/course", "total_clicks": 18, "unique_clickers": 12}
                ],
            },
        ),
    )

    assert cli.main(
        ["campaigns", "links", CAMPAIGN_KEY, "--url", "https://relay.example.test", "--api-key", "client-key"]
    ) == 0

    assert server.calls == [("GET", f"/api/campaigns/{CAMPAIGN_KEY}/links", None)]
    output = capsys.readouterr().out
    assert "Total clicks" in output
    assert "https://example.com/course\t18\t12" in output


def test_campaign_links_prints_json_when_requested(server, capsys):
    server.route(
        "GET",
        f"/api/campaigns/{CAMPAIGN_KEY}/links",
        lambda _payload: (200, {"campaign": CAMPAIGN_KEY, "links": []}),
    )

    assert cli.main(
        [
            "campaigns",
            "links",
            CAMPAIGN_KEY,
            "--url",
            "https://relay.example.test",
            "--api-key",
            "client-key",
            "--json",
        ]
    ) == 0
    assert '"links": []' in capsys.readouterr().out


def test_campaign_links_shows_timeout_error(monkeypatch, capsys):
    def timed_out(*_args, **_kwargs):
        raise socket.timeout("read timed out")

    monkeypatch.setattr(urllib.request, "urlopen", timed_out)

    assert cli.main(
        ["campaigns", "links", CAMPAIGN_KEY, "--url", "https://relay.example.test", "--api-key", "client-key"]
    ) == 1
    assert "timed out after 30 seconds" in capsys.readouterr().err


def test_campaigns_list_filters_and_prints_table_or_json(server, capsys):
    seen_urls = []
    real_urlopen = server.urlopen

    def capture(request, timeout=None):
        seen_urls.append(request.full_url)
        return real_urlopen(request, timeout=timeout)

    server.urlopen = capture
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(urllib.request, "urlopen", capture)
        server.route(
            "GET",
            "/api/campaigns",
            lambda _payload: (
                200,
                {
                    "campaigns": [
                        {
                            "external_key": "dataops-newsletter-307-3ee569748631-r6",
                            "status": "sent",
                            "audience": "dtc",
                            "sent_count": 99714,
                            "delivered_count": 99500,
                            "unique_open_count": 34886,
                            "unique_click_count": 651,
                            "sent_at": "2026-12-14T09:52:07Z",
                            "subject": "Weekly #307",
                        }
                    ],
                    "total": 1,
                    "limit": 50,
                    "offset": 0,
                },
            ),
        )

        assert cli.main(
            [
                "campaigns",
                "list",
                "--audience",
                "dtc",
                "--status",
                "sent",
                "--query",
                "307",
                "--url",
                "https://relay.example.test",
                "--api-key",
                "client-key",
            ]
        ) == 0
        out = capsys.readouterr().out
        assert "External key\tStatus\tAudience" in out
        assert "dataops-newsletter-307-3ee569748631-r6\tsent\tdtc\t99714\t99500\t34886\t651" in out
        assert seen_urls == ["https://relay.example.test/api/campaigns?audience=dtc&status=sent&query=307"]

        assert cli.main(
            [
                "campaigns",
                "list",
                "--audience",
                "dtc",
                "--status",
                "sent",
                "--query",
                "307",
                "--json",
                "--url",
                "https://relay.example.test",
                "--api-key",
                "client-key",
            ]
        ) == 0
        assert '"external_key": "dataops-newsletter-307-3ee569748631-r6"' in capsys.readouterr().out
