"""Per-link click statistics from the campaign's tracked click events."""

from django.db.models import Case, CharField, Count, Q, Value, When
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, Coalesce, Concat

from mailing.models import Campaign, CampaignLinkStat, EmailEvent, EmailEventType


def clicker_identity():
    source = KeyTransform("mailchimp", "metadata")
    source_id = Case(
        When(
            Q(metadata__provider="mailchimp", metadata__historical_import=True)
            & Q(metadata__mailchimp__datacenter__regex=r"^[a-z]{2}[0-9]+$")
            & Q(metadata__mailchimp__list_id__regex=r"^[A-Za-z0-9_-]{1,255}$")
            & Q(metadata__mailchimp__email_id__regex=r"^[A-Za-z0-9_-]{1,255}$")
            & ~Q(metadata__mailchimp__list_id=None)
            & ~Q(metadata__mailchimp__email_id=None),
            then=Concat(
                Value("mailchimp:"), KeyTextTransform("datacenter", source), Value(":"),
                KeyTextTransform("list_id", source), Value(":"), KeyTextTransform("email_id", source),
                output_field=CharField(),
            ),
        ),
        default=Value(None),
        output_field=CharField(),
    )
    return Coalesce(
        Cast("contact_id", CharField()), Cast("campaign_recipient__contact_id", CharField()), source_id,
        output_field=CharField(),
    )


def campaign_link_click_stats(campaign: Campaign) -> list[dict]:
    """Count known contacts or exact unlinked source identities once per link.

    Raw click events older than the archive cutoff live in S3 Parquet; their
    contribution is kept in CampaignLinkStat (totals exact, uniques a
    documented approximation). This unions the summary with live events, so
    recent campaigns (no summary rows yet) read exactly as before.
    """
    merged = {
        row["url"]: row
        for row in EmailEvent.objects.filter(
            campaign=campaign,
            event_type=EmailEventType.CLICK,
        )
        .exclude(url="")
        .order_by()
        .values("url")
        .annotate(
            total_clicks=Count("id"),
            unique_clickers=Count(clicker_identity(), distinct=True),
        )
    }
    # A rolled date cannot prove membership. Backdated imports can arrive
    # after archival, and retained raw rows may still overlap the summary.
    # Preserve the additive contract until per-event membership is available.
    for stat in CampaignLinkStat.objects.filter(campaign=campaign).order_by().values(
            "url", "total_clicks", "unique_clickers"):
        row = merged.get(stat["url"])
        if row is None:
            merged[stat["url"]] = {"url": stat["url"], "total_clicks": stat["total_clicks"],
                                   "unique_clickers": stat["unique_clickers"]}
        else:
            # Cross-boundary repeat clickers (same identity clicking the same
            # link before and after the archive cutoff) count twice here; for
            # single-send newsletters that overlap is negligible.
            row = dict(row)
            row["total_clicks"] = row["total_clicks"] + stat["total_clicks"]
            row["unique_clickers"] = row["unique_clickers"] + stat["unique_clickers"]
            merged[stat["url"]] = row
    return sorted(merged.values(), key=lambda row: (-row["total_clicks"], row["url"]))


def campaign_link_click_payload(campaign: Campaign) -> dict:
    return {
        "campaign": campaign.external_key,
        "links": campaign_link_click_stats(campaign),
    }
