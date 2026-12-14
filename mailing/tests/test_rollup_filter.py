"""Preserve daily totals and per-row identities while filtering the payload stream."""

from mailing.models import CampaignLinkStat, EmailEvent, EmailEventType, EngagementRollupDay
from mailing.services.event_archive import rollup_engagement_day
from mailing.tests.test_event_archive import make_event, scope  # noqa: F401


def test_filter_keeps_day_count_and_distinct_anonymous_clicks(scope, monkeypatch):  # noqa: F811
    url = "https://example.org/article"
    day = make_event(scope, EmailEventType.SENT, 5, metadata={"unused": True}).created_at.date()
    for _ in range(2):
        make_event(scope, EmailEventType.CLICK, 5, contact=None, url=url)
    make_event(scope, EmailEventType.SENT, 6)
    metadata = EmailEvent._meta.get_field("metadata")
    decode = metadata.from_db_value

    def check_payload(value, expression, connection):
        decoded = decode(value, expression, connection)
        assert decoded != {"unused": True}
        return decoded

    monkeypatch.setattr(metadata, "from_db_value", check_payload)
    result = rollup_engagement_day(day)
    assert result["events"] == 3
    assert EngagementRollupDay.objects.filter(day=day).exists()
    stat = CampaignLinkStat.objects.get(campaign=scope["campaign"], url=url)
    assert (stat.total_clicks, stat.unique_clickers) == (2, 2)
