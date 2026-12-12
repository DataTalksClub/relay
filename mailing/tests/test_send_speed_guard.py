"""Guard tests for send-speed simulator default (Hub 957a6c27, t4173u)."""

import pytest

from mailing.services.send_speed_guard import (
    build_simulator_emails,
    ensure_simulator_only,
    is_simulator_email,
    resolve_load_recipients,
)


@pytest.mark.parametrize(
    "email",
    [
        "success@simulator.amazonses.com",
        "bounce@simulator.amazonses.com",
        "success+20261212-a-0@simulator.amazonses.com",
        "Success+Tag@Simulator.Amazonses.Com",
    ],
)
def test_simulator_addresses_allowed(email):
    assert is_simulator_email(email) is True


@pytest.mark.parametrize(
    "email",
    [
        "dev+relay131k-20261212-a-0@dtcdev.click",
        "subscriber@datatalks.club",
        "alexey@datatalks.club",
        "other@gmail.com",
        "dev@dtcdev.click",
        "",
        None,
    ],
)
def test_non_simulator_addresses_rejected_by_default(email):
    assert is_simulator_email(email) is False


def test_ensure_simulator_only_refuses_watched_without_override():
    with pytest.raises(ValueError, match="simulator only"):
        ensure_simulator_only(["success@simulator.amazonses.com", "dev+x@dtcdev.click"])
    with pytest.raises(ValueError, match="simulator only"):
        ensure_simulator_only(["alexey@datatalks.club"])


def test_ensure_simulator_only_allows_override_explicitly():
    out = ensure_simulator_only(["dev+x@dtcdev.click"], allow_non_simulator=True)
    assert out == ["dev+x@dtcdev.click"]


def test_build_simulator_emails_unique_and_simulator_only():
    emails = build_simulator_emails("20261212-a", 50)
    assert len(set(emails)) == 50
    assert ensure_simulator_only(emails) == emails


def test_resolve_load_recipients_defaults_to_simulator():
    emails = resolve_load_recipients("20261212-a", 10)
    assert len(emails) == 10
    assert all(is_simulator_email(email) for email in emails)


def test_resolve_load_recipients_dev_requires_override():
    with pytest.raises(ValueError, match="simulator only"):
        resolve_load_recipients("20261212-a", 10, mode="dev")
    emails = resolve_load_recipients("20261212-a", 10, mode="dev", allow_non_simulator=True)
    assert emails[0].endswith("@dtcdev.click")
