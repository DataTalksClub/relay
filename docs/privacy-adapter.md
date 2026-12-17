# Relay privacy adapter

The DataOps privacy CLI can call Relay's management command to exercise
recipient export, erasure, independent absence verification and authorized
restore against a fixed synthetic person. The command creates a private SQLite
case with current Django model definitions. It leaves the configured Relay
database, mail provider, queues and object storage untouched. The deployment
workflow runs the round trip in the same image proven in development, inside a
network-disabled container.

Real subjects are disabled. The privacy owner must set an explicit retention
policy and approve source coverage and recipient fields before real processing
can be enabled.

## Run with DataOps

Point `--relay-adapter` at a trusted executable that passes arguments and
stdin through to Relay. For example, a launcher beside Relay's `manage.py`
can contain the following.

```sh
#!/bin/sh
set -eu
cd -- "$(dirname -- "$0")"
exec uv run python manage.py privacy_adapter "$@"
```

The launcher needs a Relay environment in which Django can initialize. In a
local development checkout, set `DEBUG=1` for the drill. DataOps and the
launcher need access to the same temporary case directory.

```sh
dataops privacy synthetic-check --synthetic --retention-seconds 60 \
  --relay-adapter /absolute/path/to/launcher --json
```

The CLI reports only counts and verification flags and cleans up the
disposable case when it exits. Relay can also run the drill directly with
`uv run python manage.py privacy_adapter --synthetic-check`.

## Operator protocol

Call `manage.py privacy_adapter --case-dir /private/path/to/new-case` with
one JSON object on stdin. Each request includes `"version": 1`,
`"mode": "synthetic"` and an `action` from the table. The process returns
one JSON object on stdout on success. Never copy the export, approvals,
case contents or key into operational logs or intake notes.

| Action | Additional fields | Result |
| --- | --- | --- |
| `init` | `retentionSeconds`, an explicit integer from 1 to 86,400 | Creates a new private case with a synthetic person and a control. |
| `export` | | Returns recipient records, planned counts, coverage and a case-bound approval digest. Persist the recipient file before proceeding. |
| `erase` | `approval`, `key` | Authenticates or durably writes the AES-256-GCM snapshot before deleting records in one transaction. Retry with the same approval and key if the acknowledgment is lost. |
| `verify` | | Runs an independent selection and reports absence and control-data integrity. |
| `authorize-restore` | | Issues a separate approval after erasure, once absence and archive availability have been checked. Request this only for an explicitly authorized restore. |
| `restore` | `approval`, `key` | Authenticates the case-bound snapshot and verifies exact row recovery in the isolated case database. |
| `expire` | | Unlinks the encrypted copy at or after its expiry and reports whether a copy remains. Restore is refused at expiry even before cleanup. |

Keep the 32-byte key outside the case and pass its base64 representation on
stdin only. An isolated restore can bring back original delivery and consent
rows for inspection. Keep the case database offline and never use it as an
application or worker database.

## Verified coverage

The drill covers contacts, subscriptions across two audiences, preferences,
tags, contact-source and list membership, engagement summaries, campaign and
transactional delivery rows, events, callbacks, send deduplication, newsletter
test sends, inbound mailbox delivery, blocked senders, and related DMARC
database rows. The recipient projection uses explicit fields. Opaque payloads,
rendered content, token hashes and binary data in the selected rows stay in
the encrypted restricted copy.

Coverage remains partial. The adapter reports raw MIME and object versions,
event Parquet and analytics caches, queues, provider and callback copies,
logs, backup retention and restore reconciliation, staff and sender data,
and free-form content or shared correspondence as unresolved. These require
source-specific selection, disposition and independent verification before
real processing. Relay's existing scoped subscriber erasure command has its
own contract.

## Suppression and the no-readd state

Scoped erasure never removes a contact's suppression. A contact that holds
only a global unsubscribe, with no client relationship, stays in place and
keeps the address unmailable. Removing that row needs an explicit privacy
owner decision and the operator endpoint described in "Erase one
suppression-only orphan contact" in [`admin-api.md`](admin-api.md).

`--synthetic-check` also runs that operator path against a separate private
SQLite case with synthetic addresses. It proves the following:

- A dry run comes first.
- A confirm without the matching contact id, or for a near-miss address, is
  refused.
- A suppressed contact that still has a subscription is refused, and its
  suppression is preserved.
- Exactly one row is deleted, and the address is verified absent.
- No other row changes and no subscription is created.
- Every attempt is audited.

The `suppressionOrphan` object in the output reports these as flags and counts
only.
