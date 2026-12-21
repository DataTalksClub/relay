import logging

from django.core.management.base import BaseCommand
from django.db import DatabaseError

from jobs.scheduling import run_due_schedules
from jobs.services import (
    archive_old_email_events,
    fail_expired_leases,
    prune_finished_task_results,
    record_scheduler_heartbeat,
    recover_unenqueued_jobs,
    rollup_engagement_summaries,
    touch_scheduler_heartbeat,
)
from mailing import db_retry
from mailing.services.campaign_db_recovery import recover_campaign_db_batches
from mailing.services.campaigns import dispatch_due_campaigns
from mailing.services.complaints import check_complaint_rate
from mailing.services.queue_monitor import check_queue_age
from mailing.services.send_reconcile import (
    expire_stale_claims,
    reconcile_early_ses_events,
    reconcile_unknown_recipients,
)
from mailing.services.ses_monitor import check_ses_delivery_gap
from mailing.services.task_leases import fail_stale_campaign_tasks
from mailing.services.transactional_monitor import check_transactional_health
from mailing.services.transactional_reliability import alert_stuck_transactional_messages

# One pass retries a short outage (a Coolify network reattach or a Postgres
# IP churn costs seconds, not minutes) instead of killing the loop: an
# exited scheduler leaves a stale heartbeat while the container looks
# healthy, which is exactly the invisible stall the watchdog watches for.
# Retry/backoff policy: mailing.db_retry.run_loop_iteration.

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        "Dispatch due campaigns and Relay schedules, fail expired ack-lease tasks, recover queued "
        "jobs that were not enqueued, prune finished task results past retention, roll complete "
        "event days into engagement summaries, and archive eligible raw email events to S3 "
        "Parquet. Each pass records a scheduler heartbeat."
    )

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--interval", type=float, default=15.0)

    def _pulse_heartbeat(self):
        touch_scheduler_heartbeat()
        db_retry.record_db_heartbeat()

    def _run_single_pass(self):
        # Pulse between operational/monitoring steps too: under burst DB/IO
        # contention, the sum of all steps can exceed the 105s container
        # healthcheck TTL even when each individual step is healthy.
        expired = fail_expired_leases()
        recovered = recover_unenqueued_jobs()
        fired = run_due_schedules()
        self._pulse_heartbeat()
        campaigns = dispatch_due_campaigns()
        self._pulse_heartbeat()
        fail_stale_campaign_tasks()
        recover_campaign_db_batches()
        self._pulse_heartbeat()
        expire_stale_claims()
        self._pulse_heartbeat()
        reconcile_unknown_recipients()
        self._pulse_heartbeat()
        # Independent early-SES recovery: bounded fair passes outside sender
        # transactions. Never fails the scheduler pass; metrics are logged
        # inside reconcile_early_ses_events.
        try:
            reconcile_early_ses_events()
        except Exception:  # noqa: BLE001 - early recovery must not stall the scheduler
            logger.exception("relay_scheduler_early_ses_sweep_failed")
        self._pulse_heartbeat()
        alert_stuck_transactional_messages()
        self._pulse_heartbeat()
        check_transactional_health()
        self._pulse_heartbeat()
        check_ses_delivery_gap()
        self._pulse_heartbeat()
        # Monitoring must never take down the loop: a complaint aggregate that
        # hits a statement timeout during a large send used to propagate out
        # of the pass, kill the scheduler process, and restart the container
        # (Weekly #306). Log loudly and keep the heartbeat instead.
        try:
            check_complaint_rate()
        except DatabaseError:
            logger.exception("relay_scheduler_complaint_rate_skipped")
        check_queue_age()
        # The one liveness signal this loop has. Written right after the
        # operational pass and BEFORE the daily hygiene sweeps (prune, rollup,
        # archive) so a slow sweep or container restart never starves the
        # heartbeat on pass 1; long sweeps also pulse between days/batches.
        record_scheduler_heartbeat(
            schedules_fired=len(fired),
            expired_leases=expired,
            recovered_jobs=recovered,
            campaigns_dispatched=len(campaigns),
        )
        db_retry.record_db_heartbeat()
        pruned = prune_finished_task_results()
        rolled, folded = rollup_engagement_summaries(heartbeat=self._pulse_heartbeat)
        archived = archive_old_email_events(heartbeat=self._pulse_heartbeat)
        if expired or recovered or fired or campaigns or pruned or rolled or archived.get("deleted_rows"):
            self.stdout.write(
                f"leases_expired={expired} recovered={recovered} schedules_fired={len(fired)} campaigns_dispatched={len(campaigns)} task_results_pruned={bool(pruned)} engagement_days_rolled={rolled} archived_rows={archived.get('deleted_rows', 0)}"
            )

    def handle(self, *args, **options):
        while True:
            # Drops a connection that broke or aged out since the last pass,
            # retries transient DB errors (1s, 2s), and waits out a longer
            # outage instead of exiting; with --once there is no next pass,
            # so it fails loudly. All sleeps go through db_retry.sleep so
            # tests can freeze them.
            completed, _ = db_retry.run_loop_iteration(
                self._run_single_pass, action="relay scheduler pass", once=options["once"]
            )
            if not completed:
                continue
            if options["once"]:
                return
            db_retry.sleep(max(options["interval"], 1.0))
