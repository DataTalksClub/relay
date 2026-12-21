"""Coolify deploy verification helper (Relay).

Root cause it encodes: a Coolify *service* made of N compose services
reports aggregate ``status == "running:healthy"`` only when every
healthchecked container is healthy. Relay's compose templates define a
``healthcheck`` on ``web`` only, so the aggregate stays
``running:unknown`` forever and the old workflow (poll aggregate ==
``running:healthy`` 96x5s) always burned ~8 minutes before falling
through to the /health/ready curl.

Follow-up false positive (intake 2f3aed4b, prod run 40152657824): the
per-application fix (301be94) gates on
``GET /api/v1/services/<uuid> -> applications[]`` image + running state,
but ``applications[].image`` is Coolify's *desired* state from the PATCH,
not the running container. It flips to the new tag instantly while the
old containers still serve traffic, so the gate passes with
``elapsed_s=0`` before the new containers log. The authoritative proof
that the NEW release is running is the public app serving the new
release identity from ``/health/ready`` (``image_tag``/``source_sha``
baked into the image at build time).

The workflow requires all three forms of evidence:
  * Coolify half: every application image == expected pinned image, every
    status startswith "running", no fatal state (exited/dead/unhealthy).
    Fatal fails fast; anything else keeps polling.
  * Release half: ``GET <public>/health/ready`` returns
    ``{"status": "ready", "image_tag": <want>, ...}``. An old tag, a
    missing tag (pre-fix container), or a non-ready status keeps polling;
    only a matching ready payload proves the rolling follower promoted
    the new containers. Failures to fetch are transient and keep polling
    until the deadline.
  * Actual Docker containers: the exact compose service set has been
    replaced since a host-clock baseline taken before dispatch; every
    container has the pinned image and is running, with any configured
    healthcheck healthy. The environment-restricted SSH inspection returns
    only identity/state fields, never environment variables.

Health start period (intake 6379d121, prod run 45195819190): workers use a
heartbeat healthcheck with ``start_period: 120s`` and ``retries: 1``. During
a full rolling restart a freshly created worker can briefly report
``unhealthy`` before its first heartbeat lands, then turn healthy a minute
later. Only Docker evidence carries the container age, so ``unhealthy`` is
fatal there once the new container is older than the startup grace
(:data:`UNHEALTHY_GRACE_SECONDS`, measured on the host clock from the
container's creation). Coolify's ``unhealthy`` (aggregate or per-app) has no
age, so it holds readiness without failing fast; Docker still fails the deploy
for a container that stays unhealthy. ``exited``/``dead``/``failed`` still
fail fast immediately.

The service aggregate must have settled to running (running:unknown is
valid for workers without healthchecks). Public readiness bypasses caches.

Stale rows (intake c4c61e75, prod run 49267627701): compose services removed
earlier stay in ``applications[]`` as exited on the previous image, and the
rollout resurrects them until they are stopped. A fail-fast on any
exited/dead/failed row therefore kills the deploy while the real rollout
is still starting. Rows the operator excludes from the Coolify status are
skipped entirely, and a fatal state only fails fast on the expected image;
anything else keeps polling until the deadline.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

FATAL_SUBSTRINGS = ("exited", "dead", "failed")

# Worker healthchecks: start_period 120s, then a heartbeat must be younger than
# 105s, checked every 15s with retries 1. 300s covers start period, heartbeat
# window and a check interval with margin; a container still unhealthy after
# that is a real failure.
DEFAULT_UNHEALTHY_GRACE_SECONDS = 300.0

EPOCH_BASELINE = {"observed_at": "1970-01-01T00:00:00+00:00", "containers": []}


def _status(app: dict) -> str:
    return str(app.get("status", "") or "")


def _name(app: dict) -> str:
    for key in ("name", "service", "service_name"):
        value = app.get(key)
        if value:
            return str(value)
    return ""


def describe_applications(applications: list[dict]) -> str:
    parts = []
    for app in applications or []:
        parts.append(
            f"name={_name(app) or '?'} image={app.get('image')} status={_status(app)}"
        )
    return "; ".join(parts) if parts else "<no applications>"


def coolify_ready(applications: list[dict] | None, want_image: str | dict[str, str],
                  new_services: frozenset = frozenset()) -> tuple[bool, str, bool]:
    """Evaluate one Coolify poll.

    Returns (ready, reason, fatal). ``fatal`` means the deploy is
    definitively broken (e.g. a NEW container exited/dead/failed) and the
    caller should fail fast instead of polling to the deadline. Non-fatal
    not-ready (old image, starting, restarting, unhealthy, missing list)
    means keep polling; a deadline expiry still fails the job. Coolify's
    ``unhealthy`` carries no container age, so a worker inside its health
    start period looks the same as a broken one; the age-aware Docker gate
    (:func:`runtime_ready`) decides when unhealthy becomes fatal.

    Stale rows excluded from the Coolify status (removed compose services
    that Coolify keeps reporting, e.g. intake c4c61e75) are skipped: they
    are not part of this rollout and must not fail it. Likewise a fatal
    state on an OLD image is a draining/stale container, not a crash of
    the release being deployed -- only a fatal state on ``want_image``
    proves the new container is broken. (A service added by this deploy
    still reports "exited" until Coolify first starts it; see
    ``new_services``.)

    NOTE: ``ready=True`` here alone does NOT prove the new containers
    run -- ``applications[].image`` is Coolify's desired state and flips
    the instant the compose PATCH lands. Callers must ALSO require
    :func:`release_matches` on the public ``/health/ready`` payload.
    """
    if not applications:
        return False, "no applications in Coolify response yet", False
    problems: list[str] = []
    skipped: list[str] = []
    fatal = False
    evaluated = 0
    seen = set()
    for app in applications:
        label = _name(app) or "?"
        if app.get("exclude_from_status"):
            skipped.append(label)
            continue
        expected = want_image
        if isinstance(want_image, dict):
            if label not in want_image or label in seen:
                problems.append(f"{label}: unexpected or duplicate Coolify application")
                continue
            seen.add(label)
            expected = want_image[label]
        evaluated += 1
        image = str(app.get("image", "") or "")
        status = _status(app)
        lowered = status.lower()
        if image != expected:
            problems.append(f"{label}: image {image!r} != {expected!r}")
        if not status.startswith("running"):
            problems.append(f"{label}: status {status!r} not running")
        elif "unhealthy" in lowered:
            problems.append(f"{label}: status {status!r} not healthy yet")
        # A fatal state on the previous release is a draining container or a
        # stale row, not a crash of this rollout -- keep polling. A service
        # added by this deploy reports "exited" until Coolify first starts
        # it; that is not a crash. A real crash of the new container is
        # still fatal through this gate and runtime_ready's Docker evidence.
        if image != expected:
            continue
        fatal_tokens = tuple(t for t in FATAL_SUBSTRINGS if not (label in new_services and t == "exited"))
        if any(token in lowered for token in fatal_tokens):
            problems.append(f"{label}: fatal status {status!r}")
            fatal = True
    if isinstance(want_image, dict) and (missing := sorted(want_image.keys() - seen)):
        problems.append(f"missing expected Coolify applications {missing}")
    if problems:
        skipped_note = f"; skipped excluded: {', '.join(skipped)}" if skipped else ""
        return False, "; ".join(problems) + skipped_note, fatal
    skipped_note = f" (skipped excluded: {', '.join(skipped)})" if skipped else ""
    return True, f"all {evaluated} apps on expected images and running{skipped_note}", False


def release_matches(payload: dict | None, want_tag: str, want_sha: str | None = None) -> tuple[bool, str]:
    """Evaluate one public ``/health/ready`` payload against the release.

    Returns (matched, reason). Never fatal: an old tag, a missing tag
    (pre-fix container serving only ``status``), a non-ready status, or
    a malformed payload all mean "the new release is not serving yet --
    keep polling". A deadline expiry still fails the job, and a Coolify
    fatal alongside it fails fast via :func:`coolify_ready`.

    When the expected SHA is supplied, both baked release fields must
    match. Missing identity is never proof of the expected release.
    """
    if not isinstance(payload, dict):
        return False, "health payload is not a JSON object yet"
    status = str(payload.get("status", "") or "")
    if status != "ready":
        return False, f"health status {status!r} != 'ready'"
    got_tag = payload.get("image_tag", "")
    if not got_tag:
        return False, "health payload has no image_tag (old container still serving)"
    if str(got_tag) != str(want_tag):
        return False, f"health image_tag {got_tag!r} != {want_tag!r} (old release still serving)"
    if want_sha:
        got_sha = str(payload.get("source_sha", "") or "")
        if got_sha != str(want_sha):
            return False, f"health source_sha {got_sha!r} != {want_sha!r}"
    return True, f"public app serves {want_tag}"


def deploy_ready(
    applications: list[dict] | None,
    want_image: str | dict[str, str],
    health_payload: dict | None,
    want_tag: str,
    want_sha: str | None = None,
    new_services: frozenset = frozenset(),
) -> tuple[bool, str, bool]:
    """Combined gate: Coolify desired-state AND public release must agree.

    Returns (ready, reason, fatal). ``fatal`` comes only from the Coolify
    half (exited/dead/failed). A Coolify-ready + old-release
    combination -- the 40152657824 false positive -- is explicitly
    NOT ready and NOT fatal: keep polling until the new containers
    serve, or the deadline expires.
    """
    cool_ok, cool_reason, fatal = coolify_ready(applications, want_image, new_services)
    if fatal:
        return False, f"coolify fatal: {cool_reason}", True
    rel_ok, rel_reason = release_matches(health_payload, want_tag, want_sha)
    if not cool_ok:
        return False, f"coolify not ready: {cool_reason}; release: {rel_reason}", False
    if not rel_ok:
        return False, f"coolify reports new image but public app not on release yet: {rel_reason}", False
    return True, f"coolify ready and {rel_reason}", False


def service_ready(service: dict, want_image: str | dict[str, str], payload: dict | None,
                  want_tag: str, want_sha: str, new_services: frozenset = frozenset()) -> tuple[bool, str, bool]:
    """Wait for the service rollout as well as the public rolling follower.

    Service deploy responses on this Coolify installation contain only a
    resource UUID, not an application deployment UUID. Its starting aggregate
    can coexist with stale per-app running metadata. Require a settled running
    aggregate, while allowing running:unknown for workers without healthchecks.
    """
    ready, reason, fatal = deploy_ready(
        service.get("applications"), want_image, payload, want_tag, want_sha, new_services
    )
    status = str(service.get("status", "") or "").lower()
    # starting:unhealthy and running:unhealthy are normal while new workers
    # are inside their health start period; the age-aware Docker gate fails a
    # container that stays unhealthy. Crashed services still fail fast.
    service_fatal = any(s in status for s in ("failed", "exited", "dead"))
    if fatal or service_fatal:
        return False, f"aggregate={status}; {reason}", True
    if not status.startswith("running"):
        return False, f"aggregate={status} not running; {reason}", False
    if "unhealthy" in status:
        return False, f"aggregate={status} not healthy yet; {reason}", False
    return ready, f"aggregate={status}; {reason}", False


def _parse_time(value: str) -> datetime:
    # Docker reports nanoseconds; fromisoformat accepts at most microseconds.
    value = value.replace("Z", "+00:00")
    head, sep, tail = value.partition(".")
    if sep:
        digits = len(tail) - len(tail.lstrip("0123456789"))
        tail = tail[:min(digits, 6)] + tail[digits:]
        value = f"{head}.{tail}" if tail[:1].isdigit() else head + tail
    return datetime.fromisoformat(value)


def runtime_ready(snapshot: dict, baseline: dict, names: set[str], want: str | dict[str, str],
                  unhealthy_grace: float = DEFAULT_UNHEALTHY_GRACE_SECONDS, *,
                  digests: dict[str, str] | None = None) -> tuple[bool, str, bool]:
    """Actual Docker evidence, including replacement on same-tag redeploys.

    A new container that is ``unhealthy`` is fatal only once it is older than
    ``unhealthy_grace`` seconds (host clock: snapshot ``observed_at`` minus
    container ``created``); before that it is still in its health start
    period and merely not ready. Without a snapshot timestamp the age is
    unknown and unhealthy stays fatal (fail closed).
    """
    containers = snapshot.get("containers") or []
    by_name = {item["name"]: item for item in containers}
    started_after = datetime.fromisoformat(baseline["observed_at"])
    old_ids = {item["id"] for item in baseline.get("containers", [])}
    observed = snapshot.get("observed_at")
    observed_at = _parse_time(observed) if observed else None
    starting: list[str] = []
    # Check all new containers before transient set/image checks, so a failed
    # new worker cannot be hidden by another worker still being replaced.
    for item in containers:
        created = _parse_time(item["created"])
        if item["id"] in old_ids or created <= started_after:
            continue
        if item["status"] in {"exited", "dead"}:
            return False, f"runtime {item['name']}: failed {item['status']}/{item['health']}", True
        if item["health"] == "unhealthy":
            age = None if observed_at is None else (observed_at - created).total_seconds()
            if age is None or age >= unhealthy_grace:
                shown = "unknown" if age is None else f"{age:.0f}s"
                return False, (f"runtime {item['name']}: failed {item['status']}/unhealthy "
                               f"after startup grace (age {shown} >= {unhealthy_grace:.0f}s)"), True
            starting.append(f"{item['name']} (age {age:.0f}s)")
    if starting:
        return False, (f"runtime unhealthy within {unhealthy_grace:.0f}s startup grace, waiting: "
                       + ", ".join(starting)), False
    if not names or set(by_name) != names or len(containers) != len(names):
        return False, "runtime container set does not match expected services", False
    for name in sorted(names):
        item = by_name[name]
        created = _parse_time(item["created"])
        expected = want[name] if isinstance(want, dict) else want
        if item["id"] in old_ids or created <= started_after or item["image"] != expected:
            return False, f"runtime {name}: old container/image still present", False
        if digests is not None and item["image_id"] != digests[name]:
            return False, f"runtime {name}: image digest differs from the release plan", True
        if item["status"] != "running" or not item["image_id"] or item["health"] not in {None, "healthy"}:
            return False, f"runtime {name}: not running/healthy yet", False
    image_summary = "expected images" if isinstance(want, dict) else want
    return True, f"all {len(names)} actual containers replaced and running on {image_summary}", False


def inspect_runtime(timeout=30):
    command = [
        "ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10",
        "-o", f"UserKnownHostsFile={os.environ['RELAY_VERIFY_KNOWN_HOSTS']}",
        "-i", os.environ["RELAY_VERIFY_SSH_KEY"], os.environ["PREFLIGHT_TARGET"],
        f"{os.environ['PREFLIGHT_ENVIRONMENT']} inspect",
    ]
    result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=timeout)
    return json.loads(result.stdout)


def fetch_public_ready(public_ready_url: str, timeout: float = 15.0) -> dict | None:
    """Fetch one uncached ``/health/ready`` payload, returning ``None`` on transient error."""
    public_url = urlsplit(public_ready_url)
    query = parse_qsl(public_url.query, keep_blank_values=True)
    query.append(("relay_verify", str(time.time_ns())))
    url = urlunsplit(public_url._replace(query=urlencode(query)))
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "Cache-Control": "no-cache, no-store"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read() or b"{}")
    except Exception:
        return None


def retry_already_converged(
    run_attempt: int | str | None,
    live_compose: dict,
    wanted_compose: dict,
    service: dict,
    health_payload: dict | None,
    snapshot: dict,
    want_image: str,
    want_tag: str,
    want_sha: str,
    *,
    expected_digest: str | None = None,
) -> bool:
    """Return True only on a job retry when the target release is already fully live.

    A fresh workflow run (``run_attempt <= 1``) always returns ``False`` so a
    manual ``workflow_dispatch`` still forces replacement. On ``run_attempt > 1``
    (e.g. a retry after a post-deploy step failed), skipping a redundant
    ``POST /api/v1/deploy?force=true`` avoids recreating already-healthy
    containers a second time on the same image tag and tripping
    ``H5_container_restart_burst``.
    """
    try:
        attempt = int(run_attempt or 1)
    except (TypeError, ValueError):
        return False
    if attempt <= 1 or live_compose != wanted_compose:
        return False
    names = set((wanted_compose.get("services") or {}).keys())
    if not names:
        return False
    svc_ok, _, svc_fatal = service_ready(service, want_image, health_payload, want_tag, want_sha)
    if not svc_ok or svc_fatal:
        return False
    digests = {name: expected_digest for name in names} if expected_digest else None
    rt_ok, _, rt_fatal = runtime_ready(snapshot, EPOCH_BASELINE, names, want_image, digests=digests)
    return rt_ok and not rt_fatal


def resolve_timeout() -> float:
    """Verification budget in seconds; production overrides the 300 default."""
    try:
        return float(os.environ.get("RELAY_VERIFY_TIMEOUT_SECONDS", "") or 300)
    except ValueError:
        return 300.0


def resolve_unhealthy_grace() -> float:
    """Seconds a new container may report unhealthy before it is fatal."""
    try:
        return float(os.environ.get("RELAY_VERIFY_UNHEALTHY_GRACE_SECONDS", "") or DEFAULT_UNHEALTHY_GRACE_SECONDS)
    except ValueError:
        return DEFAULT_UNHEALTHY_GRACE_SECONDS


def verify(*, timeout: float | None = None, interval: float = 5) -> int:
    """Shared workflow entrypoint; monotonic deadline includes HTTP requests."""
    base = os.environ["COOLIFY_URL"].rstrip("/")
    token = os.environ["COOLIFY_TOKEN"]
    uuid = os.environ["COOLIFY_SERVICE_UUID"]
    want_tag = os.environ["IMAGE_TAG"]
    want_sha = os.environ["SOURCE_SHA"]
    want = f"{os.environ['IMAGE_REF']}:{want_tag}"
    baseline = json.loads(Path(".tmp/relay-container-baseline.json").read_text())
    names = set(json.loads(os.environ["EXPECTED_SERVICES"]))
    digests = None
    if "EXPECTED_IMAGES" in os.environ:
        want = json.loads(os.environ["EXPECTED_IMAGES"])
        digests = json.loads(os.environ["EXPECTED_IMAGE_DIGESTS"])
        if set(want) != names or set(digests) != names:
            raise ValueError("Expected image and digest maps must cover the exact planned service set")
    # Services this deploy adds (absent before it), e.g. a new worker.
    # Without named baseline evidence nothing counts as new (keep fail-fast).
    baseline_names = {item.get("name") for item in baseline.get("containers", [])}
    new_services = frozenset() if None in baseline_names or not baseline_names else frozenset(names - baseline_names)
    public_url = urlsplit(os.environ["PUBLIC_READY_URL"])
    if timeout is None:
        # A promotion's rolling restart (queued deploy, every service replaced,
        # follower promoted to the public route) can outlast the historic
        # 300-second default; production overrides it per workflow.
        timeout = resolve_timeout()
    unhealthy_grace = resolve_unhealthy_grace()
    start = time.monotonic()
    deadline = start + timeout
    last = "no successful poll"

    def fetch(request, request_timeout):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("verification deadline reached")
        with urllib.request.urlopen(request, timeout=min(request_timeout, remaining)) as response:
            return json.loads(response.read() or b"{}")

    while time.monotonic() < deadline:
        service = None
        payload = None
        try:
            service = fetch(urllib.request.Request(
                f"{base}/api/v1/services/{uuid}",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            ), 30)
            if not isinstance(service, dict):
                raise ValueError("service response is not an object")
        except Exception as exc:
            # Do not log exception bodies/URLs: these may contain credentials.
            last = f"transient Coolify fetch error: {type(exc).__name__}"
        else:
            # Public readiness must bypass intermediary caches on every poll.
            query = parse_qsl(public_url.query, keep_blank_values=True)
            query.append(("relay_verify", str(time.time_ns())))
            url = urlunsplit(public_url._replace(query=urlencode(query)))
            try:
                payload = fetch(urllib.request.Request(url, headers={
                    "Accept": "application/json", "Cache-Control": "no-cache, no-store",
                }), 15)
            except Exception as exc:
                last = f"transient public health fetch error: {type(exc).__name__}"
            ready, reason, fatal = service_ready(service, want, payload, want_tag, want_sha, new_services)
            last = reason
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("verification deadline reached")
                runtime = inspect_runtime(timeout=min(30, remaining))
                runtime_ok, runtime_reason, runtime_fatal = runtime_ready(
                    runtime, baseline, names, want, unhealthy_grace, digests=digests,
                )
                ready = ready and runtime_ok
                fatal = fatal or runtime_fatal
                last = f"{reason}; {runtime_reason}"
            except Exception as exc:
                ready = False
                last = f"{reason}; transient runtime inspection: {type(exc).__name__}"
            if fatal:
                print(f"::error::Coolify deploy failed fast: {last}", flush=True)
                return 1
            if ready and time.monotonic() < deadline:
                print(f"coolify verify done ready=True elapsed_s={time.monotonic() - start:.1f} {last}", flush=True)
                return 0
        print(f"coolify verify: {last}", flush=True)
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(interval, remaining))
    print(f"::error::coolify verify done ready=False elapsed_s={time.monotonic() - start:.1f} {last}", flush=True)
    return 1


if __name__ == "__main__":
    if sys.argv[1:] == ["snapshot"]:
        Path(".tmp").mkdir(exist_ok=True)
        Path(".tmp/relay-container-baseline.json").write_text(json.dumps(inspect_runtime()))
        print("Recorded pre-deploy runtime container baseline")
    elif sys.argv[1:]:
        raise SystemExit("Expected no arguments or 'snapshot'")
    else:
        raise SystemExit(verify())
