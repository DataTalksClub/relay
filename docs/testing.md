# Testing

Datamailer tests must not require real AWS credentials for normal local development or CI.

## Default Test Suite

Run:

```bash
make test
```

The default suite uses:

- Django unit/view tests.
- Pure Python worker helper tests.
- `botocore.stub.Stubber` for SES payload assertions.

LocalStack tests are intentionally outside the default collection path in
`tests_integration/`.

## Local AWS Tests

Run:

```bash
make test-aws-local
```

This starts LocalStack through Docker Compose, waits for its health endpoint, and
runs the integration tests against `http://localhost:4566`.

Local AWS tests are marked with:

```python
pytestmark = pytest.mark.aws_local
```

These tests use LocalStack for SQS wiring. They create unique queue names per test and do not depend on real AWS resources.
They live in `tests_integration/` so normal `pytest` runs do not report
environment-dependent skips.

## What Uses Mocks

SES correctness should primarily use `botocore.stub.Stubber`. LocalStack SES support can be useful for smoke tests, but the important checks are exact payloads and how the app handles returned message IDs.

Lambda workers should expose pure Python handlers that accept AWS event dictionaries. Tests invoke those handlers directly with SQS-shaped events instead of trying to run Lambda inside LocalStack.

## AWS Safety Rules

- Test settings use fake credentials.
- Tests that call AWS-compatible endpoints must pass `endpoint_url`.
- Real AWS credentials are reserved for staging smoke tests.
- Standard SQS is at-least-once, so worker tests must cover idempotency as sender logic is added.

## Sandbox SES Event Smoke

Run the SES mailbox simulator event path only against an applied sandbox:

```bash
make smoke-sandbox-ses-events
```

The command preflights the configured SES sender identity before sending. If no verified email sender is available, it prints a warning and skips the live simulator sends without requiring SES production access.

Before running this command locally, make sure the normal Django runtime is ready:

- `.env` exists, for example from `make setup`.
- The local database is reachable.
- Migrations have been applied with `make migrate`.

The smoke creates temporary transactional-message rows in the configured local database, sends three SES mailbox simulator messages, waits for SES to publish the related SNS/SQS events, runs the webhook worker path, and verifies delivery, bounce, and complaint effects in the database. SES can emit multiple notifications for one send, so the command drains SQS until the expected database effects are observed or the timeout expires.

## Send-Speed Tests

Every send-speed (throughput) test of the Relay SES sender goes to the SES
mailbox simulator (`success@simulator.amazonses.com` and the other
`@simulator.amazonses.com` addresses), never to real inboxes. Rule from
Alexey, 2026-12-01; Hub intake `957a6c27`.

Why the simulator:

- SES throttles simulator sends to the account's maximum send rate, so the
  test still shows the real throughput.
- Simulator sends don't count toward the daily sending quota.
- They never reach an inbox that Dapier watches, so a test can't trigger
  automation loops (the 16 Nov 2026 incident cost about 60,000 Dapier runs).

Do not use real subscriber lists, dev@, alexey@ or any watched mailbox as
speed-test recipients. A speed test that needs real-inbox delivery is a
separate, explicitly approved run.

Default speed-test entry points (simulator-only unless overridden):

```bash
# Lightweight direct-SES probe (default: 20 simulator sends, JSON rate report)
uv run python scripts/ses_send_speed.py --count 50 --sender relay-dev@datatalks.club

# Full campaign-lane capacity proof (default: simulator recipients)
RELAY_LOAD_RUN=20261212-a RELAY_LOAD_COUNT=6000 \
  uv run python manage.py shell < scripts/campaign_dev_load.py
```

Guard (`t4173u`): both entry points refuse any non-`@simulator.amazonses.com`
recipient without an explicit override (`--allow-non-simulator` for the
probe; `RELAY_LOAD_MODE=dev` + `RELAY_LOAD_ALLOW_NON_SIMULATOR=1` for the
campaign proof, legacy `dev+...@dtcdev.click` path only). The override is
for separately approved runs; Dapier processes mail for `dtcdev.click`, so
bulk sends there are never routine.
