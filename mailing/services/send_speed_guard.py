"""Guard for Relay send-speed (throughput) tests.

Rule from Alexey, 2026-12-01 (Hub intake ``957a6c27``): every send-speed
test of the Relay SES sender goes to the SES mailbox simulator, never to
real inboxes. SES throttles simulator sends to the account's maximum send
rate, so the test still shows the real throughput, without consuming daily
quota and without reaching any inbox that Dapier watches (the 16 Nov 2026
incident: ~60,000 test emails triggered ~60,000 Dapier automations).

Default: only ``*@simulator.amazonses.com`` recipients are allowed.
Anything else (including ``dev+...@dtcdev.click`` — Dapier receives mail
for that domain) requires an explicit opt-in override flag.
"""

import re

SIMULATOR_DOMAIN = "simulator.amazonses.com"
SIMULATOR_SUCCESS = f"success@{SIMULATOR_DOMAIN}"

_SIMULATOR_RE = re.compile(r"^[^@\s]+@simulator\.amazonses\.com$", re.IGNORECASE)
_RUN_RE = re.compile(r"^[a-z0-9-]{1,40}$")


def is_simulator_email(email):
    """True when the address targets the SES mailbox simulator."""
    if not isinstance(email, str):
        return False
    return bool(_SIMULATOR_RE.fullmatch(email.strip().casefold()))


def ensure_simulator_only(emails, allow_non_simulator=False):
    """Refuse non-simulator speed-test recipients without explicit override.

    Returns the normalized recipient list. Raises ``ValueError`` when any
    address falls outside the simulator domain and ``allow_non_simulator``
    is falsy. The override must come from an explicit CLI/env flag at the
    call site — never default it to True.
    """
    normalized = [(email or "").strip().casefold() for email in emails]
    if allow_non_simulator:
        return normalized
    offenders = [email for email in normalized if not is_simulator_email(email)]
    if offenders:
        sample = ", ".join(offenders[:5])
        raise ValueError(
            "Speed tests default to the SES mailbox simulator only "
            f"(*@{SIMULATOR_DOMAIN}); refused {sample}. "
            "Pass the explicit override flag (e.g. --allow-non-simulator / "
            "RELAY_LOAD_ALLOW_NON_SIMULATOR=1) for a separately approved "
            "real-inbox run."
        )
    return normalized


def build_simulator_emails(run, count):
    """Unique simulator recipients for a speed run.

    ``success+<run>-<i>@simulator.amazonses.com`` keeps every recipient on
    the simulator domain (safe: never reaches Dapier) while staying unique
    per contact, matching the existing test-send allowlist convention
    (``complaint+tag@simulator.amazonses.com`` is an accepted simulator
    address in the campaign test-send guard).
    """
    if not _RUN_RE.fullmatch(run or ""):
        raise ValueError("Run label must match [a-z0-9-]{1,40}")
    if not 1 <= int(count) <= 20000:
        raise ValueError("Count must be between 1 and 20000")
    return [f"success+{run}-{i}@{SIMULATOR_DOMAIN}" for i in range(int(count))]


def resolve_load_recipients(run, count, mode="simulator", allow_non_simulator=False):
    """Resolve speed-test recipients for ``scripts/campaign_dev_load.py``.

    * ``mode="simulator"`` (default): generated simulator addresses.
    * ``mode="dev"``: legacy ``dev+relay131k-...@dtcdev.click`` addresses;
      requires ``allow_non_simulator=True`` (explicit override) because
      Dapier processes mail for that domain.
    """
    if mode == "simulator":
        emails = build_simulator_emails(run, count)
        return ensure_simulator_only(emails, allow_non_simulator=False)
    if mode == "dev":
        emails = [f"dev+relay131k-{run}-{i}@dtcdev.click" for i in range(int(count))]
        return ensure_simulator_only(emails, allow_non_simulator=allow_non_simulator)
    raise ValueError(f"Unknown load mode {mode!r}; expected 'simulator' or 'dev'")
