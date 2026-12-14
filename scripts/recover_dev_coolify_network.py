"""Repair a stopped dev stack in place without replacing its preflighted image."""

import base64
import json
import os
import sys
import urllib.request

import yaml


def repair_compose(raw_compose, previous_image):
    compose = yaml.safe_load(raw_compose)
    networks = {"default": {}, "coolify": {"external": True}}
    if set(compose) - {"services", "networks"} or compose.get("networks") not in (None, networks):
        raise ValueError("Unexpected network configuration in the DEV template")
    services = compose["services"]
    if "relay-pgbouncer-dev" not in services or "web" not in services:
        raise ValueError("DEV recovery requires the preflighted PgBouncer stack")
    for service in services.values():
        if service.get("image") != previous_image or service.get("networks") not in (None, ["default", "coolify"]):
            raise ValueError("Unexpected image or network in the running DEV template")
        service["networks"] = ["default", "coolify"]
    compose["networks"] = networks
    return yaml.safe_dump(compose, sort_keys=False)


def main(previous_image):
    base = os.environ["COOLIFY_URL"].rstrip("/")
    token = os.environ["COOLIFY_TOKEN"]
    uuid = os.environ["COOLIFY_SERVICE_UUID"]

    def call(method, path, payload=None):
        request = urllib.request.Request(
            f"{base}{path}",
            data=None if payload is None else json.dumps(payload).encode(),
            method=method,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read() or b"{}")

    path = f"/api/v1/services/{uuid}"
    live = call("GET", path)
    healed = repair_compose(live["docker_compose_raw"], previous_image)
    call("PATCH", path, {"docker_compose_raw": base64.b64encode(healed.encode()).decode()})
    call("POST", f"/api/v1/deploy?uuid={uuid}&force=true")
    print("Triggered DEV network recovery with the existing preflighted image.")


if __name__ == "__main__":
    main(sys.argv[1])
