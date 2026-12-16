"""Plan and apply the production release without dropping existing services."""

import base64
import json
import os
import re
import urllib.request
from pathlib import Path
from urllib.parse import urlencode

import yaml

TEMPLATE = Path("deploy/coolify/docker-compose.staging.yml")
POOLER = "relay-pgbouncer-prod"
MONITOR = "postgres-connections-monitor"
SIDECARS = {POOLER, MONITOR}
POOLED_NETWORKS = {"default": {}, "coolify": {"external": True}}
TAG_PATTERN = r"[0-9]{8}-[0-9]{6}-[0-9a-f]{7}"
DIGEST_PATTERN = r"sha256:[0-9a-f]{64}"



def require(condition, message):
    if not condition:
        raise ValueError(message)


def validate_compose(compose):
    require(set(compose) <= {"services", "networks"}, "unexpected compose keys")
    require(compose.get("networks", {}) in ({}, POOLED_NETWORKS), "unexpected compose network configuration")


def web_config(service):
    web = dict(service)
    web.pop("image", None)
    if web.get("networks") == ["default", "coolify"]:
        web.pop("networks")
    env = dict(web.get("environment", {}))
    if env.get("RELAY_PGBOUNCER_HOST") == POOLER and env.get("RELAY_PGBOUNCER_DATABASE") == "relay_web":
        env.pop("RELAY_PGBOUNCER_HOST")
        env.pop("RELAY_PGBOUNCER_DATABASE")
        web["environment"] = env
    if web.get("depends_on") == {POOLER: {"condition": "service_healthy"}}:
        web.pop("depends_on")
    return web


def plan_release(template, trusted_template, live, image_ref, image_tag):
    prefix = f"{image_ref}:"
    require(re.fullmatch(TAG_PATTERN, image_tag), "invalid release image tag")
    require("__IMAGE_TAG__" in template, "compose template has no __IMAGE_TAG__ placeholder")
    wanted = yaml.safe_load(template.replace("__IMAGE_TAG__", image_tag))
    validate_compose(wanted)
    validate_compose(live)
    wanted_services = wanted["services"]
    live_services = live["services"]
    require(live_services.get("web", {}).get("image", "").startswith(prefix),
            "live web image is not a relay GHCR image; refusing to overwrite")
    require(web_config(live_services["web"]) == web_config(wanted_services["web"]),
            "live web service differs from the template; refusing to overwrite")

    for name, service in wanted_services.items():
        require(service.get("image") == prefix + image_tag, f"invalid release image for service {name}")

    require((SIDECARS & wanted_services.keys()) in (set(), SIDECARS), "release defines an incomplete sidecar pair")
    retain = not (SIDECARS & wanted_services.keys()) and SIDECARS <= live_services.keys()
    if retain or MONITOR in wanted_services:
        trusted = yaml.safe_load(trusted_template)
    if retain:
        require(live.get("networks") == trusted.get("networks") == POOLED_NETWORKS,
                "live sidecar networks differ from trusted topology")
        for name in sorted(SIDECARS):
            definition = dict(trusted["services"][name])
            live_sidecar = live_services[name]
            image = live_sidecar.get("image", "")
            require(re.fullmatch(re.escape(prefix) + TAG_PATTERN, image),
                    f"invalid live image for {name}")
            definition["image"] = image
            require(live_sidecar == definition, f"live {name} differs from trusted topology; refusing to overwrite")
            wanted_services[name] = definition
        wanted["networks"] = POOLED_NETWORKS
    elif MONITOR in wanted_services:
        # Even the historical candidate implements the sampling-only --once.
        # Use the workflow's observation command without its old SMTP transport.
        monitor = wanted_services[MONITOR]
        for key in ("entrypoint", "command", "environment"):
            monitor[key] = trusted["services"][MONITOR][key]
        monitor.pop("volumes", None)

    unknown = sorted(set(live_services) - set(wanted_services))
    require(not unknown, f"live compose has services not in the template {unknown}; refusing to overwrite")
    return wanted, retain


def call_coolify(method, path, payload=None):
    base = os.environ["COOLIFY_URL"].rstrip("/")
    request = urllib.request.Request(
        f"{base}{path}", method=method,
        data=None if payload is None else json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {os.environ['COOLIFY_TOKEN']}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
    )
    # Coolify regenerates the full service Compose synchronously on update.
    timeout = 180 if method == "PATCH" and path.startswith("/api/v1/services/") else 30
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read() or b"{}")


def registry_digests(images):
    # Coolify's rolling follower uses exact tags. Resolve their content before
    # writing any configuration, then check Docker image IDs after rollout.
    image_ref = os.environ["IMAGE_REF"]
    repository = image_ref.removeprefix("ghcr.io/")
    query = urlencode({"service": "ghcr.io", "scope": f"repository:{repository}:pull"})
    credentials = f"{os.environ['GITHUB_ACTOR']}:{os.environ['GH_TOKEN']}".encode()
    request = urllib.request.Request(
        f"https://ghcr.io/token?{query}",
        headers={"Authorization": f"Basic {base64.b64encode(credentials).decode()}"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        token = json.load(response)["token"]

    digests = {}
    for image in sorted(set(images.values())):
        tag = image.removeprefix(f"{image_ref}:")
        request = urllib.request.Request(
            f"https://ghcr.io/v2/{repository}/manifests/{tag}", method="HEAD",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": ", ".join((
                    "application/vnd.oci.image.index.v1+json",
                    "application/vnd.docker.distribution.manifest.list.v2+json",
                    "application/vnd.oci.image.manifest.v1+json",
                    "application/vnd.docker.distribution.manifest.v2+json",
                )),
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            digest = response.headers.get("Docker-Content-Digest", "")
        require(re.fullmatch(DIGEST_PATTERN, digest), f"registry did not return a digest for {image}")
        digests[image] = digest
    return {name: digests[image] for name, image in images.items()}


def promote():
    uuid = os.environ["COOLIFY_SERVICE_UUID"]
    service_path = f"/api/v1/services/{uuid}"
    live = yaml.safe_load(call_coolify("GET", service_path)["docker_compose_raw"])
    image_ref = os.environ["IMAGE_REF"]
    image_tag = os.environ["IMAGE_TAG"]
    wanted, retain = plan_release(
        TEMPLATE.read_text(), (Path(".deploy-verifier") / TEMPLATE).read_text(), live, image_ref, image_tag,
    )
    expected_digest = os.environ.get("EXPECTED_IMAGE_DIGEST", "")
    require(not retain or expected_digest, "rollback retaining sidecars requires the recorded app image digest")
    images = {name: definition["image"] for name, definition in wanted["services"].items()}
    digests = registry_digests(images)
    require(not expected_digest or expected_digest == digests["web"],
            "selected release tag does not resolve to the recorded app digest; refusing to deploy")

    if retain:
        baseline = json.loads(Path(".tmp/relay-container-baseline.json").read_text())
        containers = {item["name"]: item for item in baseline["containers"]}
        for name in sorted(SIDECARS):
            item = containers.get(name, {})
            require(item.get("status") == "running" and item.get("health") in (None, "healthy")
                    and item.get("image") == images[name] and item.get("image_id") == digests[name],
                    f"actual {name} does not match the retained image and health; refusing to deploy")

    with open(os.environ["GITHUB_ENV"], "a") as output:
        output.write("EXPECTED_SERVICES=" + json.dumps(sorted(images)) + "\n")
        output.write("EXPECTED_IMAGES=" + json.dumps(images) + "\n")
        output.write("EXPECTED_IMAGE_DIGESTS=" + json.dumps(digests) + "\n")

    print(f"compose guard OK; services to add on Coolify: {sorted(images.keys() - live['services'].keys())}")
    if POOLER in images and not retain:
        public_app = "/api/v1/applications/oascx5kjeimc0ivpttag9z3q"
        app = call_coolify("GET", public_app)
        require(app.get("docker_registry_image_name") == image_ref, "unexpected public Relay app image")
        call_coolify("PATCH", f"{public_app}/envs/bulk", {"data": [
            {"key": key, "value": value, "is_preview": False, "is_runtime": True, "is_buildtime": False}
            for key, value in {
                "RELAY_PGBOUNCER_HOST": f"{POOLER}-{uuid}",
                "RELAY_PGBOUNCER_DATABASE": "relay_web",
            }.items()
        ]})
    rendered = yaml.safe_dump(wanted, sort_keys=False)
    # Queue the deployment after saving the verified Compose. The separate
    # deploy endpoint waits for the service start and can time out mid-rollout.
    call_coolify("PATCH", service_path, {
        "docker_compose_raw": base64.b64encode(rendered.encode()).decode(),
        "instant_deploy": True,
    })
    print(f"Queued {image_ref}:{image_tag} ({digests['web']}) for production; retained sidecars={retain}")


if __name__ == "__main__":
    promote()
