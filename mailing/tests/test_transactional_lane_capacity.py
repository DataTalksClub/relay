"""Prod compose must run enough transactional-lane consumers for bulk fan-out.

One db_worker sends one message at a time (~4 msg/s measured on prod), so a
transient-list fan-out to ~1000 recipients needs >= 10 consumers for 40 msg/s.
"""

from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parent.parent.parent / "deploy" / "coolify" / "docker-compose.staging.yml"


def _lanes(command):
    if "db_worker" not in command or "--queue-name" not in command:
        return set()
    return set(command[command.index("--queue-name") + 1].split(","))


def test_prod_compose_runs_at_least_ten_transactional_consumers():
    services = yaml.safe_load(COMPOSE.read_text())["services"]
    lanes = {name: _lanes(svc.get("command", [])) for name, svc in services.items()}
    transactional = [name for name, queues in lanes.items() if "transactional" in queues]
    assert len(transactional) >= 10, transactional
    # The legacy "default" drain stays on exactly one consumer.
    assert [name for name, queues in lanes.items() if "default" in queues] == ["worker"]
    # Campaign lane: 8 replicas share the global Postgres SES token bucket.
    assert [name for name, queues in lanes.items() if "campaign" in queues] == [
        "campaign-worker",
        "campaign-worker-2",
        "campaign-worker-3",
        "campaign-worker-4",
        "campaign-worker-5",
        "campaign-worker-6",
        "campaign-worker-7",
        "campaign-worker-8",
    ]


def test_prod_compose_scales_ses_webhooks_ingress_for_campaign_bursts():
    services = yaml.safe_load(COMPOSE.read_text())["services"]
    ses_ingress = {
        name: svc
        for name, svc in services.items()
        if "drain_sqs_ingress" in svc.get("command", [])
        and "ses-webhooks" in svc.get("command", [])
    }
    assert sorted(ses_ingress) == ["ses-ingress", "ses-ingress-2"]
    assert sum(float(svc["cpus"]) for svc in ses_ingress.values()) >= 2.0
    for name, svc in ses_ingress.items():
        cmd = svc["command"]
        assert "--concurrency" in cmd, name
        assert int(cmd[cmd.index("--concurrency") + 1]) >= 24, name
