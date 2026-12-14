"""Keep late imports visible even when the event day was already archived."""

from mailing.models import EmailEventType
from mailing.services.campaign_link_stats import campaign_link_click_stats
from mailing.services.event_archive import rollup_engagement_day, run_event_archive
from mailing.tests.test_event_archive import fake_s3, make_event, scope  # noqa: F401


def test_late_clicks_on_an_archived_day(scope, fake_s3, settings, django_assert_num_queries):  # noqa: F811
    settings.RELAY_EVENT_ARCHIVE_MAX_AGE_DAYS = 30
    url = "https://example.org/article"
    original = make_event(scope, EmailEventType.CLICK, 40, url=url)
    with django_assert_num_queries(2):
        assert campaign_link_click_stats(scope["campaign"])[0]["total_clicks"] == 1
    rollup_engagement_day(original.created_at.date())
    assert run_event_archive(run_id="late-click")["deleted_rows"] == 1
    for target in (url, url + "/extra"):
        make_event(scope, EmailEventType.CLICK, 40, url=target)
    with django_assert_num_queries(2):
        stats = campaign_link_click_stats(scope["campaign"])
    assert [(r["url"], r["total_clicks"]) for r in stats] == [(url, 2), (url + "/extra", 1)]
