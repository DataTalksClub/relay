"""Print one JSON line per domain with DMARC alignment status. Read-only."""
import json

from django.core.management.base import BaseCommand

from mailing.services.dmarc_alignment import evaluate_domain


class Command(BaseCommand):
    help = 'Evaluate DMARC alignment / ingestion gap per domain (STATUS OK|FAIL|MONITORING_GAP). Read-only.'

    def add_arguments(self, parser):
        parser.add_argument('--domain', action='append', required=True)
        parser.add_argument('--days', type=int, default=7)
        parser.add_argument('--known-ip', action='append', default=[])

    def handle(self, *args, **options):
        for domain in options['domain']:
            self.stdout.write(json.dumps(evaluate_domain(domain.lower(), options['days'], options['known_ip']), sort_keys=True))
