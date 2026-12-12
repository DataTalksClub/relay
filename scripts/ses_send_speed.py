#!/usr/bin/env python3
"""Direct SES send-speed probe via the SES mailbox simulator (Hub 957a6c27).

Default: sends only to ``success@simulator.amazonses.com`` (or unique
``success+<tag>-<i>@simulator.amazonses.com`` variants), measures wall
throughput, and reports the achieved send rate as JSON. Simulator sends
are throttled to the account's maximum send rate but don't consume daily
quota and never reach a Dapier-watched inbox.

Examples:

    uv run python scripts/ses_send_speed.py --count 50 --sender relay-dev@datatalks.club
    uv run python scripts/ses_send_speed.py --count 50 --sender X --recipient success@simulator.amazonses.com

Guard (t4173u): any recipient outside ``*@simulator.amazonses.com``
requires ``--allow-non-simulator``. There is no env-var bypass.
"""

import argparse
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import boto3

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

_GUARD_SPEC = importlib.util.spec_from_file_location(
    "send_speed_guard",
    PROJECT_ROOT / "mailing" / "services" / "send_speed_guard.py",
)
_guard = importlib.util.module_from_spec(_GUARD_SPEC)
_GUARD_SPEC.loader.exec_module(_guard)
SIMULATOR_DOMAIN = _guard.SIMULATOR_DOMAIN
SIMULATOR_SUCCESS = _guard.SIMULATOR_SUCCESS
build_simulator_emails = _guard.build_simulator_emails
ensure_simulator_only = _guard.ensure_simulator_only


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--count", type=int, default=20, help="Number of SES sends (1-20000). Default 20.")
    parser.add_argument("--sender", default="", help="Verified SES sender. Defaults to DEFAULT_FROM_EMAIL.")
    parser.add_argument(
        "--recipient",
        default="",
        help=f"Single simulator recipient to reuse. Default: unique success+...@{SIMULATOR_DOMAIN} set.",
    )
    parser.add_argument("--run-tag", default="", help="Label for unique simulator recipients. Defaults to timestamp.")
    parser.add_argument("--region", default="", help="AWS region. Defaults to AWS_REGION then us-east-1.")
    parser.add_argument(
        "--configuration-set", default="", help="SES configuration set. Defaults to AWS_SES_CONFIGURATION_SET."
    )
    parser.add_argument(
        "--allow-non-simulator",
        action="store_true",
        help="Explicit override: permit a non-simulator --recipient (separately approved real-inbox runs only).",
    )
    parser.add_argument(
        "--max-per-second", type=float, default=0, help="Optional client-side throttle (sends/sec, 0 = unlimited)."
    )
    return parser


def resolve_recipients(args):
    if args.recipient:
        emails = [args.recipient.strip().casefold()]
    else:
        tag = (args.run_tag or f"probe-{int(time.time())}").strip().lower()
        emails = build_simulator_emails(tag, args.count)
        if len(emails) != args.count:
            raise ValueError("Simulator recipient build mismatch")
    return ensure_simulator_only(emails, allow_non_simulator=args.allow_non_simulator)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 1 <= args.count <= 20000:
        parser.error("count must be between 1 and 20000")
    try:
        recipients = resolve_recipients(args)
    except ValueError as exc:
        print(json.dumps({"event": "speed_probe_refused", "error": str(exc)}))
        return 2
    if args.recipient and len(recipients) != 1:
        parser.error("single --recipient expected")
    # Reuse one address or cycle the unique set to reach --count sends.
    targets = recipients if not args.recipient else recipients * args.count

    sender = args.sender or os.environ.get("DEFAULT_FROM_EMAIL", "")
    if not sender:
        print(json.dumps({"event": "speed_probe_refused", "error": "missing --sender / DEFAULT_FROM_EMAIL"}))
        return 2
    region = args.region or os.environ.get("AWS_REGION", "") or "us-east-1"
    configuration_set = args.configuration_set or os.environ.get("AWS_SES_CONFIGURATION_SET", "")
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "relay.settings")
    importlib.import_module("django").setup()
    from mailing.ses import send_email as relay_send_email  # noqa: PLC0415

    ses = boto3.client("ses", region_name=region)

    interval = (1.0 / args.max_per_second) if args.max_per_second and args.max_per_second > 0 else 0
    started = time.monotonic()
    sent = 0
    message_ids = []
    try:
        for index in range(args.count):
            to_email = targets[index % len(targets)]
            # All sends funnel through the shared SES limiter in mailing/ses.py
            # (WP2 grep guard: no direct ses.send_email calls outside that module).
            message_id = relay_send_email(
                ses_client=ses,
                source=sender,
                to_email=to_email,
                subject=f"Relay SES speed probe {started:.0f} #{index}",
                html_body="<p>Relay SES send-speed probe via the SES mailbox simulator. No action needed.</p>",
                text_body="Relay SES send-speed probe via the SES mailbox simulator. No action needed.",
                configuration_set=configuration_set or None,
            )
            message_ids.append(message_id)
            sent += 1
            if interval and index + 1 < args.count:
                time.sleep(interval)
    except Exception as exc:  # noqa: BLE001 — report provider error as JSON, keep nonzero exit
        elapsed = time.monotonic() - started
        print(
            json.dumps(
                {
                    "event": "speed_probe_result",
                    "sent": sent,
                    "requested": args.count,
                    "elapsed_s": round(elapsed, 3),
                    "wall_rate_per_s": round(sent / elapsed, 2) if elapsed else None,
                    "simulator_only": True,
                    "recipient_sample": targets[0] if targets else SIMULATOR_SUCCESS,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        )
        return 1
    elapsed = time.monotonic() - started
    print(
        json.dumps(
            {
                "event": "speed_probe_result",
                "sent": sent,
                "requested": args.count,
                "elapsed_s": round(elapsed, 3),
                "wall_rate_per_s": round(sent / elapsed, 2) if elapsed else 0,
                "simulator_only": True,
                "recipient_sample": targets[0] if targets else SIMULATOR_SUCCESS,
                "unique_recipients": len(set(targets)),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
