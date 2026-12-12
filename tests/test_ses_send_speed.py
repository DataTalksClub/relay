"""CLI guard tests for the direct SES speed probe (Hub 957a6c27, AC2)."""

import importlib.util
import json
from pathlib import Path

import pytest

import mailing.ses as ses_mod

SPEC = importlib.util.spec_from_file_location(
    "ses_send_speed", Path(__file__).resolve().parents[1] / "scripts" / "ses_send_speed.py"
)
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)


def test_probe_recipient_defaults_to_simulator_set():
    args = mod.build_parser().parse_args(["--count", "5", "--run-tag", "20261212-a"])
    recipients = mod.resolve_recipients(args)
    assert len(recipients) == 5
    assert all("simulator.amazonses.com" in email for email in recipients)


def test_probe_refuses_real_inbox_without_override():
    args = mod.build_parser().parse_args(["--count", "1", "--recipient", "alexey@datatalks.club"])
    with pytest.raises(ValueError, match="simulator only"):
        mod.resolve_recipients(args)


def test_probe_refuses_watched_dev_domain_without_override():
    args = mod.build_parser().parse_args(["--count", "1", "--recipient", "dev+relay131k-x-0@dtcdev.click"])
    with pytest.raises(ValueError, match="simulator only"):
        mod.resolve_recipients(args)


def test_probe_allows_explicit_override_flag():
    args = mod.build_parser().parse_args(
        ["--count", "1", "--recipient", "alexey@datatalks.club", "--allow-non-simulator"]
    )
    assert mod.resolve_recipients(args) == ["alexey@datatalks.club"]


def test_probe_main_reports_rate_with_stubbed_sender(monkeypatch, capsys):
    """End-to-end probe flow (guard -> sends -> JSON rate) without AWS."""
    calls = []

    def fake_send_email(*, ses_client, source, to_email, **kwargs):
        calls.append(to_email)
        return f"stub-{len(calls)}"

    monkeypatch.setattr(ses_mod, "send_email", fake_send_email)
    rc = mod.main(["--count", "5", "--sender", "relay-dev@datatalks.club", "--run-tag", "20261212-a"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["event"] == "speed_probe_result"
    assert out["sent"] == 5 and out["requested"] == 5
    assert out["simulator_only"] is True
    assert out["wall_rate_per_s"] >= 0
    assert len(calls) == 5 and all("simulator.amazonses.com" in email for email in calls)
