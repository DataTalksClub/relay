# DMARC ingestion and alerting (alert audit GAP-11, intake 04298cb8)

Ingestion is domain-generic: every enabled `InboundDomain` in `config/inbound-routes.json`
(`aishippinglabs.com`, `dtcdev.click`, `datatalks.club`) archives DMARC aggregate reports
(see `docs/inbound-routing.md`). Reports only arrive once the DNS `rua=` points at an
SES-inbound address:

| Domain | Required `_dmarc` TXT `rua=` | Extra DNS |
| --- | --- | --- |
| `aishippinglabs.com` | `mailto:team@aishippinglabs.com` (live) | none |
| `dtcdev.click` | `mailto:dmarc-reports@dtcdev.click` (live) | none |
| `datatalks.club` | `mailto:dmarc-reports@dtcdev.click` (MX is Google, so route via dtcdev.click) | `datatalks.club._report._dmarc.dtcdev.click TXT "v=DMARC1"` (RFC 7489 external destination authorization) |

## Alerting

`scripts/dmarc_alignment_alert.sh` (installed as `/home/alexey/tmp/bin/dmarc-alignment-alert.sh`
next to `incident-gate.sh`, cron weekly `MODE=weekly`; `dmarc_monthly_check.sh` runs
`MODE=monthly` and hands over its selector verdict) calls
`manage.py dmarc_alignment_check` and mails `dev@dtcdev.click` (From `alerts@dtcdev.click`,
ops-only, never `[USER-FACING]`, never Alexey) through `incident-gate.sh` when a domain is

- `FAIL`: unaligned (DKIM and SPF both not pass) volume above 2%, or at least 10 unaligned
  messages from IPs not listed with `--known-ip`;
- `MONITORING_GAP`: zero reports ingested in the window (7d weekly / 30d monthly), or the check
  itself could not run.

One FAIL + one RECOVERED per domain incident; a re-fail within 15m of RECOVERED is held 5m.
`DRILL=1 /home/alexey/tmp/bin/dmarc-alignment-alert.sh` sends `[DRILL]`-prefixed mail to
`dev@dtcdev.click` only, with isolated state (`DRILL_STATUS=OK` to drill the all-clear).
Tests: `mailing/tests/test_dmarc_alignment.py`.
