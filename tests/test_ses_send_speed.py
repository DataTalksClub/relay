"""CLI guard tests for the direct SES speed probe (Hub 957a6c27, AC2)."""

import importlib.util
from pathlib import Path

import pytest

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
