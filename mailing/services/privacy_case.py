"""Private case storage for the synthetic Relay operator adapter."""

import base64
import hashlib
import hmac
import json
import os
import secrets
import stat
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from fcntl import LOCK_EX, flock
from uuid import uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.apps import apps
from django.db import connections, transaction

from mailing.services.privacy_fixture import CONTROL, SUBJECT, seed
from mailing.services.privacy_records import (
    UNRESOLVED,
    counts,
    delete_records,
    recipient_export,
    restore_records,
    select_subject,
    snapshot,
)

ALIAS = "relay_privacy_fixture"
FORMAT = 1


class CaseError(Exception):
    pass


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def key_from(request):
    try:
        key = base64.b64decode(request["key"], validate=True)
        if len(key) == 32:
            return key
    except (KeyError, TypeError, ValueError):
        pass
    raise CaseError("invalid_key")


def require_approval(supplied, expected):
    if not expected or not isinstance(supplied, str) or not supplied.isascii() or not hmac.compare_digest(supplied, expected):
        raise CaseError("invalid_approval")


def check_private(info, kind):
    if not kind(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise CaseError("case_permissions")


@contextmanager
def case_database(path, *, create=False):
    if create:
        path.mkdir(mode=0o700)
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        check_private(os.fstat(directory), stat.S_ISDIR)
        flock(directory, LOCK_EX)
        database = path / "fixture.sqlite3"
        if create:
            fd = os.open(database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
        check_private(database.lstat(), stat.S_ISREG)

        # The configured Relay database is never selected. Create tables from
        # model definitions to avoid running application migrations or signals.
        connections.databases[ALIAS] = {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": str(database),
            "OPTIONS": {"init_command": "PRAGMA secure_delete=ON;"},
            "AUTOCOMMIT": True,
            "ATOMIC_REQUESTS": False,
            "CONN_MAX_AGE": 0,
            "CONN_HEALTH_CHECKS": False,
            "TIME_ZONE": None,
        }
        db = connections[ALIAS]
        try:
            if create:
                with db.schema_editor() as editor:
                    for model in apps.get_models():
                        if model._meta.can_migrate(db):
                            editor.create_model(model)
                with db.cursor() as cursor:
                    cursor.execute("CREATE TABLE privacy_state (id integer primary key, data text not null)")
            yield db
        finally:
            db.close()
            del connections[ALIAS]
            del connections.databases[ALIAS]
    finally:
        os.close(directory)


def sync_directory(path):
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def write_archive(path, encrypted):
    pending = path.with_suffix(".pending")
    pending.unlink(missing_ok=True)
    fd = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(encrypted)
        handle.flush()
        os.fsync(handle.fileno())
    pending.replace(path)
    sync_directory(path.parent)


def encrypt(path, key, state, records):
    nonce = secrets.token_bytes(12)
    header = encode([FORMAT, state["case"], state["approval"], state["expires"]])
    write_archive(path, nonce + AESGCM(key).encrypt(nonce, encode(records), header))


def decrypt(path, key, state):
    check_private(path.lstat(), stat.S_ISREG)
    data = path.read_bytes()
    header = encode([FORMAT, state["case"], state["approval"], state["expires"]])
    return json.loads(AESGCM(key).decrypt(data[:12], data[12:], header))


def fetch_state(db):
    with db.cursor() as cursor:
        cursor.execute("SELECT data FROM privacy_state WHERE id = 1")
        result = cursor.fetchone()
    if not result:
        raise CaseError("case_unavailable")
    return json.loads(result[0])


def save_state(db, state):
    with db.cursor() as cursor:
        cursor.execute("INSERT OR REPLACE INTO privacy_state VALUES (1, %s)", [encode(state).decode()])


def read_subject():
    return snapshot(select_subject(SUBJECT, ALIAS))


def assert_control_unchanged(state):
    if digest(snapshot(select_subject(CONTROL, ALIAS))) != state["control"]:
        raise CaseError("control_changed")


def run_case(path, request, *, clock=lambda: datetime.now(timezone.utc)):
    action = request.get("action")
    if type(request.get("version")) is not int or request["version"] != FORMAT or request.get("mode") != "synthetic":
        raise CaseError("real_data_disabled")
    if set(request) - {"version", "mode", "action", "retentionSeconds", "approval", "key"}:
        raise CaseError("invalid_request")
    if action not in {"init", "export", "erase", "verify", "authorize-restore", "restore", "expire"}:
        raise CaseError("invalid_action")
    if action == "init":
        retention = request.get("retentionSeconds")
        if type(retention) is not int or not 1 <= retention <= 86400:
            raise CaseError("explicit_synthetic_retention_required")

    archive = path / "restricted.aesgcm"
    result = {"version": FORMAT, "mode": "synthetic", "status": "ok", "action": action}
    with case_database(path, create=action == "init") as db:
        # Journal preparation before writing the archive. A lost process or a
        # rejected delete can leave ciphertext, but its expiry is already known.
        if action == "erase" and fetch_state(db)["phase"] == "ready":
            key_from(request)
            state = fetch_state(db)
            assert_control_unchanged(state)
            approval = digest([FORMAT, state["case"], read_subject()])
            require_approval(request.get("approval"), approval)
            expires = (clock() + timedelta(seconds=state["retention"])).isoformat()
            state.update(approval=approval, expires=expires, phase="prepared")
            save_state(db, state)
        with transaction.atomic(using=ALIAS):
            if action == "init":
                seed(ALIAS)
                save_state(db, {
                    "case": str(uuid4()), "retention": retention, "phase": "ready",
                    "control": digest(snapshot(select_subject(CONTROL, ALIAS))),
                })
                return result
            state = fetch_state(db)
            assert_control_unchanged(state)
            now = clock()
            if action == "export":
                if state["phase"] != "ready":
                    raise CaseError("export_unavailable")
                records = read_subject()
                return result | {
                    "counts": counts(records),
                    "recipient": recipient_export(records),
                    "coverage": {"status": "partial", "unresolved": UNRESOLVED},
                    "approval": digest([FORMAT, state["case"], records]),
                }
            if action == "verify":
                if state["phase"] != "erased" or any(counts(read_subject()).values()):
                    raise CaseError("absence_not_verified")
                return result | {"verifiedAbsent": True, "controlUnchanged": True, "counts": counts(read_subject())}
            if action == "expire":
                if state.get("expires") and now >= datetime.fromisoformat(state["expires"]):
                    archive.unlink(missing_ok=True)
                    archive.with_suffix(".pending").unlink(missing_ok=True)
                    sync_directory(path)
                return result | {"restrictedCopy": archive.exists() or archive.with_suffix(".pending").exists()}

            if action == "erase" and state["phase"] == "prepared":
                key = key_from(request)
                require_approval(request.get("approval"), state["approval"])
                if now >= datetime.fromisoformat(state["expires"]):
                    raise CaseError("snapshot_expired_or_missing")
                records = read_subject()
                if digest([FORMAT, state["case"], records]) != state["approval"]:
                    raise CaseError("preview_stale")
                if archive.exists():
                    if decrypt(archive, key, state) != records:
                        raise CaseError("archive_changed")
                else:
                    encrypt(archive, key, state, records)
                if clock() >= datetime.fromisoformat(state["expires"]):
                    raise CaseError("snapshot_expired_or_missing")
                delete_records(records, ALIAS)
                state["phase"] = "erased"
                if any(counts(read_subject()).values()):
                    raise CaseError("absence_not_verified")
                assert_control_unchanged(state)
                save_state(db, state)
                return result | {"counts": counts(records), "restrictedCopy": True}
            if action == "erase":
                require_approval(request.get("approval"), state["approval"])
                if state["phase"] != "erased" or any(counts(read_subject()).values()):
                    raise CaseError("absence_not_verified")
                if archive.exists():
                    decrypt(archive, key_from(request), state)
                return result | {"verifiedAbsent": True, "restrictedCopy": archive.exists()}

            if not state.get("expires") or now >= datetime.fromisoformat(state["expires"]) or not archive.is_file():
                raise CaseError("snapshot_expired_or_missing")
            if action == "authorize-restore":
                if state["phase"] != "erased" or any(counts(read_subject()).values()):
                    raise CaseError("absence_not_verified")
                state["restoreApproval"] = state.get("restoreApproval") or secrets.token_hex(32)
                save_state(db, state)
                return result | {"approval": state["restoreApproval"]}

            require_approval(request.get("approval"), state.get("restoreApproval", ""))
            records = decrypt(archive, key_from(request), state)
            if state["phase"] == "erased":
                if any(counts(read_subject()).values()):
                    raise CaseError("restore_collision")
                restore_records(records, ALIAS)
                state["phase"] = "restored"
                save_state(db, state)
            if read_subject() != records:
                raise CaseError("restore_not_verified")
            assert_control_unchanged(state)
            return result | {"restoredExactly": True, "isolatedDatabase": True, "counts": counts(records)}
