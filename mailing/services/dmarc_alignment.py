"""Read-only DMARC alignment evaluation for the weekly/monthly ops alert.

A domain is OK, FAIL (unaligned volume or unknown-IP volume over threshold) or
MONITORING_GAP (no aggregate reports ingested in the window: the check itself
would otherwise be blind).
"""
from datetime import timedelta

from django.utils import timezone

from mailing.models import DmarcRecord, DmarcReport

UNALIGNED_RATE_LIMIT = 0.02
UNKNOWN_IP_LIMIT = 10


def evaluate_domain(domain, days=7, known_ips=(), now=None):
    now = now or timezone.now()
    since = now - timedelta(days=days)
    reports = DmarcReport.objects.filter(attachment__archive__domain__name=domain, date_end__gte=since)
    report_count = reports.count()
    result = {'domain': domain, 'days': days, 'reports': report_count, 'messages': 0, 'unaligned': 0,
              'unaligned_rate': 0.0, 'unknown_ip_messages': 0, 'unknown_ips': [], 'status': 'OK', 'reason': ''}
    if report_count == 0:
        result.update(status='MONITORING_GAP', reason=f'monitoring-gap: 0 DMARC reports ingested in {days}d')
        return result
    total = unaligned = unknown = 0
    unknown_ips = {}
    known = set(known_ips)
    for record in DmarcRecord.objects.filter(report__in=reports).only('source_ip', 'count', 'dkim', 'spf').iterator():
        total += record.count
        if record.dkim != 'pass' and record.spf != 'pass':
            unaligned += record.count
            if record.source_ip not in known:
                unknown += record.count
                unknown_ips[record.source_ip] = unknown_ips.get(record.source_ip, 0) + record.count
    rate = unaligned / total if total else 0.0
    result.update(messages=total, unaligned=unaligned, unaligned_rate=round(rate, 4),
                  unknown_ip_messages=unknown, unknown_ips=sorted(unknown_ips, key=unknown_ips.get, reverse=True)[:10])
    reasons = []
    if rate > UNALIGNED_RATE_LIMIT:
        reasons.append(f'unaligned {unaligned}/{total} ({rate:.1%}) > {UNALIGNED_RATE_LIMIT:.0%}')
    if unknown >= UNKNOWN_IP_LIMIT:
        reasons.append(f'{unknown} unaligned messages from unknown IPs >= {UNKNOWN_IP_LIMIT}')
    if reasons:
        result.update(status='FAIL', reason='; '.join(reasons))
    return result
