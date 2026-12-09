import socket
import urllib.request

import pytest
from datamailer_cli import config
from datamailer_cli.api import ApiError, DatamailerClient, _error_from_response


def test_timeout_fails_with_a_clear_error(monkeypatch):
    def timed_out(*_args, **_kwargs):
        raise socket.timeout("read timed out")

    monkeypatch.setattr(urllib.request, "urlopen", timed_out)
    client = DatamailerClient("https://relay.example.test", "relay_admin_test", timeout=2)
    with pytest.raises(ApiError, match="timed out after 2 seconds"):
        client.request("GET", "/api/admin/dashboard")


def test_relay_environment_names_take_precedence(monkeypatch, tmp_path):
    path = tmp_path / "relay.toml"
    config.save_file({"url": "https://file.test", "api_key": "file"}, path)
    monkeypatch.setenv("RELAY_URL", "https://env.test")
    monkeypatch.setenv("DATAMAILER_URL", "https://legacy.test")
    monkeypatch.setenv("RELAY_API_KEY", "relay-key")
    settings = config.resolve(object(), path)
    assert settings.base_url == "https://env.test"
    assert settings.api_key == "relay-key"


def test_bare_403_is_reported_as_edge_block_not_app_auth():
    edge = _error_from_response(403, b"<html><body>Request blocked.</body></html>")
    assert edge.code == "edge_forbidden"
    assert "rate limit" in edge.message
    app = _error_from_response(403, b'{"error": {"code": "forbidden"}}')
    assert app.code == "forbidden"


def test_api_error_redacts_relay_credentials():
    secret = "relay_SuperSecretToken123456"
    admin_secret = "relay_admin_SuperSecretAdmin789"
    err = _error_from_response(
        401,
        (
            f'{{"error": {{"code": "unauthorized", '
            f'"message": "Rejected Authorization: Bearer {secret} and {admin_secret}"}}}}'
        ).encode("utf-8"),
    )
    assert secret not in err.message
    assert admin_secret not in err.message
    assert secret not in str(err)
    assert admin_secret not in str(err)
    assert "relay_[REDACTED]" in err.message
    assert "Bearer [REDACTED]" in err.message
