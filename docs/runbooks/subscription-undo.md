# Undo subscriptions created by an import or push

`manage.py undo_subscriptions` removes subscriptions an import
(`/api/contacts/imports`, `import_audience_csv`) or a client push
(`POST /api/contacts`) created. It deletes rows; it never marks anyone
unsubscribed, and it never touches an `unsubscribed` row.

Select by the tag the import applied (give every backfill a unique tag) or by
subscription id. Exactly one of `--dry-run` / `--confirm` is required, and
every run writes an `OperatorAudit` row (`subscription.undo_dry_run` /
`subscription.undo`) with counts and subscription ids, never addresses.

```bash
# 1. See what would be removed
python manage.py undo_subscriptions --audience dtc --client dtc-newsletter \
  --tag backfill-2026-12-07 --operator <you> --reason "<why>" --dry-run
# 2. Apply
python manage.py undo_subscriptions --audience dtc --client dtc-newsletter \
  --tag backfill-2026-12-07 --operator <you> --reason "<why>" --confirm
# By id (one per line in the file, or repeat --subscription-id)
python manage.py undo_subscriptions --audience dtc --client dtc-newsletter \
  --ids-file ids.txt --operator <you> --dry-run
```

Rules:

- Tag mode removes only subscriptions created by the tagged push (created no
  more than 5 minutes before the tag was applied). A subscription that already
  existed and was only updated is reported as `skipped_preexisting` and kept;
  undo it by id after review.
- `--created-after <ISO time>` narrows either mode.
- A contact row is deleted only when the same push created it, nothing else
  references it, and it has no global unsubscribe, bounce or complaint.
  Otherwise only its subscription (and the undo tag) goes. `--keep-contacts`
  keeps every contact row.
- Output is JSON with counts only.
