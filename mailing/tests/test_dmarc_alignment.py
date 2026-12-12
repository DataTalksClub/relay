"""GAP-11: DMARC alignment evaluation + ops-only alert script (incident gate, DRILL=1)."""
import json
import os
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from django.core.management import call_command
from django.utils import timezone

from mailing.models import (
    Client,
    DmarcArchive,
    DmarcAttachment,
    DmarcRecord,
    DmarcReport,
    InboundDomain,
    InboundMessage,
    Organization,
)
from mailing.services.dmarc_alignment import evaluate_domain

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'dmarc_alignment_alert.sh'
GATE = SCRIPT.parent / 'incident-gate.sh'  # vendored from machine-management monitors/incident-gate.sh


@pytest.fixture
def domain(db):
    org = Organization.objects.create(name='A', slug='a')
    client = Client.objects.create(organization=org, name='A', slug='a')
    return InboundDomain.objects.create(name='example.com', client=client, from_email='r@example.com')


def add_report(domain, rows, age_days=1):
    n = DmarcArchive.objects.count()
    archive = DmarcArchive.objects.create(
        message=InboundMessage.objects.create(message_id=f'm{n}'), domain=domain, reporter_domain='google.com',
        raw_eml=b'x', raw_key=f'k{n}', retain_until=timezone.now() + timedelta(days=365))
    att = DmarcAttachment.objects.create(archive=archive, filename='r.xml', storage_key=f's{n}', payload=b'x')
    end = timezone.now() - timedelta(days=age_days)
    report = DmarcReport.objects.create(attachment=att, report_id=f'r{n}', date_begin=end - timedelta(days=1), date_end=end)
    for ip, count, dkim, spf in rows:
        DmarcRecord.objects.create(report=report, source_ip=ip, count=count, dkim=dkim, spf=spf)


def test_pass(domain):
    add_report(domain, [('192.0.2.1', 500, 'pass', 'pass'), ('192.0.2.2', 5, 'fail', 'pass')])
    result = evaluate_domain('example.com')
    assert result['status'] == 'OK' and result['messages'] == 505 and result['unaligned'] == 0


def test_fail_unaligned_rate(domain):
    add_report(domain, [('192.0.2.1', 90, 'pass', 'pass'), ('203.0.113.9', 5, 'fail', 'fail')])
    result = evaluate_domain('example.com')
    assert result['status'] == 'FAIL' and '5/95' in result['reason'] and result['unknown_ips'] == ['203.0.113.9']


def test_fail_unknown_ip_volume_but_known_ip_ignored(domain):
    add_report(domain, [('192.0.2.1', 2000, 'pass', 'pass'), ('203.0.113.9', 10, 'fail', 'fail')])
    assert evaluate_domain('example.com')['status'] == 'FAIL'
    assert evaluate_domain('example.com', known_ips=['203.0.113.9'])['unknown_ip_messages'] == 0
    assert evaluate_domain('example.com', known_ips=['203.0.113.9'])['status'] == 'OK'


def test_unknown_ip_single_message_below_threshold_ok(domain):
    add_report(domain, [('192.0.2.1', 2000, 'pass', 'pass'), ('203.0.113.9', 1, 'fail', 'fail')])
    assert evaluate_domain('example.com')['status'] == 'OK'


def test_zero_reports_is_monitoring_gap(domain):
    assert evaluate_domain('example.com')['status'] == 'MONITORING_GAP'
    add_report(domain, [('192.0.2.1', 5, 'pass', 'pass')], age_days=8)  # stale: outside the 7d window
    result = evaluate_domain('example.com', days=7)
    assert result['status'] == 'MONITORING_GAP' and 'monitoring-gap' in result['reason']
    assert evaluate_domain('example.com', days=30)['status'] == 'OK'


def test_command_prints_json_line_per_domain(domain, capsys):
    call_command('dmarc_alignment_check', '--domain', 'example.com', '--domain', 'none.test')
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(d['domain'], d['status']) for d in lines] == [('example.com', 'MONITORING_GAP'), ('none.test', 'MONITORING_GAP')]


# ---- alert script -----------------------------------------------------------------------

pytestmark_script = pytest.mark.skipif(not GATE.exists(), reason='incident-gate.sh not installed')


def line(domain, status, reason='r'):
    return json.dumps({'domain': domain, 'status': status, 'reason': reason, 'days': 7})


class Harness:
    def __init__(self, tmp_path):
        self.dir = tmp_path
        self.mails = tmp_path / 'mails'
        self.mails.mkdir(exist_ok=True)
        (tmp_path / 'mail.sh').write_text(f'#!/bin/bash\ncat > "{self.mails}/$(date +%s%N).eml"\n')
        (tmp_path / 'mail.sh').chmod(0o755)

    def run(self, statuses, now, **env):
        data = self.dir / 'check.out'
        data.write_text('\n'.join(line(d, s) for d, s in statuses.items()) + '\n')
        full = {**os.environ, 'DMARC_CHECK_CMD': f'cat {data}', 'DMARC_MAIL_CMD': str(self.dir / 'mail.sh'),
                'DMARC_STATE_DIR': str(self.dir / 'state'), 'DMARC_INCIDENT_GATE': str(GATE), 'NOW_EPOCH': str(now), **env}
        return subprocess.run(['bash', str(SCRIPT)], env=full, capture_output=True, text=True, timeout=60)

    def messages(self):
        return [p.read_text() for p in sorted(self.mails.glob('*.eml'))]


@pytest.fixture
def harness(tmp_path):
    if not GATE.exists():
        pytest.skip('incident-gate.sh not installed')
    return Harness(tmp_path)


DOMS = ('datatalks.club', 'dtcdev.click', 'aishippinglabs.com')
T0 = 1_800_000_000


def test_script_pass_sends_nothing(harness):
    assert harness.run({d: 'OK' for d in DOMS}, T0).returncode == 0
    assert harness.messages() == []


def test_script_fail_and_gap_mail_ops_only_once(harness):
    r = harness.run({'datatalks.club': 'FAIL', 'dtcdev.click': 'MONITORING_GAP', 'aishippinglabs.com': 'OK'}, T0)
    assert r.returncode == 1
    mails = harness.messages()
    assert len(mails) == 2
    for m in mails:
        assert 'From: alerts@dtcdev.click' in m and 'To: dev@dtcdev.click' in m
        assert 'alexey' not in m.lower().split('\n\n')[0] and 'USER-FACING' not in m
    assert any('STATUS=MONITORING_GAP' in m for m in mails)


def test_script_dedupes_repeat_and_recovers_once(harness):
    harness.run({'datatalks.club': 'FAIL'}, T0)
    harness.run({'datatalks.club': 'FAIL'}, T0 + 7 * 86400)  # next weekly run: same incident, held
    assert len(harness.messages()) == 1
    harness.run({'datatalks.club': 'OK'}, T0 + 8 * 86400)
    msgs = harness.messages()
    assert len(msgs) == 2 and 'RECOVERED' in msgs[1]
    harness.run({'datatalks.club': 'OK'}, T0 + 9 * 86400)
    assert len(harness.messages()) == 2


def test_script_flap_after_recovery_is_held_until_confirmed(harness):
    harness.run({'dtcdev.click': 'FAIL'}, T0)
    harness.run({'dtcdev.click': 'OK'}, T0 + 60)
    assert len(harness.messages()) == 2
    harness.run({'dtcdev.click': 'FAIL'}, T0 + 120)   # re-fail inside flap window: held
    assert len(harness.messages()) == 2
    harness.run({'dtcdev.click': 'OK'}, T0 + 180)     # flap resolved itself: stays silent
    assert len(harness.messages()) == 2
    harness.run({'dtcdev.click': 'FAIL'}, T0 + 240)
    harness.run({'dtcdev.click': 'FAIL'}, T0 + 240 + 301)  # persisted 5m: paged once
    assert len(harness.messages()) == 3


def test_script_drill_is_isolated_and_ops_only(harness):
    real = harness.dir / 'state'
    r = harness.run({d: 'OK' for d in DOMS}, T0, DRILL='1', DMARC_CHECK_CMD='', DMARC_STATE_DIR=str(harness.dir / 'drill-state'))
    assert r.returncode == 1
    mails = harness.messages()
    assert len(mails) == 3 and all('Subject: [DRILL] [dmarc-alert] FAIL' in m for m in mails)
    assert all('To: dev@dtcdev.click' in m and 'alexey' not in m.split('\n\n')[0].lower() for m in mails)
    assert not real.exists() or not list(real.glob('svc-*'))   # real incident state untouched
    assert (harness.dir / 'drill-state').exists()


def test_script_check_failure_is_monitoring_gap(harness):
    r = harness.run({'datatalks.club': 'OK'}, T0, DMARC_CHECK_CMD='false')
    assert r.returncode == 1
    assert len(harness.messages()) == 3 and all('MONITORING_GAP' in m for m in harness.messages())
