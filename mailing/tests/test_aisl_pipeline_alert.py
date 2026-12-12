"""GAP-12 alert script: ops-only stall, [USER-FACING] failed jobs, dedupe/recovery, DRILL=1."""
import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'aisl_email_pipeline_alert.sh'
T0 = 1_800_000_000


class Harness:
    def __init__(self, tmp):
        self.dir, self.mails = tmp, tmp / 'mails'
        self.mails.mkdir()
        (tmp / 'mail.sh').write_text(f'#!/bin/bash\ncat > "{self.mails}/$(date +%s%N).eml"\n')
        (tmp / 'mail.sh').chmod(0o755)

    def run(self, stuck, failed, now, **env):
        (self.dir / 'out.json').write_text(json.dumps({
            'status': 'FAIL' if stuck or failed else 'OK',
            'stuck_announcements': [{'id': i} for i in range(stuck)],
            'failed_user_facing_jobs': [{'id': str(i)} for i in range(failed)]}))
        full = {**os.environ, 'AISL_CHECK_CMD': f'cat {self.dir}/out.json', 'AISL_MAIL_CMD': str(self.dir / 'mail.sh'),
                'AISL_STATE_DIR': str(self.dir / 'state'), 'NOW_EPOCH': str(now), **env}
        return subprocess.run(['bash', str(SCRIPT)], env=full, capture_output=True, text=True, timeout=60)

    def mails_(self):
        return [p.read_text() for p in sorted(self.mails.glob('*.eml'))]


@pytest.fixture
def h(tmp_path):
    return Harness(tmp_path)


def test_clean_sends_nothing(h):
    assert h.run(0, 0, T0).returncode == 0 and h.mails_() == []


def test_stuck_announcement_is_ops_only(h):
    assert h.run(1, 0, T0).returncode == 1
    (m,) = h.mails_()
    assert 'To: dev@dtcdev.click' in m and 'From: alerts@dtcdev.click' in m
    assert 'USER-FACING' not in m and 'stalled >15m' in m


def test_failed_payment_signup_job_is_user_facing(h):
    h.run(0, 2, T0)
    (m,) = h.mails_()
    assert 'Subject: [USER-FACING] [aisl-alert]' in m and 'To: dev@dtcdev.click' in m


def test_dedupe_then_recovery_once_after_green_window(h):
    h.run(1, 0, T0)
    h.run(1, 0, T0 + 300)
    assert len(h.mails_()) == 1
    h.run(0, 0, T0 + 600)          # first green: held
    assert len(h.mails_()) == 1
    h.run(0, 0, T0 + 600 + 301)    # 5m green: one RECOVERED
    assert len(h.mails_()) == 2 and 'RECOVERED' in h.mails_()[1]
    h.run(0, 0, T0 + 2000)
    assert len(h.mails_()) == 2


def test_flap_right_after_recovery_is_held(h):
    h.run(1, 0, T0)
    h.run(0, 0, T0 + 10)
    h.run(0, 0, T0 + 400)
    assert len(h.mails_()) == 2
    h.run(1, 0, T0 + 500)          # re-fail inside 15m flap window: held, no new FAIL
    assert len(h.mails_()) == 2


def test_unreadable_output_is_blind_alert(h):
    r = h.run(0, 0, T0, AISL_CHECK_CMD='echo garbage')
    assert r.returncode != 0
    assert 'could not run' in h.mails_()[0]


def test_drill_is_isolated_ops_only_and_never_user_facing(h):
    r = h.run(0, 0, T0, DRILL='1', AISL_CHECK_CMD='', AISL_STATE_DIR=str(h.dir / 'drill'))
    assert r.returncode == 1
    mails = h.mails_()
    assert len(mails) == 2
    assert all('Subject: [DRILL] [aisl-alert]' in m and 'USER-FACING' not in m.split('\n\n')[0] for m in mails)
    assert all('To: dev@dtcdev.click' in m and 'alexey' not in m.split('\n\n')[0].lower() for m in mails)
    assert not (h.dir / 'state').exists()
