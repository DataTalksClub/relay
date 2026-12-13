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

from mailing.services.privacy_case import FORMAT, CaseError, run_case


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
