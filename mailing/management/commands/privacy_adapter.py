import base64
import json
import secrets
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from cryptography.exceptions import InvalidTag
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError
from django.db.models import ProtectedError

from mailing import models as m
from mailing.services.privacy_case import ALIAS, FORMAT, CaseError, case_database, run_case
from mailing.services.suppression_orphan import erase_suppression_orphan

ORPHAN = "relay-privacy-orphan@example.test"
SUPPRESSED_MEMBER = "relay-privacy-suppressed-member@example.test"


def suppression_orphan_check():
    """Round-trip the operator orphan erasure against a private SQLite case.

    Mirrors case 0efd037c with synthetic addresses: a global unsubscribe left a
    contact with no client relationship. The configured Relay database is never
    selected.
    """
    with TemporaryDirectory(prefix="relay-orphan-") as root, case_database(Path(root) / "case", create=True):
        db = m.Contact.objects.using(ALIAS)
        now = datetime.now(timezone.utc)
        org = m.Organization.objects.using(ALIAS).create(name="Synthetic", slug="synthetic")
        client = m.Client.objects.using(ALIAS).create(organization=org, name="Synthetic", slug="synthetic")
        audience = m.Audience.objects.using(ALIAS).create(organization=org, name="Synthetic", slug="synthetic")
        orphan = db.create(email=ORPHAN, global_unsubscribed_at=now)
        member = db.create(email=SUPPRESSED_MEMBER, global_unsubscribed_at=now)
        m.Subscription.objects.using(ALIAS).create(contact=member, client=client, audience=audience,
                                                   status="unsubscribed")
        before = list(db.exclude(pk=orphan.pk).values()), list(m.Subscription.objects.using(ALIAS).values())

        def run(email, **options):
            return erase_suppression_orphan(email=email, reason="synthetic check", using=ALIAS, **options)

        preview = run(ORPHAN)
        near_miss = run(ORPHAN[1:], confirm=True, contact_id=orphan.pk)
        mismatch = run(ORPHAN, confirm=True, contact_id=member.pk)
        related = run(SUPPRESSED_MEMBER, confirm=True, contact_id=member.pk)
        erased = run(ORPHAN, confirm=True, contact_id=preview["contact_id"])
        retry = run(ORPHAN, confirm=True, contact_id=orphan.pk)
        member.refresh_from_db(using=ALIAS)
        after = list(db.values()), list(m.Subscription.objects.using(ALIAS).values())
        audits = m.OperatorAudit.objects.using(ALIAS).count()
        if not (
            preview["eligible"] and not preview["erased"]
            and near_miss["refusal"] == "not_found" and mismatch["refusal"] == "contact_mismatch"
            and related["refusal"] == "has_related_rows"
            and erased["erased"] and erased["rows_deleted"] == 1 and erased["verified_absent"]
            and retry["refusal"] == "not_found"
            and not db.filter(normalized_email=ORPHAN).exists()
            and member.global_unsubscribed_at is not None and after == before
            and all(r["subscriptions_created"] == 0 for r in (preview, near_miss, mismatch, related, erased, retry))
            and audits == 6
        ):
            raise CaseError("suppression_orphan_check_failed")
    return {
        "rowsDeleted": erased["rows_deleted"],
        "verifiedAbsent": True,
        "dryRunFirst": True,
        "refusedWithoutMatchingId": True,
        "refusedNearMiss": True,
        "refusedRelatedContact": True,
        "relatedSuppressionPreserved": True,
        "otherRowsUnchanged": True,
        "subscriptionsCreated": 0,
        "auditEntries": audits,
    }


def synthetic_check():
    with TemporaryDirectory(prefix="relay-privacy-") as root:
        path = Path(root) / "case"
        key = base64.b64encode(secrets.token_bytes(32)).decode()
        started = datetime.now(timezone.utc)

        def run(action, *, now=started, **extra):
            return run_case(path, {"version": FORMAT, "mode": "synthetic", "action": action, **extra}, clock=lambda: now)

        run("init", retentionSeconds=60)
        export = run("export")
        erased = run("erase", approval=export["approval"], key=key)
        retry = run("erase", approval=export["approval"], key=key)
        absence = run("verify")
        authorization = run("authorize-restore")
        restored = run("restore", approval=authorization["approval"], key=key)
        expiry = run("expire", now=started + timedelta(seconds=60))
        if not (
            all(export["counts"].values())
            and export["counts"] == erased["counts"] == restored["counts"]
            and retry["verifiedAbsent"] and absence["verifiedAbsent"] and absence["controlUnchanged"]
            and restored["restoredExactly"] and not expiry["restrictedCopy"]
        ):
            raise CaseError("synthetic_check_failed")
        return {
            "status": "ok",
            "mode": "synthetic",
            "version": FORMAT,
            "coverage": export["coverage"],
            "counts": export["counts"],
            "verifiedAbsent": True,
            "eraseRetryVerified": True,
            "controlUnchanged": True,
            "restoredExactly": True,
            "expiredCopyRemoved": True,
            "externalDispatches": 0,
            "suppressionOrphan": suppression_orphan_check(),
        }


class Command(BaseCommand):
    help = "Run a synthetic Relay privacy case from one JSON request on stdin."
    requires_system_checks = []

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--case-dir", type=Path)
        mode.add_argument("--synthetic-check", action="store_true")

    def handle(self, *args, **options):
        try:
            if options["synthetic_check"]:
                result = synthetic_check()
            else:
                request = json.loads(sys.stdin.buffer.read(8193))
                if not isinstance(request, dict):
                    raise CaseError("invalid_request")
                result = run_case(options["case_dir"].absolute(), request)
        except CaseError as error:
            raise CommandError(str(error)) from None
        except (ValueError, KeyError, TypeError, OSError, InvalidTag, DatabaseError, ProtectedError):
            # Tracebacks and backend exception strings can contain case contents.
            raise CommandError("privacy_operation_failed") from None
        self.stdout.write(json.dumps(result, sort_keys=True))
