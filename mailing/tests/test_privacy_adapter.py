import base64
import json
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.exceptions import InvalidTag
from django.db import IntegrityError

from mailing.management.commands.privacy_adapter import synthetic_check
from mailing.services.privacy_case import ALIAS, CaseError, case_database, read_subject, run_case
from mailing.services.privacy_fixture import RESTRICTED_MARKER, SUBJECT


@pytest.fixture
def case(tmp_path, django_db_blocker):
    directory = tmp_path / "relay"
    clock = [datetime(2026, 12, 13, tzinfo=timezone.utc)]
    key = base64.b64encode(b"f" * 32).decode()

    def run(action, **options):
        request = {"version": 1, "mode": "synthetic", "action": action} | options
        return run_case(directory, request, clock=lambda: clock[0])

    with django_db_blocker.unblock():
        run("init", retentionSeconds=60)
        yield directory, clock, key, run


def test_synthetic_check_returns_only_sanitized_evidence(django_db_blocker):
    with django_db_blocker.unblock():
        result = synthetic_check()
    assert result["verifiedAbsent"] and result["restoredExactly"] and result["expiredCopyRemoved"]
    assert result["externalDispatches"] == 0
    assert len(result["counts"]) == 23
    assert sum(result["counts"].values()) == 24
    assert result["coverage"]["status"] == "partial"
    assert SUBJECT not in json.dumps(result)
    assert RESTRICTED_MARKER not in json.dumps(result)
    orphan = result["suppressionOrphan"]
    assert orphan["rowsDeleted"] == 1 and orphan["verifiedAbsent"] and orphan["subscriptionsCreated"] == 0
    assert orphan["refusedRelatedContact"] and orphan["relatedSuppressionPreserved"] and orphan["auditEntries"] == 6
    assert "example.test" not in json.dumps(result)


def test_refuses_real_subject_and_requires_explicit_retention_before_creating_directory(tmp_path):
    directory = tmp_path / "relay"
    options = {"version": 1, "mode": "synthetic", "action": "init"}
    with pytest.raises(CaseError, match="real_data_disabled"):
        run_case(directory, options | {"mode": "real", "retentionSeconds": 60})
    with pytest.raises(CaseError, match="invalid_request"):
        run_case(directory, options | {"subject": SUBJECT, "retentionSeconds": 60})
    with pytest.raises(CaseError, match="explicit_synthetic_retention_required"):
        run_case(directory, options)
    assert not directory.exists()


def test_case_requires_approval_and_authenticates_archive_before_restore(case):
    directory, _, key, run = case
    plan = run("export")
    assert plan["recipient"]["mailing.contact"][0]["email"] == SUBJECT
    assert RESTRICTED_MARKER not in json.dumps(plan["recipient"])
    with pytest.raises(CaseError, match="invalid_approval"):
        run("erase", approval="unknown", key=key)
    archive = directory / "restricted.aesgcm"
    assert not archive.exists()
    run("erase", approval=plan["approval"], key=key)
    ciphertext = archive.read_bytes()
    assert SUBJECT.encode() not in ciphertext
    assert RESTRICTED_MARKER.encode() not in ciphertext
    assert archive.stat().st_mode & 0o777 == 0o600
    with pytest.raises(CaseError, match="invalid_approval"):
        run("restore", approval="", key=key)
    auth = run("authorize-restore")
    with pytest.raises(InvalidTag):
        run("restore", approval=auth["approval"], key=base64.b64encode(b"g" * 32).decode())
    archive.write_bytes(ciphertext[:-1] + bytes([ciphertext[-1] ^ 1]))
    with pytest.raises(InvalidTag):
        run("restore", approval=auth["approval"], key=key)
    assert run("verify")["verifiedAbsent"]


def test_failed_delete_rolls_back_and_reuses_authenticated_archive(case):
    directory, _, key, run = case
    plan = run("export")
    with case_database(directory) as db, db.cursor() as cursor:
        original = read_subject()
        assert db.alias == ALIAS
        cursor.execute("""
            CREATE TRIGGER reject_contact_delete
            BEFORE DELETE ON contacts
            BEGIN SELECT RAISE(ABORT, 'fixture interruption'); END
        """)
    with pytest.raises(IntegrityError):
        run("erase", approval=plan["approval"], key=key)
    archive = directory / "restricted.aesgcm"
    saved = archive.read_bytes()
    with case_database(directory) as db, db.cursor() as cursor:
        assert read_subject() == original
        cursor.execute("DROP TRIGGER reject_contact_delete")
    assert run("erase", approval=plan["approval"], key=key)["counts"] == plan["counts"]
    assert archive.read_bytes() == saved
    assert run("verify")["controlUnchanged"]
    approval = run("authorize-restore")["approval"]
    for _ in range(2):
        assert run("restore", approval=approval, key=key)["restoredExactly"]


def test_expiry_blocks_restore_at_boundary_and_removes_copy_idempotently(case):
    directory, clock, key, run = case
    plan = run("export")
    run("erase", approval=plan["approval"], key=key)
    approval = run("authorize-restore")["approval"]
    assert run("expire")["restrictedCopy"]
    pending = directory / "restricted.pending"
    pending.write_bytes(b"interrupted ciphertext")
    clock[0] += timedelta(seconds=60)
    with pytest.raises(CaseError, match="snapshot_expired_or_missing"):
        run("restore", approval=approval, key=key)
    assert not run("expire")["restrictedCopy"]
    assert not run("expire")["restrictedCopy"]
    assert not (directory / "restricted.aesgcm").exists()
    assert not pending.exists()
    assert run("verify")["verifiedAbsent"]
