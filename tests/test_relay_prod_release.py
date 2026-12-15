import base64
import json
from unittest.mock import patch

import pytest
import yaml
from django.core.management import call_command

from scripts import coolify_verify
from scripts import relay_prod_release as release

REPOSITORY = "ghcr.io/datatalksclub/relay"
FORWARD = "20261215-030305-84c6e24"
PRIOR = "20261214-101131-59a2c04"
PRIOR_DIGEST = "sha256:9dfdf4969feee4a64336fb96116ce9f48a4eb458513a62265d8c00a6e02cad55"
FORWARD_DIGEST = "sha256:47b384f06de53fed13f6c61d6e68e67f20b00fcb8037420ef94343101740ed89"


@pytest.fixture
def templates():
    candidate = release.TEMPLATE.read_text()
    prior = yaml.safe_load(candidate)
    prior.pop("networks")
    for name in release.SIDECARS:
        del prior["services"][name]
    for service in prior["services"].values():
        service.pop("networks")
        service.pop("depends_on")
        env = service.get("environment", {})
        env.pop("RELAY_PGBOUNCER_HOST")
        env.pop("RELAY_PGBOUNCER_DATABASE", None)
        if not env:
            service.pop("environment", None)
    return candidate, yaml.safe_dump(prior)


def test_normal_path_forwards_then_rolls_back_with_guard_and_digest(tmp_path, monkeypatch, templates):
    candidate, prior = templates
    live = yaml.safe_load(prior.replace("__IMAGE_TAG__", PRIOR))
    monkeypatch.chdir(tmp_path)
    release.TEMPLATE.parent.mkdir(parents=True)
    trusted = tmp_path / ".deploy-verifier" / release.TEMPLATE
    trusted.parent.mkdir(parents=True)
    trusted.write_text(candidate)
    release.TEMPLATE.write_text(candidate)
    output = tmp_path / "github-env"
    monkeypatch.setenv("GITHUB_ENV", str(output))
    monkeypatch.setenv("COOLIFY_SERVICE_UUID", "test-service")
    monkeypatch.setenv("IMAGE_REF", REPOSITORY)
    monkeypatch.setenv("IMAGE_TAG", FORWARD)
    calls = []

    def coolify(method, path, payload=None):
        nonlocal live
        calls.append((method, path))
        if method == "GET" and "/services/" in path:
            return {"docker_compose_raw": yaml.safe_dump(live)}
        if method == "GET":
            return {"docker_registry_image_name": REPOSITORY}
        if method == "PATCH" and "/services/" in path:
            live = yaml.safe_load(base64.b64decode(payload["docker_compose_raw"]))
        return {}

    def digests(images):
        return {name: PRIOR_DIGEST if image.endswith(PRIOR) else FORWARD_DIGEST for name, image in images.items()}

    monkeypatch.setattr(release, "call_coolify", coolify)
    monkeypatch.setattr(release, "registry_digests", digests)
    release.promote()
    assert calls[-1] == ("POST", "/api/v1/deploy?uuid=test-service&force=true")
    forward = live
    monitor = forward["services"][release.MONITOR]
    assert monitor["entrypoint"] == ["/bin/sh"]
    assert "monitor_postgres_connections --once" in monitor["command"][1]
    assert "volumes" not in monitor
    assert monitor["environment"] == {"DATABASE_URL": "${DATABASE_URL}"}

    # The actual host snapshot must agree with the sidecars' saved tag and registry identity.
    baseline = tmp_path / ".tmp/relay-container-baseline.json"
    baseline.parent.mkdir()
    baseline.write_text(json.dumps({"containers": [
        {"name": name, "image": forward["services"][name]["image"], "image_id": FORWARD_DIGEST,
         "status": "running", "health": "healthy" if name == release.POOLER else None}
        for name in release.SIDECARS
    ]}))
    monkeypatch.setenv("IMAGE_TAG", PRIOR)
    release.TEMPLATE.write_text(prior)
    calls.clear()
    with pytest.raises(ValueError, match="requires the recorded app image digest"):
        release.promote()
    bad_digest = "sha256:" + "0" * 64
    monkeypatch.setenv("EXPECTED_IMAGE_DIGEST", bad_digest)
    with pytest.raises(ValueError, match="does not resolve to the recorded app digest"):
        release.promote()
    assert all(method == "GET" for method, _ in calls)

    monkeypatch.setenv("EXPECTED_IMAGE_DIGEST", PRIOR_DIGEST)
    calls.clear()
    release.promote()
    assert calls == [
        ("GET", "/api/v1/services/test-service"),
        ("PATCH", "/api/v1/services/test-service"),
        ("POST", "/api/v1/deploy?uuid=test-service&force=true"),
    ]
    assert live["services"].keys() == forward["services"].keys()
    assert live["networks"] == forward["networks"]
    assert {name: live["services"][name] for name in release.SIDECARS} == {
        name: forward["services"][name] for name in release.SIDECARS
    }
    prior_services = yaml.safe_load(prior.replace("__IMAGE_TAG__", PRIOR))["services"]
    assert {name: live["services"][name] for name in prior_services} == prior_services
    env = dict(line.split("=", 1) for line in output.read_text().splitlines())
    expected_images = json.loads(env["EXPECTED_IMAGES"])
    expected_digests = json.loads(env["EXPECTED_IMAGE_DIGESTS"])
    assert expected_digests["web"] == PRIOR_DIGEST
    assert expected_digests[release.POOLER] == FORWARD_DIGEST
    runtime = {"containers": [
        {
            "name": name, "image": image, "image_id": expected_digests[name], "id": name,
            "created": "2026-12-15T08:01:00+00:00", "status": "running", "health": "healthy",
        }
        for name, image in expected_images.items()
    ]}
    before = {"observed_at": "2026-12-15T08:00:00+00:00", "containers": []}
    assert coolify_verify.runtime_ready(
        runtime, before, set(expected_images), expected_images, digests=expected_digests,
    )[0]
    runtime["containers"][0]["image_id"] = bad_digest
    assert coolify_verify.runtime_ready(
        runtime, before, set(expected_images), expected_images, digests=expected_digests,
    )[2]


@pytest.mark.parametrize("names", [
    {"provider-events-worker-4", "provider-events-worker-5", "provider-events-worker-6"},
    {"unexpected-worker"},
])
def test_extra_service_guard_rejects_image_only_and_unknown_names(templates, names):
    candidate, prior = templates
    live = yaml.safe_load(prior.replace("__IMAGE_TAG__", PRIOR))
    for name in names:
        live["services"][name] = {"image": f"{REPOSITORY}:20261212-192539-348463b"}
    with pytest.raises(ValueError, match="live compose has services not in the template") as failure:
        release.plan_release(candidate, candidate, live, REPOSITORY, FORWARD)
    assert str(sorted(names)) in str(failure.value)


@pytest.mark.parametrize("change", ["web", "partial", "monitor"])
def test_known_sidecars_do_not_allow_drift_during_rollback(templates, change):
    candidate, prior = templates
    before = yaml.safe_load(prior.replace("__IMAGE_TAG__", PRIOR))
    live, _ = release.plan_release(candidate, candidate, before, REPOSITORY, FORWARD)
    if change == "web":
        live["services"]["web"]["labels"] = ["traefik.enable=false"]
    elif change == "partial":
        del live["services"][release.POOLER]
    else:
        live["services"][release.MONITOR]["command"] = ["monitor_postgres_connections"]
    with pytest.raises(ValueError, match="refusing to overwrite"):
        release.plan_release(prior, candidate, live, REPOSITORY, PRIOR)


def test_monitor_once_cannot_send_even_at_saturation(monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql://dev.invalid/relay_dev")
    module = "mailing.management.commands.monitor_postgres_connections"
    with patch(f"{module}.psycopg.connect") as connect, patch(f"{module}.send_ops_smtp") as send:
        connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = (100, 100)
        call_command("monitor_postgres_connections", "--once")
    send.assert_not_called()
    assert "postgres_database_backends=100 max_connections=100" in capsys.readouterr().out


def test_coolify_gate_verifies_each_image_in_a_mixed_release():
    expected = {"web": PRIOR, release.POOLER: FORWARD}
    apps = [{"name": name, "image": tag, "status": "running:healthy"} for name, tag in expected.items()]
    assert coolify_verify.coolify_ready(apps, expected)[0]
    assert not coolify_verify.coolify_ready(apps[:-1], expected)[0]
    apps[1]["image"] = PRIOR
    assert not coolify_verify.coolify_ready(apps, expected)[0]
