import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import yaml

from mailing.management.commands import drain_sqs_ingress
from mailing.services import task_leases


def test_short_task_finishes_without_heartbeat_database_work(monkeypatch):
    database_calls = []
    monkeypatch.setattr(task_leases, "connection", SimpleNamespace(
        vendor="postgresql", close=lambda: database_calls.append("close"),
    ))
    monkeypatch.setattr(task_leases, "record_task_heartbeat", lambda *_: database_calls.append("beat"))
    monkeypatch.setattr(task_leases.TaskHeartbeat.objects, "filter", lambda **_: database_calls.append("delete"))
    with task_leases.HeartbeatThread("short-task", "worker", interval=3600) as heartbeat:
        assert heartbeat._thread.is_alive()
    assert not heartbeat._thread.is_alive()
    assert database_calls == []


def test_long_task_waits_for_first_tick_and_keeps_beating(monkeypatch):
    calls = []
    heartbeat = task_leases.HeartbeatThread("long-task", "worker", interval=30)
    waits = iter([False, False, True])
    def wait(interval):
        calls.append(("wait", interval))
        return next(waits)
    heartbeat._stop = SimpleNamespace(wait=wait, set=lambda: None)
    monkeypatch.setattr(heartbeat, "_beat", lambda: calls.append("beat"))
    monkeypatch.setattr(task_leases, "connection", SimpleNamespace(close=lambda: calls.append("close")))
    heartbeat._run()
    assert calls == [("wait", 30), "beat", ("wait", 30), "beat", ("wait", 30), "close"]
    assert heartbeat._heartbeat_started
    # Once a heartbeat was attempted, context cleanup still removes its row.
    heartbeat._thread = SimpleNamespace(join=lambda **_: None, is_alive=lambda: False)
    monkeypatch.setattr(task_leases.TaskHeartbeat.objects, "filter", lambda **kwargs: SimpleNamespace(
        delete=lambda: calls.append(("delete", kwargs)),
    ))
    heartbeat.__exit__(None, None, None)
    assert calls[-1] == ("delete", {"task_id": "long-task"})


def test_campaign_task_heartbeat_refreshes_container_heartbeat(monkeypatch):

    task_beats = []
    file_beats = []
    releases = []
    monkeypatch.setattr(task_leases, "release_pooled_connection", lambda: releases.append(True))
    monkeypatch.setattr(task_leases, "record_task_heartbeat", lambda *args: task_beats.append(args))
    monkeypatch.setattr(task_leases, "record_db_heartbeat", lambda: file_beats.append(True))

    task_leases.HeartbeatThread("task-1", "worker-1")._beat()

    assert releases == [True]
    assert task_beats == [("task-1", "worker-1")]
    assert file_beats == [True]


def test_sqs_ingress_refreshes_heartbeat_on_each_poll(monkeypatch):

    file_beats = []
    monkeypatch.setattr(drain_sqs_ingress.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(drain_sqs_ingress, "get_ingress_config", lambda _name: object())
    monkeypatch.setattr(
        drain_sqs_ingress,
        "record_db_heartbeat",
        lambda: file_beats.append(True),
    )

    class FakeWorker:
        def __init__(self, *_args, **_kwargs):
            pass

        def run_forever(self, **_kwargs):
            yield SimpleNamespace(received=0, deleted=0, failed=0)
            yield SimpleNamespace(received=1, deleted=1, failed=0)

    monkeypatch.setattr(drain_sqs_ingress, "SqsWorker", FakeWorker)

    drain_sqs_ingress.Command().handle(
        worker="ses-webhooks",
        once=False,
        batch_size=10,
        wait_time=20,
        idle_sleep=0,
        heartbeat_every=30,
    )

    # One startup touch and one for each completed poll result.
    assert len(file_beats) == 3


def test_dev_worker_healthchecks_are_shell_file_age_checks():

    compose_path = Path(__file__).parents[2] / "deploy" / "coolify" / "docker-compose.dev.yml"
    services = yaml.safe_load(compose_path.read_text())["services"]
    workers = (
        "worker",
        "campaign-worker",
        "provider-events-worker",
        "provider-events-worker-2",
        "tracking-worker",
        "scheduler",
        "cmp-callbacks",
        "client-callbacks",
        "recipient-imports",
        "inbound-deliveries",
    )

    for name in workers:
        service = services[name]
        healthcheck = service["healthcheck"]
        command = " ".join(healthcheck["test"])
        assert healthcheck["test"][0] == "CMD-SHELL"
        assert "worker_healthcheck" not in command
        assert "stat -c %Y /tmp/relay-db-heartbeat" in command
        assert healthcheck["interval"] == "15s"
        assert healthcheck["timeout"] == "15s"
        assert healthcheck["retries"] == 1

    assert services["campaign-worker"]["stop_grace_period"] == "40s"
    for name in ("worker", "provider-events-worker", "provider-events-worker-2", "tracking-worker"):
        assert services[name]["stop_grace_period"] == "20s"


def test_production_worker_heartbeats_and_resource_budget():
    services = yaml.safe_load((Path(__file__).parents[2] / "deploy/coolify/docker-compose.staging.yml").read_text())["services"]
    infrastructure_services = {"web", "relay-pgbouncer-prod", "postgres-connections-monitor"}
    workers = {name: service for name, service in services.items() if name not in infrastructure_services}
    assert len(workers) == 33
    dev_services = yaml.safe_load((Path(__file__).parents[2] / "deploy/coolify/docker-compose.dev.yml").read_text())["services"]
    dev_workers = {name: service for name, service in dev_services.items() if name not in {"web", "relay-pgbouncer-dev"}}
    # Contabo has 16 vCPU: campaign ceilings total 10 CPU (eight live workers x 1 CPU
    # + one DEV x 2 CPU), while all other lane ceilings (including 2x 1.0 CPU
    # ses-ingress replicas for 220/s newsletter bursts) stay below 8 CPU.
    # These are limits rather than reservations; idle lanes use near zero, and the
    # campaign workers are SES-latency-bound at ~0.7 CPU each (Weekly #306 load proof).
    assert sum(float(service["cpus"]) for service in [*workers.values(), *dev_workers.values()]) <= 18
    other_workers = [s for name, s in workers.items() if not name.startswith("campaign-worker")]
    other_workers += [s for name, s in dev_workers.items() if not name.startswith("campaign-worker")]
    assert sum(float(service["cpus"]) for service in other_workers) <= 8
    for name, service in workers.items():
        assert service["mem_limit"] == ("1g" if name.startswith("campaign-worker") else "512m")
        if name.startswith("campaign-worker"):
            assert service["environment"]["RELAY_DB_POOL_MAX_SIZE"] == "6"
            # Single speed knob drives: no per-worker concurrency override.
            assert "RELAY_CAMPAIGN_SEND_CONCURRENCY" not in service["environment"]
        probe = " ".join(service["healthcheck"]["test"])
        assert "stat -c %Y /tmp/relay-db-heartbeat" in probe
        assert "worker_healthcheck" not in probe
    assert "SQS_INBOUND_EMAIL_QUEUE_URL" in " ".join(workers["inbound-ingress"]["healthcheck"]["test"])


def test_file_age_probe_rejects_missing_or_stale_worker(tmp_path):
    services = yaml.safe_load((Path(__file__).parents[2] / "deploy/coolify/docker-compose.staging.yml").read_text())["services"]
    heartbeat = tmp_path / "worker-heartbeat"
    command = services["worker"]["healthcheck"]["test"][1].replace("$$", "$").replace("/tmp/relay-db-heartbeat", str(heartbeat))
    def probe():
        return subprocess.run(["sh", "-c", command], capture_output=True).returncode
    assert probe() != 0
    heartbeat.touch()
    assert probe() == 0
    os.utime(heartbeat, (time.time() - 120, time.time() - 120))
    assert probe() != 0


def test_large_import_parser_refreshes_progress_heartbeat(monkeypatch):
    from mailing.services import recipient_lists  # noqa: PLC0415 - Django initialization
    beats = []
    monkeypatch.setattr(recipient_lists, "record_db_heartbeat", lambda: beats.append(True))
    recipient_lists.parse_import_members(b"invalid-json\n" * 200)
    assert len(beats) == 2
