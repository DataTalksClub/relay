import json
import logging
import threading
from datetime import timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import DatabaseError, connection
from django.db.models import Count, Max, Q, Sum
from django.http import Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import Resolver404, resolve, reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from mailing.context_processors import ACTIVE_CLIENT_SESSION_KEY
from mailing.filter_navigation import removable_contact_filters
from mailing.forms import (
    AudienceForm,
    CampaignForm,
    ClientApiKeyForm,
    ClientForm,
    ContactStateForm,
    ContactSubscriptionForm,
    ContactTagAddForm,
    ContactTagRemoveForm,
    TagForm,
)
from mailing.middleware import database_error_response
from mailing.models import (
    Audience,
    BlockedSender,
    CallbackEndpoint,
    Campaign,
    CampaignRecipient,
    CampaignRecipientStatus,
    CampaignStatus,
    Client,
    ClientApiKey,
    ClientCallback,
    CmpCallback,
    EmailEvent,
    InboundAddress,
    InboundMessage,
    MailchimpSync,
    MailchimpTagMapping,
    Tag,
    TransactionalMessage,
    TransactionalMessageStatus,
)
from mailing.services.api import (
    CONTACT_PREFERENCE_BATCH_MAX_BODY,
    ApiValidationError,
    add_contact_tag_for_client,
    campaign_recipients_for_client,
    cancel_campaign_for_client,
    erase_contact_for_client,
    get_campaign_for_client,
    get_client_sender_policy_for_client,
    get_contact_history_for_client,
    get_contact_preferences_batch_for_client,
    get_contact_preferences_for_client,
    get_contact_status_for_client,
    get_transactional_message_status_for_client,
    get_transactional_messages_since_for_client,
    get_transactional_template_for_client,
    list_campaigns_for_client,
    list_transactional_templates_for_client,
    pause_campaign_for_client,
    preview_campaign_for_client,
    queue_campaign_for_client,
    recount_campaign_for_client,
    remove_contact_tag_for_client,
    replace_contact_tags_for_client,
    resume_campaign_for_client,
    retry_campaign_recipient_for_client,
    stop_campaign_for_client,
    submit_campaign_for_client,
    subscribe_for_client,
    test_send_campaign_for_client,
    unsubscribe_for_client,
    update_client_sender_policy_for_client,
    update_contact_preferences_for_client,
    update_contact_suppression_for_client,
    update_contact_validation_for_client,
    update_contact_verification_for_client,
    upsert_campaign_for_client,
    upsert_contact_for_client,
    upsert_transactional_template_for_client,
    validate_contact_scope,
)
from mailing.services.api_docs import (
    DEMO_API_KEYS,
    build_openapi_spec,
    docs_base_url,
    endpoint_groups,
    workflow_examples,
)
from mailing.services.auth import authenticate_bearer_token
from mailing.services.campaign_link_stats import campaign_link_click_payload
from mailing.services.campaign_sender import render_campaign_message
from mailing.services.campaigns import (
    CampaignNotReady,
    CampaignQueueTimeout,
    CampaignRecipientConflict,
    campaign_send_issues,
    estimate_campaign_recipients,
    request_campaign_queue,
)
from mailing.services.contact_import_export import (
    bulk_import_contacts_for_client,
    csv_import_contacts_for_client,
    export_contacts_csv_for_client,
    export_contacts_for_client,
    parse_query_bool,
    stream_contacts_csv_for_client,
)
from mailing.services.geo import client_ip, geo_for_request
from mailing.services.inbound_views import (
    BLOCK_ORIGIN_BUTTON,
    DEFAULT_STATE,
    block_sender,
    list_addresses,
    list_blocked_senders,
    list_messages,
    mark_read,
    unblock_sender,
    unread_sender_count,
)
from mailing.services.mailchimp import (
    mailchimp_status_payload,
    reconcile_tag_mappings_for_client,
    update_mailchimp_config_for_client,
)
from mailing.services.newsletters import NEWSLETTER_METADATA_KEY, campaign_newsletter_issue
from mailing.services.operator_management import (
    add_contact_tag,
    assume_recipient_sent,
    client_api_keys_for_detail,
    create_api_key,
    create_or_update_audience,
    create_or_update_client,
    create_or_update_tag,
    latest_audits_for,
    remove_contact_tag,
    revoke_api_key,
    update_contact_state,
    update_subscription,
)
from mailing.services.operator_ui import (
    RECIPIENT_FILTER_LABELS,
    Badge,
    audience_detail_queryset,
    audience_list_rows,
    audience_queryset,
    campaign_list_rows,
    campaign_metadata,
    campaign_queryset,
    campaign_recent_events,
    campaign_recipient_queryset,
    campaign_send_progress,
    campaign_stat_groups,
    campaign_status_badge,
    contact_campaign_history,
    contact_detail_context,
    contact_detail_queryset,
    contact_event_timeline,
    contact_explorer_options,
    contact_explorer_queryset,
    contact_result_rows,
    contact_transactional_history,
    dashboard_context,
    delivery_tone,
    event_context,
    metadata_summary,
    parse_contact_explorer_filters,
    worker_health,
)
from mailing.services.public_lists import (
    confirm_public_verification,
    load_public_client,
    public_list,
    request_public_signup,
)
from mailing.services.recipient_lists import (
    bulk_remove_recipient_list_members_for_client,
    bulk_upsert_recipient_list_members_for_client,
    create_recipient_list_import_job_for_client,
    get_recipient_list_for_client,
    get_recipient_list_import_job_for_client,
    get_recipient_list_members_for_client,
    reconcile_recipient_list_for_client,
    remove_recipient_list_member_for_client,
    upsert_recipient_list_for_client,
    upsert_recipient_list_member_for_client,
)
from mailing.services.ses_quota import ses_quota_rows
from mailing.services.ses_webhooks import (
    SesWebhookError,
    SnsSignatureError,
    check_sns_body_size,
    ingest_sns_webhook,
)
from mailing.services.tag_welcome import send_tag_welcome_for_client
from mailing.services.tokens import get_recipient_by_unsubscribe_token, is_test_unsubscribe_token
from mailing.services.tracking import TRANSPARENT_GIF, apply_resubscribe, apply_unsubscribe, record_click, record_open
from mailing.services.transactional import (
    TransactionalSendRejected,
    cancel_transient_batch_for_client,
    confirm_category_verification_for_client,
    get_transactional_template_versions_for_client,
    preview_transactional_template_for_client,
    publish_transactional_template_for_client,
    request_category_verification_for_client,
    send_transactional_email_for_client,
    send_transactional_email_to_recipient_list_for_client,
    send_transactional_email_to_transient_recipient_list_for_client,
    test_send_transactional_template_for_client,
    transient_batch_readback_for_client,
)
from mailing.services.transactional_catalog import (
    catalog_context,
    filter_transactional_templates,
    recent_message_rows,
    template_catalog_rows,
    transactional_queue_queryset,
    transactional_template_queryset,
)
from mailing.services.worker_status import sandbox_worker_statuses, worker_status_payload
from mailing.setup_views import client_setup_context

logger = logging.getLogger(__name__)


def health(request):
    from mailing.services.inbound_routing import routing_health  # noqa: PLC0415

    routing = routing_health()
    return JsonResponse(
        {"status": "fail" if routing["status"] == "FAIL" else "ok", "service": "relay", "inbound_routing": routing},
        status=503 if routing["status"] == "FAIL" else 200,
    )


def liveness(request):
    """DB-free process liveness endpoint for local/container probes."""
    return JsonResponse({"status": "alive", "service": "relay"})


def readiness(request):
    import os  # noqa: PLC0415 - read baked release identity without settings plumbing

    release = {
        "image_tag": os.environ.get("RELAY_IMAGE_TAG", "unknown") or "unknown",
        "source_sha": os.environ.get("RELAY_SOURCE_SHA", "unknown") or "unknown",
    }
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except DatabaseError as exc:
        response = database_error_response(request, exc, force_json=True)
        if response.status_code == 503:
            response["X-Relay-503-Reason"] = "readiness_database_unavailable"
        return response
    return JsonResponse({"status": "ready", "service": "relay", **release})


def active_operator_client(request):
    client_id = request.session.get(ACTIVE_CLIENT_SESSION_KEY)
    if not client_id:
        only_client = Client.objects.select_related("organization").first()
        if only_client is not None and not Client.objects.exclude(pk=only_client.pk).exists():
            request.session[ACTIVE_CLIENT_SESSION_KEY] = only_client.id
            return only_client
        return None
    client = Client.objects.select_related("organization").filter(pk=client_id).first()
    if client is None:
        request.session.pop(ACTIVE_CLIENT_SESSION_KEY, None)
    return client


def scoped_redirect_url(request):
    fallback = reverse("mailing:dashboard")
    next_url = request.POST.get("next") or request.GET.get("next") or fallback
    if url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return next_url
    return fallback


def require_active_client(request):
    client = active_operator_client(request)
    expected_client = request.POST.get("operator_client_id") if request.method == "POST" else None
    if expected_client and (client is None or expected_client != str(client.id)):
        messages.warning(
            request, "The active client changed in another tab. Review the selected client before trying again."
        )
        return None
    if client is None:
        messages.info(request, "Select an active client before using this section.")
    return client


@staff_member_required
def dashboard(request):
    active_client = active_operator_client(request)
    return render(
        request,
        "mailing/dashboard.html",
        {
            "dashboard": dashboard_context(active_client),
            "active_client": active_client,
            "clients": Client.objects.select_related("organization").order_by("organization__slug", "slug"),
        },
    )


def paginate(request, queryset, *, per_page):
    paginator = Paginator(queryset, per_page)
    return paginator.get_page(request.GET.get("page"))


def pagination_querystring(request):
    params = request.GET.copy()
    params.pop("page", None)
    return params.urlencode()


@staff_member_required
def ses_quota(request):
    rows = ses_quota_rows()
    configured = rows[0]["configured_max_send_rate"] if rows else settings.SES_ACCOUNT_MAX_SEND_RATE_PER_SECOND
    return render(request, "mailing/operator/ses_quota.html", {"rows": rows, "configured_max_send_rate": configured})


@staff_member_required
def service_home(request):
    """Landing page for the shared service: everything here ignores the selected client."""
    workers = sandbox_worker_statuses()
    health_label, health_tone = worker_health(workers)
    return render(
        request,
        "mailing/operator/service_home.html",
        {
            "health_label": health_label,
            "health_tone": health_tone,
            "waiting_count": sum(worker.backlog_count or 0 for worker in workers),
            "unread_senders": unread_sender_count(),
        },
    )


@staff_member_required
def api_docs(request):
    base_url = docs_base_url()
    return render(
        request,
        "mailing/operator/api_docs.html",
        {
            "endpoint_groups": endpoint_groups(),
            "workflow_examples": workflow_examples(base_url),
            "demo_api_keys": DEMO_API_KEYS,
            "docs_base_url": base_url,
            "openapi_json_url": "mailing:api_docs_json",
        },
    )


@staff_member_required
def api_docs_json(request):
    return JsonResponse(build_openapi_spec(request), json_dumps_params={"indent": 2})


@staff_member_required
@require_GET
def api_worker_status(request):
    return JsonResponse(worker_status_payload())


@staff_member_required
def template_catalog(request):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    templates = paginate(
        request,
        filter_transactional_templates(transactional_template_queryset(), str(active_client.id)),
        per_page=25,
    )
    return render(
        request,
        "mailing/operator/template_catalog.html",
        {
            "templates": templates,
            "template_rows": template_catalog_rows(templates.object_list),
            "active_client": active_client,
            "pagination_querystring": pagination_querystring(request),
        },
    )


@staff_member_required
def template_detail(request, template_id):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    template = get_object_or_404(transactional_template_queryset(), pk=template_id, client=active_client)
    recent_messages = template.transactional_messages.select_related("contact").order_by("-created_at", "-id")[:10]
    return render(
        request,
        "mailing/operator/template_detail.html",
        catalog_context(template) | {"recent_message_rows": recent_message_rows(recent_messages)},
    )


@staff_member_required
def transactional_queue(request):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    queue = paginate(request, transactional_queue_queryset(active_client), per_page=25)
    all_queued_total = TransactionalMessage.objects.filter(status=TransactionalMessageStatus.QUEUED).count()
    return render(
        request,
        "mailing/operator/transactional_queue.html",
        {
            "active_client": active_client,
            "queue": queue,
            "message_rows": recent_message_rows(queue.object_list),
            "queued_total": queue.paginator.count,
            "other_clients_queued_total": max(all_queued_total - queue.paginator.count, 0),
            "pagination_querystring": pagination_querystring(request),
        },
    )


@staff_member_required
def email_activity(request):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    query = request.GET.get("q", "").strip()[:320]
    status = request.GET.get("status", "")
    period = request.GET.get("period", "")
    status_options = [("delivered", "Delivered"), *TransactionalMessageStatus.choices]
    if status not in dict(status_options):
        status = ""
    if period not in {"", "1", "7", "30"}:
        period = ""
    queryset = TransactionalMessage.objects.filter(client=active_client).select_related("contact", "template")
    if query:
        queryset = queryset.filter(
            Q(email__icontains=query) | Q(subject__icontains=query) | Q(template__name__icontains=query)
        )
    if status == "delivered":
        queryset = queryset.filter(delivered_at__isnull=False)
    elif status:
        queryset = queryset.filter(status=status)
    if period:
        queryset = queryset.filter(created_at__gte=timezone.now() - timedelta(days=int(period)))
    activity = paginate(request, queryset.order_by("-created_at", "-id"), per_page=25)
    rows = []
    for row in recent_message_rows(activity.object_list):
        badge = row.badge
        if row.message.status == TransactionalMessageStatus.SENT:
            badge = Badge("Delivered", "success") if row.message.delivered_at else Badge("Sent to provider", "neutral")
        rows.append({"message": row.message, "badge": badge})
    return render(
        request,
        "mailing/operator/email_activity.html",
        {
            "active_client": active_client,
            "activity": activity,
            "message_rows": rows,
            "query": query,
            "status": status,
            "period": period,
            "status_options": status_options,
            "pagination_querystring": pagination_querystring(request),
        },
    )


@staff_member_required
def transactional_message_detail(request, message_id):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    message = get_object_or_404(
        TransactionalMessage.objects.select_related("client", "contact", "template"),
        pk=message_id,
        client=active_client,
    )
    events = (
        EmailEvent.objects.filter(transactional_message=message)
        .select_related("contact", "client", "audience", "campaign")
        .order_by("-created_at", "-id")
    )
    event_rows = [
        {"event": event, "context": event_context(event), "metadata_summary": metadata_summary(event.metadata)}
        for event in events
    ]
    callback_rows = ClientCallback.objects.filter(
        transactional_message=message,
    ).select_related("endpoint", "email_event", "transactional_message").order_by("sequence")
    cmp_callback_rows = CmpCallback.objects.filter(
        email_event__transactional_message=message,
    ).select_related("email_event", "contact", "client", "audience").order_by("-created_at", "-id")
    badge = Badge(message.get_status_display(), delivery_tone(message.status))
    if message.status == TransactionalMessageStatus.SENT:
        badge = Badge("Delivered", "success") if message.delivered_at else Badge("Sent to provider", "neutral")
    return render(
        request,
        "mailing/operator/transactional_message_detail.html",
        {
            "message": message,
            "return_url": email_activity_return_url(request),
            "badge": badge,
            "event_rows": event_rows,
            "callback_rows": callback_rows,
            "cmp_callback_rows": cmp_callback_rows,
            "metadata_summary": metadata_summary(message.metadata),
        },
    )


@staff_member_required
@require_POST
def transactional_message_retry(request, message_id):
    """Operator UI action: re-queue one failed transactional message."""
    from mailing.services.transactional_retry import (  # noqa: PLC0415
        TransactionalRetryError,
        retry_transactional_message,
    )

    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    message = get_object_or_404(
        TransactionalMessage.objects.select_related("client", "contact", "template"),
        pk=message_id,
        client=active_client,
    )
    reason = (request.POST.get("reason") or "").strip()
    force = request.POST.get("force") == "1"
    try:
        retry_transactional_message(message.pk, actor=request.user, reason=reason, force=force)
    except TransactionalRetryError as exc:
        messages.error(request, f"Retry refused ({exc.code}): {exc}")
        return redirect("mailing:transactional_message_detail", message_id=message.id)
    messages.success(request, f"Message {message.id} re-queued for delivery.")
    return redirect("mailing:transactional_message_detail", message_id=message.id)


@staff_member_required
@require_GET
def inbound_list(request):
    """The receiving mailbox: a dakit list–detail split.

    Not client-scoped and deliberately so: a receiving address belongs to the
    Relay service, not to the tenant selected in the console, and scoping this
    to a client would hide mail that arrived for a different one. The address
    filter is how an operator narrows it.

    The open message lives in the URL (`?message=<id>`) next to the list's
    own filters, so a selection can be shared, reloaded and reached with
    Back/Forward.
    """
    state = request.GET.get("state")
    if state == "all":
        state = None
    elif not state:
        # No state in the query means the default view, which is unread. It
        # cannot be None here, because None means "no filter" and the mailbox
        # would open on everything an operator has already dealt with.
        state = DEFAULT_STATE

    query = request.GET.get("q", "")
    address_filter = request.GET.get("address", "")
    context = list_messages(
        state=state,
        query=query,
        address=address_filter,
        page=request.GET.get("page", 1),
        per_page=request.GET.get("per_page", 50),
        show_automated=request.GET.get("automated") == "show",
    )
    # Whether anything narrowed this view. The template cannot infer it from
    # `state`, because the default view has a state too -- it is just the one
    # an operator did not choose, and "no unread mail" is the honest thing to
    # say there where "no messages match" would be a lie about the mailbox.
    narrowed = bool(query or address_filter or request.GET.get("state"))
    # The state the operator chose, as the links and the form spell it: ""
    # for the default unread view, "all" for every state. `context["state"]`
    # cannot say this, because "all" reaches it as "" and the default as
    # "received".
    state_choice = request.GET.get("state") or ""
    if state_choice == DEFAULT_STATE:
        state_choice = ""
    list_url = inbox_list_url(request)
    selected = None
    selected_id = request.GET.get("message", "")
    if selected_id.isdigit():
        selected = get_object_or_404(InboundMessage, pk=int(selected_id))
        # The list was read before opening marks the message read, so its
        # row keeps its place in the unread view; show the new state on it.
        selected_context = inbound_message_context(selected, list_url)
        for row in context["rows"]:
            if row.pk == selected.pk:
                row.state = selected.state
    else:
        selected_context = {}
    return render(
        request,
        "mailing/operator/inbound_list.html",
        {
            **context,
            **selected_context,
            "narrowed": narrowed,
            "state_choice": state_choice,
            "addresses": list_addresses(),
            "list_url": list_url,
            "selected": selected,
        },
    )


def inbound_message_context(message, list_url):
    """The detail pane for one inbound message; opening it marks it read."""
    body = ""
    if message.has_body and message.state != "blocked":
        from mailing.services.inbound_email import load_body_text  # noqa: PLC0415 - avoids an import cycle

        body = load_body_text(message)
    if message.state == "received":
        mark_read(message)
    return {
        "message": message,
        "body": body,
        "return_url": list_url,
        "badge": Badge(
            message.get_state_display(),
            {"blocked": "danger", "read": "neutral"}.get(message.state, "warning"),
        ),
        "blocked_rule": message.blocked_rule,
    }


@staff_member_required
def inbound_message_detail(request, message_id):
    """POST target for a message's actions; a GET opens it in the mailbox split."""
    message = get_object_or_404(InboundMessage, pk=message_id)
    if request.method != "POST":
        return redirect(inbox_message_url(inbox_return_url(request), message.pk))
    action = request.POST.get("action", "")
    if action == "mark_read":
        mark_read(message)
        messages.success(request, "Message marked as read.")
    elif action == "mark_unread":
        if message.state == "read":
            message.state = "received"
            message.save(update_fields=["state", "updated_at"])
            messages.success(request, "Message marked as unread.")
        return redirect(inbox_return_url(request))
    elif action == BLOCK_ORIGIN_BUTTON:
        scope = request.POST.get("scope", "address")
        blocked, created = block_sender(
            message=message,
            scope=scope,
            value=message.sender_address if scope == "address" else message.sender_domain,
            origin=BLOCK_ORIGIN_BUTTON,
            actor=request.user,
        )
        if blocked is None:
            messages.error(request, "That message has no sender address to block.")
        elif created:
            verb = "domain" if scope == "domain" else "sender"
            messages.success(request, f"Blocked {verb} {blocked.value}. Future mail is discarded.")
            if message.state == "received":
                message.state = "read"
                message.blocked_rule = blocked
                message.save(update_fields=["state", "blocked_rule", "updated_at"])
        else:
            messages.info(request, f"{blocked.value} was already blocked.")
    elif action == "unblock":
        if message.blocked_rule_id:
            unblock_sender(message.blocked_rule)
            messages.success(request, "Sender unblocked.")
    return redirect(inbox_message_url(inbox_return_url(request), message.pk))


@staff_member_required
def inbound_address_list(request):
    return render(
        request,
        "mailing/operator/inbound_address_list.html",
        {
            "addresses": list_addresses(),
            "blocked_rules": list_blocked_senders(),
            "routes": sorted(settings.INBOUND_EMAIL_ROUTES),
        },
    )


@staff_member_required
@require_http_methods(["GET", "POST"])
def inbound_address_create(request):
    if request.method == "POST":
        local_part = request.POST.get("local_part", "").strip().lower()
        domain = request.POST.get("domain", "").strip().lower()
        note = request.POST.get("note", "").strip()
        if not local_part or "@" in local_part:
            messages.error(request, "Enter a local part with no @ and no spaces.")
        elif not domain or "@" in domain:
            messages.error(request, "Enter a domain with no @.")
        else:
            address, created = InboundAddress.objects.get_or_create(
                local_part=local_part,
                domain=domain,
                defaults={"note": note},
            )
            if created:
                messages.success(request, f"{address.address} will receive mail from now on.")
            else:
                messages.info(request, f"{address.address} already exists.")
            return redirect("mailing:inbound_address_list")
    return render(request, "mailing/operator/inbound_address_form.html", {"domain_hint": settings.INBOUND_EMAIL_ROUTES})


@staff_member_required
@require_POST
def inbound_address_archive(request, address_id):
    address = get_object_or_404(InboundAddress, pk=address_id)
    address.is_active = not address.is_active
    address.save(update_fields=["is_active", "updated_at"])
    verb = "Retired" if not address.is_active else "Reactivated"
    messages.success(request, f"{verb} {address.address}.")
    return redirect("mailing:inbound_address_list")


@staff_member_required
@require_POST
def blocked_sender_delete(request, blocked_id):
    rule = get_object_or_404(BlockedSender, pk=blocked_id)
    unblock_sender(rule)
    messages.success(request, f"{rule.value} will receive mail again.")
    return redirect("mailing:inbound_address_list")


@staff_member_required
def campaign_list(request):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    campaigns = paginate(request, campaign_queryset(active_client), per_page=25)
    return render(
        request,
        "mailing/operator/campaign_list.html",
        {
            "active_client": active_client,
            "campaigns": campaigns,
            "campaign_rows": campaign_list_rows(campaigns.object_list),
            "pagination_querystring": pagination_querystring(request),
        },
    )


def newsletter_issue_for(campaign):
    """The newsletter issue a campaign was assembled from; no query for ordinary campaigns."""
    metadata = campaign.metadata if isinstance(campaign.metadata, dict) else {}
    return campaign_newsletter_issue(campaign) if NEWSLETTER_METADATA_KEY in metadata else None


@staff_member_required
@require_http_methods(["GET", "POST"])
def campaign_create(request):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    if request.method == "GET" and request.GET.get("type") != "regular":
        return render(request, "mailing/operator/campaign_new_choice.html", {"active_client": active_client})
    form = CampaignForm(request.POST or None, active_client=active_client)
    if request.method == "POST" and form.is_valid():
        campaign = form.save()
        messages.success(request, "Campaign draft created.")
        return redirect("mailing:campaign_detail", campaign_id=campaign.id)

    return render(
        request,
        "mailing/operator/campaign_form.html",
        {"form": form, "mode": "create", "campaign": None, "active_client": active_client},
    )


@staff_member_required
@require_http_methods(["GET", "POST"])
def campaign_edit(request, campaign_id):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    campaign = get_object_or_404(
        Campaign.objects.select_related("client", "audience"), pk=campaign_id, client=active_client
    )
    form = CampaignForm(request.POST or None, instance=campaign, active_client=active_client)
    if request.method == "POST" and form.is_valid():
        campaign = form.save()
        messages.success(request, "Campaign draft updated.")
        return redirect("mailing:campaign_detail", campaign_id=campaign.id)

    return render(
        request,
        "mailing/operator/campaign_form.html",
        {
            "form": form,
            "mode": "edit",
            "campaign": campaign,
            "active_client": active_client,
            "newsletter_issue": newsletter_issue_for(campaign),
        },
    )


@staff_member_required
def campaign_detail(request, campaign_id):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    campaign = get_object_or_404(
        Campaign.objects.select_related("client", "audience", "audience__organization"),
        pk=campaign_id,
        client=active_client,
    )

    active_filter = request.GET.get("filter", "")
    recipient_query = request.GET.get("recipient_q", "").strip()[:320]
    recipient_queryset = campaign_recipient_queryset(campaign, active_filter)
    if recipient_query:
        recipient_queryset = recipient_queryset.filter(email__icontains=recipient_query)
    recipients = paginate(request, recipient_queryset, per_page=50)
    recipient_rows = [
        {"recipient": recipient, "badge": Badge(recipient.get_status_display(), delivery_tone(recipient.status))}
        for recipient in recipients.object_list
    ]
    estimate = (
        estimate_campaign_recipients(campaign)
        if campaign.status in {CampaignStatus.DRAFT, CampaignStatus.SCHEDULED}
        else None
    )
    preview_rows = [
        {"row": row, "tone": "success" if row.status == CampaignRecipientStatus.PENDING else "warning"}
        for row in (estimate.preview_rows if estimate else [])
    ]
    confirm_queue = request.GET.get("confirm_send") == "1" and campaign.status == CampaignStatus.DRAFT
    send_progress = campaign_send_progress(campaign)
    stat_groups = campaign_stat_groups(campaign, send_progress)
    send_issues = campaign_send_issues(campaign)
    preview_error = ""
    try:
        rendered_preview = render_campaign_message(campaign)
    except ValueError:
        rendered_preview = None
        preview_error = "The message could not be previewed. Review the content before sending."
    events = campaign_recent_events(campaign)[:10]
    event_rows = [{"event": event, "metadata_summary": metadata_summary(event.metadata)} for event in events]
    from mailing.campaign_detail_metrics import campaign_delivery_context  # noqa: PLC0415
    from mailing.campaign_ui_views import campaign_timing_context  # noqa: PLC0415 - URL imports operator actions
    newsletter_issue = newsletter_issue_for(campaign)

    return render(
        request,
        "mailing/operator/campaign_detail.html",
        {
            **campaign_timing_context(campaign),
            **campaign_delivery_context(campaign, send_progress),
            "campaign": campaign,
            "newsletter_issue": newsletter_issue,
            "campaign_meta": campaign_metadata(campaign, newsletter_issue=newsletter_issue),
            "recipient_query": recipient_query,
            "active_client": active_client,
            "campaign_badge": campaign_status_badge(campaign.status),
            "can_edit": campaign.status == CampaignStatus.DRAFT,
            "can_queue": campaign.status == CampaignStatus.DRAFT and not send_issues,
            "send_issues": send_issues,
            "rendered_preview": rendered_preview,
            "preview_error": preview_error,
            "campaign_sender": settings.DEFAULT_FROM_EMAIL,
            "confirm_queue": confirm_queue,
            "estimate": estimate,
            "stat_groups": stat_groups,
            "send_progress": send_progress,
            "recipients": recipients,
            "recipient_rows": recipient_rows,
            "preview_rows": preview_rows,
            "event_rows": event_rows,
            "recipient_filter_labels": RECIPIENT_FILTER_LABELS,
            "active_filter": active_filter if active_filter in RECIPIENT_FILTER_LABELS else "",
            "pagination_querystring": pagination_querystring(request),
        },
    )


@staff_member_required
@require_GET
def campaign_links_json(request, campaign_id):
    """Serve per-link stats to the staff campaign page within its active client scope."""
    active_client = require_active_client(request)
    if active_client is None:
        return JsonResponse({"error": {"message": "Select an active client."}}, status=403)
    campaign = get_object_or_404(Campaign, pk=campaign_id, client=active_client)
    return JsonResponse(campaign_link_click_payload(campaign))


@staff_member_required
@require_POST
def campaign_queue(request, campaign_id):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    campaign = get_object_or_404(Campaign, pk=campaign_id, client=active_client)
    if request.POST.get("confirm") != "1":
        messages.warning(request, "Confirm the recipient estimate before queueing this campaign.")
        return redirect(f"{reverse('mailing:campaign_detail', args=[campaign.id])}?confirm_send=1")
    reviewed_count = request.POST.get("reviewed_recipient_count")
    if reviewed_count is not None and reviewed_count != str(estimate_campaign_recipients(campaign).recipient_count):
        messages.warning(request, "The recipient count changed. Review the updated recipients before sending.")
        return redirect(f"{reverse('mailing:campaign_detail', args=[campaign.id])}?confirm_send=1")
    try:
        result = request_campaign_queue(
            campaign, expected_revision=request.POST.get("review_revision"), reject_past_schedule=True
        )
    except (CampaignNotReady, CampaignQueueTimeout) as exc:
        messages.error(request, str(exc))
        return redirect("mailing:campaign_detail", campaign_id=campaign.id)
    if result.scheduled:
        messages.success(
            request, "Campaign scheduled. Eligible recipients will be selected at dispatch time; no email was sent."
        )
    elif result.snapshotting:
        messages.success(
            request,
            "Queueing started in the background. This page shows live progress; no email was sent yet.",
        )
    elif result.accepted:
        messages.success(request, "Campaign queued.")
    else:
        messages.info(request, "Campaign was already queued or locked for sending.")
    return redirect("mailing:campaign_detail", campaign_id=campaign.id)


@staff_member_required
@require_POST
def campaign_recipient_assume_sent(request, campaign_id, recipient_id):
    """Operator resolution: mark one recipient as sent without resending."""
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    campaign = get_object_or_404(Campaign, pk=campaign_id, client=active_client)
    recipient = get_object_or_404(CampaignRecipient, pk=recipient_id, campaign=campaign)
    try:
        assume_recipient_sent(actor=request.user, campaign=campaign, recipient=recipient)
    except CampaignRecipientConflict:
        messages.error(request, "Only failed recipients can be marked as assumed sent.")
        return redirect(f"{reverse('mailing:campaign_detail', args=[campaign.id])}?filter=failed")
    messages.success(request, "Recipient marked as assumed sent without resending.")
    return redirect("mailing:campaign_detail", campaign_id=campaign.id)


@staff_member_required
def contact_search(request):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    filters = parse_contact_explorer_filters(request.GET, forced_client_id=active_client.id)
    contacts = paginate(request, contact_explorer_queryset(filters), per_page=25)
    rows = contact_result_rows(contacts.object_list, client=active_client)
    return render(
        request,
        "mailing/operator/contact_search.html",
        {
            "active_client": active_client,
            "filters": filters,
            "options": contact_explorer_options(active_client),
            "contacts": contacts,
            "contact_rows": rows,
            "active_filters": removable_contact_filters(request, filters),
            "pagination_querystring": pagination_querystring(request),
        },
    )


def get_contact_by_email_or_404(contact_email):
    return get_object_or_404(contact_detail_queryset(), normalized_email=contact_email.casefold())


@staff_member_required
def contact_detail(request, contact_email, *, bound_forms=None):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    contact = get_object_or_404(contact_detail_queryset(), normalized_email=contact_email.casefold())
    events = paginate(request, contact_event_timeline(contact, active_client), per_page=50)
    event_rows = [
        {"event": event, "context": event_context(event), "metadata_summary": metadata_summary(event.metadata)}
        for event in events.object_list
    ]
    campaign_history = paginate(request, contact_campaign_history(contact, active_client), per_page=25)
    transactional_history = paginate(request, contact_transactional_history(contact, active_client), per_page=25)
    detail_context = contact_detail_context(
        contact,
        active_client,
        events=events.object_list if events.number == 1 else None,
        campaign_history=campaign_history.object_list if campaign_history.number == 1 else None,
        transactional_history=transactional_history.object_list if transactional_history.number == 1 else None,
    )
    transactional_rows = [
        {"message": message, "metadata_summary": metadata_summary(message.metadata)}
        for message in transactional_history.object_list
    ]
    return render(
        request,
        "mailing/operator/contact_detail.html",
        {
            "contact": contact,
            "active_client": active_client,
            "eligibility": detail_context.eligibility,
            "subscriptions": detail_context.subscriptions,
            "contact_tags": detail_context.contact_tags,
            "verification_badge": detail_context.verification_badge,
            "validation_badge": detail_context.validation_badge,
            "subscription_badge": detail_context.subscription_badge,
            "sendability": detail_context.sendability,
            "metrics": detail_context.metrics,
            "recent_activity": detail_context.recent_activity,
            "campaign_history": campaign_history,
            "transactional_history": transactional_history,
            "transactional_rows": transactional_rows,
            "events": events,
            "event_rows": event_rows,
            "audit_rows": latest_audits_for(contact),
            "return_url": contact_return_url(request),
            "contact_state_form": ContactStateForm(
                auto_id="state_%s",
                initial={
                    "verified_state": "verified" if contact.verified_at else "unverified",
                    "email_validation_status": contact.email_validation_status,
                    "email_validation_reason": contact.email_validation_reason,
                    "global_unsubscribed": contact.global_unsubscribed_at is not None,
                    "hard_bounced": contact.hard_bounced_at is not None,
                    "complained": contact.complained_at is not None,
                },
            ),
            "subscription_form": ContactSubscriptionForm(active_client=active_client, auto_id="subscription_%s"),
            "tag_add_form": ContactTagAddForm(active_client=active_client, auto_id="tag_add_%s"),
            "tag_remove_form": ContactTagRemoveForm(
                contact=contact, active_client=active_client, auto_id="tag_remove_%s"
            ),
            "pagination_querystring": pagination_querystring(request),
            **(bound_forms or {}),
        },
    )


def contact_return_url(request):
    candidate = request.GET.get("return_to", "") or request.GET.get("return", "") or request.headers.get("Referer", "")
    if candidate and url_has_allowed_host_and_scheme(candidate, allowed_hosts={request.get_host()}):
        parsed = urlsplit(candidate)
        if parsed.path == reverse("mailing:contact_search") or parsed.path.startswith("/audiences/"):
            return parsed.path + (f"?{parsed.query}" if parsed.query else "")
    return reverse("mailing:contact_search")


def contact_record_redirect(request, contact):
    destination = reverse("mailing:contact_detail", args=[contact.normalized_email])
    if request.GET.get("return"):
        from urllib.parse import urlencode  # noqa: PLC0415

        destination += "?" + urlencode({"return": contact_return_url(request)})
    return redirect(destination)


def email_activity_return_url(request):
    candidate = request.GET.get("return", "")
    if candidate and url_has_allowed_host_and_scheme(candidate, allowed_hosts={request.get_host()}):
        parsed = urlsplit(candidate)
        if parsed.path in {reverse("mailing:email_activity"), reverse("mailing:transactional_queue")}:
            return parsed.path + (f"?{parsed.query}" if parsed.query else "")
    return reverse("mailing:email_activity")


def inbox_return_url(request):
    """The mailbox list (its filters, without an open message) a message
    action returns to, taken from `?return=`."""
    candidate = request.GET.get("return", "")
    if candidate and url_has_allowed_host_and_scheme(candidate, allowed_hosts={request.get_host()}):
        parsed = urlsplit(candidate)
        if parsed.path == reverse("mailing:inbound_list"):
            query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True) if key != "message"]
            return parsed.path + (f"?{urlencode(query)}" if query else "")
    return reverse("mailing:inbound_list")


def inbox_list_url(request):
    """This mailbox view's own URL without the open message."""
    query = [(key, value) for key, value in request.GET.items() if key != "message"]
    return reverse("mailing:inbound_list") + (f"?{urlencode(query)}" if query else "")


def inbox_message_url(list_url, message_id):
    separator = "&" if "?" in list_url else "?"
    return f"{list_url}{separator}message={message_id}"


@staff_member_required
@require_POST
def contact_state_update(request, contact_email):
    if require_active_client(request) is None:
        return redirect("mailing:dashboard")
    contact = get_contact_by_email_or_404(contact_email)
    form = ContactStateForm(request.POST)
    if form.is_valid():
        update_contact_state(
            actor=request.user,
            contact=contact,
            verified_state=form.cleaned_data["verified_state"],
            validation_status=form.cleaned_data["email_validation_status"],
            validation_reason=form.cleaned_data["email_validation_reason"],
            suppression_flags={
                "global_unsubscribed": form.cleaned_data["global_unsubscribed"],
                "hard_bounced": form.cleaned_data["hard_bounced"],
                "complained": form.cleaned_data["complained"],
            },
        )
        messages.success(request, "Contact state updated.")
    else:
        messages.error(request, "Contact state was not updated; check the form values.")
    return contact_record_redirect(request, contact)


@staff_member_required
@require_POST
def contact_subscription_update(request, contact_email):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    contact = get_contact_by_email_or_404(contact_email)
    form = ContactSubscriptionForm(request.POST, active_client=active_client, auto_id="subscription_%s")
    if form.is_valid():
        update_subscription(
            actor=request.user,
            contact=contact,
            audience=form.cleaned_data["audience"],
            client=form.cleaned_data["client"],
            status=form.cleaned_data["status"],
            unsubscribe_reason=form.cleaned_data["unsubscribe_reason"],
            verified=form.cleaned_data["verified"],
        )
        messages.success(request, "Subscription updated.")
    else:
        messages.error(request, "Subscription was not updated; check the form values.")
    if form.errors:
        return contact_detail(request, contact_email, bound_forms={"subscription_form": form})
    return contact_record_redirect(request, contact)


@staff_member_required
@require_POST
def contact_tag_add(request, contact_email):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    contact = get_contact_by_email_or_404(contact_email)
    form = ContactTagAddForm(request.POST, active_client=active_client, auto_id="tag_add_%s")
    if form.is_valid():
        add_contact_tag(
            actor=request.user,
            contact=contact,
            audience=form.cleaned_data["audience"],
            tag=form.cleaned_data["tag"],
            name=form.cleaned_data["new_tag_name"],
            slug=form.cleaned_data["new_tag_slug"],
        )
        messages.success(request, "Tag added.")
    else:
        messages.error(request, "Tag was not added; check the form values.")
    if form.errors:
        return contact_detail(request, contact_email, bound_forms={"tag_add_form": form})
    return contact_record_redirect(request, contact)


@staff_member_required
@require_POST
def contact_tag_remove(request, contact_email):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    contact = get_contact_by_email_or_404(contact_email)
    form = ContactTagRemoveForm(request.POST, contact=contact, active_client=active_client, auto_id="tag_remove_%s")
    if form.is_valid():
        remove_contact_tag(actor=request.user, contact=contact, tag=form.cleaned_data["membership"].tag)
        messages.success(request, "Tag removed.")
    else:
        messages.error(request, "Tag was not removed; check the form values.")
    if form.errors:
        return contact_detail(request, contact_email, bound_forms={"tag_remove_form": form})
    return contact_record_redirect(request, contact)


@staff_member_required
def audience_list(request):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    audiences = paginate(request, audience_queryset(active_client), per_page=25)
    return render(
        request,
        "mailing/operator/audience_list.html",
        {
            "active_client": active_client,
            "audiences": audiences,
            "audience_rows": audience_list_rows(audiences.object_list, active_client),
            "pagination_querystring": pagination_querystring(request),
        },
    )


@staff_member_required
@require_http_methods(["GET", "POST"])
def audience_create(request):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    form = AudienceForm(request.POST or None, active_client=active_client)
    if request.method == "POST" and form.is_valid():
        audience = create_or_update_audience(actor=request.user, **form.cleaned_data)
        messages.success(request, "Audience created.")
        return redirect("mailing:audience_detail", audience_id=audience.id)
    return render(
        request, "mailing/operator/audience_form.html", {"form": form, "mode": "create", "active_client": active_client}
    )


@staff_member_required
@require_http_methods(["GET", "POST"])
def audience_edit(request, audience_id):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    audience = get_object_or_404(audience_detail_queryset(), pk=audience_id, organization=active_client.organization)
    form = AudienceForm(request.POST or None, instance=audience, active_client=active_client)
    if request.method == "POST" and form.is_valid():
        audience = create_or_update_audience(actor=request.user, audience=audience, **form.cleaned_data)
        messages.success(request, "Audience updated.")
        return redirect("mailing:audience_detail", audience_id=audience.id)
    return render(
        request,
        "mailing/operator/audience_form.html",
        {"form": form, "mode": "edit", "audience": audience, "active_client": active_client},
    )


@staff_member_required
def audience_detail(request, audience_id):
    from mailing.audience_ui import audience_page_context  # noqa: PLC0415

    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    audience = get_object_or_404(audience_detail_queryset(), pk=audience_id, organization=active_client.organization)
    return render(
        request, "mailing/operator/audience_detail.html", audience_page_context(request, audience, active_client)
    )


@staff_member_required
@require_http_methods(["GET", "POST"])
def tag_create(request, audience_id):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    audience = get_object_or_404(audience_detail_queryset(), pk=audience_id, organization=active_client.organization)
    form = TagForm(request.POST or None, audience=audience)
    if request.method == "POST" and form.is_valid():
        tag = create_or_update_tag(actor=request.user, audience=audience, **form.cleaned_data)
        messages.success(request, "Tag created.")
        return redirect("mailing:tag_detail", tag_id=tag.id)
    return render(request, "mailing/operator/tag_form.html", {"form": form, "audience": audience, "mode": "create"})


@staff_member_required
def tag_detail(request, tag_id):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    tag = get_object_or_404(
        Tag.objects.select_related("audience", "audience__organization"),
        pk=tag_id,
        audience__organization=active_client.organization,
    )
    return render(
        request,
        "mailing/operator/tag_detail.html",
        {
            "tag": tag,
            "membership_count": tag.contact_tags.count(),
            "audit_rows": latest_audits_for(tag),
        },
    )


@staff_member_required
@require_http_methods(["GET", "POST"])
def tag_edit(request, tag_id):
    active_client = require_active_client(request)
    if active_client is None:
        return redirect("mailing:dashboard")
    tag = get_object_or_404(
        Tag.objects.select_related("audience"), pk=tag_id, audience__organization=active_client.organization
    )
    form = TagForm(request.POST or None, instance=tag, audience=tag.audience)
    if request.method == "POST" and form.is_valid():
        tag = create_or_update_tag(actor=request.user, tag=tag, audience=tag.audience, **form.cleaned_data)
        messages.success(request, "Tag updated.")
        return redirect("mailing:tag_detail", tag_id=tag.id)
    return render(
        request, "mailing/operator/tag_form.html", {"form": form, "tag": tag, "audience": tag.audience, "mode": "edit"}
    )


@staff_member_required
def client_list(request):
    clients = paginate(
        request,
        Client.objects.select_related("organization")
        .annotate(
            active_key_count=Count("api_keys", filter=Q(api_keys__revoked_at__isnull=True), distinct=True),
            revoked_key_count=Count("api_keys", filter=Q(api_keys__revoked_at__isnull=False), distinct=True),
            latest_key_used_at=Max("api_keys__last_used_at"),
        )
        .order_by("organization__slug", "slug"),
        per_page=25,
    )
    return render(
        request,
        "mailing/operator/client_list.html",
        {"clients": clients, "pagination_querystring": pagination_querystring(request)},
    )


@staff_member_required
@require_POST
def client_select(request):
    client_id = request.POST.get("client_id")
    if client_id:
        client = get_object_or_404(Client, pk=client_id)
        request.session[ACTIVE_CLIENT_SESSION_KEY] = client.id
        messages.success(request, f"{client.name} is now the active client.")
    else:
        request.session.pop(ACTIVE_CLIENT_SESSION_KEY, None)
        messages.info(request, "Active client cleared.")
    destination = scoped_redirect_url(request)
    try:
        match = resolve(urlsplit(destination).path)
    except Resolver404:
        return redirect("mailing:dashboard")
    landing_pages = {
        "campaign_detail": "campaign_list",
        "campaign_edit": "campaign_list",
        "campaign_create": "campaign_list",
        "template_detail": "template_catalog",
        "transactional_message_detail": "email_activity",
        "client_detail": "dashboard",
        "client_edit": "dashboard",
        "audience_detail": "audience_list",
        "audience_edit": "audience_list",
        "audience_create": "audience_list",
        "tag_detail": "audience_list",
        "tag_edit": "audience_list",
        "tag_create": "audience_list",
        "newsletter_detail": "newsletter_list",
        "newsletter_block_new": "newsletter_list",
        "newsletter_block_edit": "newsletter_list",
    }
    if not client_id:
        return redirect("mailing:dashboard")
    if match.namespace == "mailing" and match.url_name in landing_pages:
        return redirect(f"mailing:{landing_pages[match.url_name]}")
    return redirect(destination)


@staff_member_required
@require_http_methods(["GET", "POST"])
def client_create(request):
    form = ClientForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        client = create_or_update_client(actor=request.user, **form.cleaned_data)
        request.session[ACTIVE_CLIENT_SESSION_KEY] = client.id
        messages.success(request, "Client created.")
        return redirect("mailing:client_detail", client_id=client.id)
    return render(request, "mailing/operator/client_form.html", {"form": form, "mode": "create"})


@staff_member_required
def client_detail(request, client_id):
    client = get_object_or_404(Client.objects.select_related("organization"), pk=client_id)
    raw_api_key_context = None
    session_raw_api_key = request.session.get("operator_raw_api_key")
    if session_raw_api_key and session_raw_api_key.get("client_id") == client.id:
        raw_api_key_context = request.session.pop("operator_raw_api_key")
    key_form = ClientApiKeyForm(client=client)
    api_keys = client_api_keys_for_detail(client)
    client_callbacks = (
        ClientCallback.objects.filter(client=client).select_related("endpoint").order_by("-created_at", "-id")[:10]
    )
    cmp_callbacks = (
        CmpCallback.objects.filter(client=client)
        .select_related("contact", "email_event")
        .order_by("-created_at", "-id")[:10]
    )
    mailchimp_syncs = (
        MailchimpSync.objects.filter(client=client).select_related("contact").order_by("-created_at", "-id")[:10]
    )
    return render(
        request,
        "mailing/operator/client_detail.html",
        {
            "client": client,
            "api_keys": api_keys,
            **client_setup_context(client),
            "active_key_count": sum(1 for api_key in api_keys if api_key.revoked_at is None),
            "revoked_key_count": sum(1 for api_key in api_keys if api_key.revoked_at is not None),
            "key_form": key_form,
            "raw_api_key_context": raw_api_key_context,
            "client_callbacks": client_callbacks,
            "callback_endpoint": CallbackEndpoint.objects.filter(client=client).first(),
            "cmp_callbacks": cmp_callbacks,
            "mailchimp_status": mailchimp_status_payload(client),
            "mailchimp_syncs": mailchimp_syncs,
            "mailchimp_audiences": _mailchimp_tag_mapping_editors(client),
            "audit_rows": latest_audits_for(client),
        },
    )


def _mailchimp_tag_mapping_editors(client):
    """One prefilled `list_key = tag` textarea per audience in the client's org."""
    mappings_by_audience = {}
    for mapping in MailchimpTagMapping.objects.filter(client=client).select_related("audience"):
        mappings_by_audience.setdefault(mapping.audience_id, []).append(mapping)
    editors = []
    for audience in Audience.objects.filter(organization=client.organization).order_by("slug"):
        rows = mappings_by_audience.get(audience.id, [])
        text = "\n".join(
            f"{row.list_key} = {row.tag}" + ("" if row.enabled else "  (disabled)")
            for row in sorted(rows, key=lambda row: (row.list_key, row.tag))
        )
        editors.append({"audience": audience, "mappings_text": text, "count": len(rows)})
    return editors


@staff_member_required
@require_POST
def client_mailchimp_tag_mappings(request, client_id):
    client = get_object_or_404(Client.objects.select_related("organization"), pk=client_id)
    audience = get_object_or_404(Audience, pk=request.POST.get("audience_id"), organization=client.organization)
    mappings = []
    for raw_line in (request.POST.get("mappings") or "").splitlines():
        enabled = "(disabled)" not in raw_line
        line = raw_line.split("(disabled)", 1)[0].strip()
        if not line or "=" not in line:
            continue
        list_key, tag = line.split("=", 1)
        list_key, tag = list_key.strip(), tag.strip()
        if list_key and tag:
            mappings.append({"list_key": list_key, "tag": tag, "enabled": enabled})
    try:
        reconcile_tag_mappings_for_client(audience, {"mappings": mappings}, client)
        messages.success(request, f"Mailchimp tag mappings saved for {audience.slug}.")
    except ApiValidationError as exc:
        messages.error(request, f"Could not save tag mappings: {exc.errors}")
    return redirect("mailing:client_detail", client_id=client.id)


@staff_member_required
@require_http_methods(["GET", "POST"])
def client_edit(request, client_id):
    client = get_object_or_404(Client.objects.select_related("organization"), pk=client_id)
    form = ClientForm(request.POST or None, instance=client)
    if request.method == "POST" and form.is_valid():
        client = create_or_update_client(actor=request.user, client=client, **form.cleaned_data)
        messages.success(request, "Client updated.")
        return redirect("mailing:client_detail", client_id=client.id)
    return render(request, "mailing/operator/client_form.html", {"form": form, "mode": "edit", "client": client})


@staff_member_required
@require_POST
def client_api_key_create(request, client_id):
    client = get_object_or_404(Client, pk=client_id)
    form = ClientApiKeyForm(request.POST, client=client)
    if not form.is_valid():
        return render(
            request,
            "mailing/operator/client_detail.html",
            {
                "client": client,
                "api_keys": client_api_keys_for_detail(client),
                "active_key_count": client.active_api_key_count,
                "revoked_key_count": client.api_keys.filter(revoked_at__isnull=False).count(),
                "key_form": form,
                "raw_api_key_context": None,
                "audit_rows": latest_audits_for(client),
            },
            status=400,
        )
    api_key, raw_key = create_api_key(actor=request.user, client=client, **form.cleaned_data)
    request.session["operator_raw_api_key"] = {
        "raw_key": raw_key,
        "name": api_key.name,
        "prefix": api_key.display_prefix,
        "client_id": client.id,
    }
    messages.success(request, "API key generated. Copy it now; it will not be shown again.")
    return redirect("mailing:client_detail", client_id=client.id)


@staff_member_required
@require_POST
def client_api_key_revoke(request, client_id, key_id):
    client = get_object_or_404(Client, pk=client_id)
    api_key = get_object_or_404(ClientApiKey.objects.select_related("client"), pk=key_id, client=client)
    if revoke_api_key(actor=request.user, api_key=api_key):
        messages.success(request, "API key revoked.")
    else:
        messages.info(request, "API key was already revoked.")
    return redirect("mailing:client_detail", client_id=client.id)


def transparent_gif_response(*, status=200):
    response = HttpResponse(TRANSPARENT_GIF, status=status, content_type="image/gif")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Content-Length"] = str(len(TRANSPARENT_GIF))
    return response


@require_GET
def tracking_open(request, tracking_token):
    ip = client_ip(request)
    country, city = geo_for_request(request, ip)
    recipient = record_open(tracking_token, ip=ip, country=country, city=city)
    if recipient is None:
        return transparent_gif_response(status=404)
    return transparent_gif_response()


@require_GET
def tracking_click(request, tracking_token):
    destination_url = request.GET.get("u", "")
    ip = client_ip(request)
    country, city = geo_for_request(request, ip)
    recipient = record_click(
        tracking_token,
        destination_url,
        request.GET.get("s", ""),
        ip=ip,
        country=country,
        city=city,
    )
    if recipient is None:  # UNRECORDED_CLICK (0) is not None: signed test links redirect
        return JsonResponse({"error": {"code": "invalid_tracking_redirect"}}, status=400)
    return redirect(destination_url)


@csrf_exempt
@require_http_methods(["GET", "POST"])
def public_unsubscribe(request, unsubscribe_token):
    if is_test_unsubscribe_token(unsubscribe_token):
        # Test send: no recipient exists, so nothing is changed.
        if request.method == "POST" and request.POST.get("List-Unsubscribe") == "One-Click":
            return HttpResponse(status=204)
        return render(request, "mailing/unsubscribe.html", context={"test_send": True})
    recipient = get_recipient_by_unsubscribe_token(unsubscribe_token)
    if recipient is None:
        return render(request, "mailing/unsubscribe.html", status=404, context={"invalid": True})

    if request.method == "POST":
        one_click = request.POST.get("List-Unsubscribe") == "One-Click"
        if request.POST.get("action") == "resubscribe" and not one_click:
            recipient = apply_resubscribe(unsubscribe_token)
            return render(request, "mailing/unsubscribe.html", context={"recipient": recipient, "resubscribed": True})
        try:
            recipient, _outcome = apply_unsubscribe(unsubscribe_token)
        except DatabaseError:
            # Neither the write nor the durable hand-off succeeded: say so, never
            # show "unsubscribed" for a request that was not recorded.
            logger.exception("unsubscribe_failed reason=sync_and_deferred_write_failed")
            if one_click:
                return HttpResponse(status=503, headers={"Retry-After": "60"})
            return render(request, "mailing/unsubscribe.html", status=503, context={"unavailable": True})
        if one_click:
            return HttpResponse(status=204)
        return render(request, "mailing/unsubscribe.html", context={"recipient": recipient, "confirmed": True})

    return render(request, "mailing/unsubscribe.html", context={"recipient": recipient})


def authenticate_api_request(request):
    # Set only by the authenticated admin API wrapper, never from HTTP input.
    if getattr(request, "_admin_api_client", None) is not None:
        return request._admin_api_client, None
    auth_result = authenticate_bearer_token(request.headers.get("Authorization"))
    if auth_result.is_authenticated:
        request._transactional_monitor_client_id = auth_result.client.pk
        return auth_result.client, None

    message = "Authentication credentials were not accepted."
    if _bearer_is_operator_key(request.headers.get("Authorization")):
        # Operator (admin) keys are not client keys; the same client-scoped
        # endpoints are mounted under the admin API with an explicit client.
        suffix = request.path[len("/api"):] if request.path.startswith("/api/") else request.path
        message = (
            "This endpoint takes a client API key. Operator keys must call it through the admin API: "
            f"/api/admin/clients/<client_id>{suffix}"
        )
    return None, JsonResponse(
        {
            "error": {
                "code": auth_result.error,
                "message": message,
            }
        },
        status=auth_result.status_code,
    )


OPERATOR_KEY_PREFIX = "relay_admin_"


def _bearer_is_operator_key(header):
    scheme, _, token = (header or "").partition(" ")
    return scheme.lower() == "bearer" and token.strip().startswith(OPERATOR_KEY_PREFIX)


def json_request_body(request, *, max_bytes=None):
    try:
        body = request.body if max_bytes is None else request.read(max_bytes + 1)
        if max_bytes is not None and len(body) > max_bytes:
            raise ApiValidationError({"body": "too_large"}, status_code=413)
        if not body:
            return {}
        parsed = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ApiValidationError({"body": "invalid_json"}) from exc

    if not isinstance(parsed, dict):
        raise ApiValidationError({"body": "must_be_object"})
    return parsed


def validation_error_response(exc):
    error_payload = {
        "code": "validation_error",
        "fields": exc.errors,
    }
    if exc.message:
        error_payload["message"] = exc.message
    response = JsonResponse({"error": error_payload}, status=exc.status_code)
    # Missing templates/versions are expected integration outcomes with the
    # HTTP contract unchanged, but each one is a lost client email: mark the
    # response so the monitor counts it in errors and as its own alert class.
    response._transactional_monitor_expected_template_missing = (
        exc.status_code == 404
        and exc.errors in ({"template_key": "not_found"}, {"template_version": "not_found"})
    )
    return response


def method_not_allowed_response(allowed_methods):
    return JsonResponse(
        {
            "error": {
                "code": "method_not_allowed",
                "allowed_methods": allowed_methods,
            }
        },
        status=405,
    )


def api_request_data(request):
    if request.body:
        return json_request_body(request)
    return request.GET


@csrf_exempt
def api_contacts(request):
    if request.method not in {"GET", "POST"}:
        return method_not_allowed_response(["GET", "POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        if request.method == "GET":
            payload = export_contacts_for_client(request.GET, client)
        else:
            payload = upsert_contact_for_client(json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


def api_contacts_csv(request):
    if request.method != "GET":
        return method_not_allowed_response(["GET"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        full = parse_query_bool(request.GET.get("full", "false"), "full")
        if full:
            csv_body = stream_contacts_csv_for_client(request.GET, client)
        else:
            csv_body = export_contacts_csv_for_client(request.GET, client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    response_class = StreamingHttpResponse if full else HttpResponse
    response = response_class(csv_body, content_type="text/csv; charset=utf-8")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Disposition"] = 'attachment; filename="contacts.csv"'
    return response


@csrf_exempt
def api_contact_imports(request):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = bulk_import_contacts_for_client(json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_contact_imports_csv(request):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        data = request.POST.copy()
        data.setdefault("dry_run", "false")
        if "file" in request.FILES:
            csv_body = request.FILES["file"].read().decode("utf-8-sig")
        else:
            payload = json_request_body(request) if request.content_type.startswith("application/json") else {}
            data.update(payload)
            csv_body = payload.get("csv", "")
        if not csv_body:
            raise ApiValidationError({"csv": "required"})
        payload = csv_import_contacts_for_client(csv_body, data, client)
    except UnicodeDecodeError:
        return validation_error_response(ApiValidationError({"csv": "must_be_utf8"}))
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


def api_contact_status(request):
    if request.method != "GET":
        return method_not_allowed_response(["GET"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = get_contact_status_for_client(request.GET, client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_contact_erase(request):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = erase_contact_for_client(json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_subscribe(request):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = subscribe_for_client(json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_unsubscribe(request):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = unsubscribe_for_client(json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_request_verification(request):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = request_category_verification_for_client(json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)
    except TransactionalSendRejected as exc:
        return JsonResponse(exc.payload, status=exc.status_code)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_confirm(request):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = confirm_category_verification_for_client(json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


def _public_subscribe_response(request, payload, status):
    if status == 204:
        response = HttpResponse(status=204)
    else:
        response = JsonResponse(payload, status=status)
    origin = request.headers.get("Origin", "")
    if origin and origin in settings.RELAY_PUBLIC_SUBSCRIBE_ORIGINS:
        response["Access-Control-Allow-Origin"] = origin
        response["Vary"] = "Origin"
        response["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        response["Access-Control-Allow-Headers"] = "Content-Type, Accept"
        response["Access-Control-Max-Age"] = "600"
    return response


PUBLIC_SUBSCRIBE_HONEYPOT_FIELD = "company"


def _public_client_ip(request):
    forwarded = [part.strip() for part in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",") if part.strip()]
    hops = settings.RELAY_PUBLIC_SUBSCRIBE_TRUSTED_PROXY_HOPS
    if hops > 0 and len(forwarded) >= hops:
        return forwarded[-hops]
    # Fewer hops than configured: use the first entry rather than a shared proxy address.
    return forwarded[0] if forwarded else request.META.get("REMOTE_ADDR", "")


def _public_subscribe_consent(request, body):
    page = body.get("page")
    return {
        "consent_ip": _public_client_ip(request),
        "origin": request.headers.get("Origin", "")[:200],
        "user_agent": request.headers.get("User-Agent", "")[:300],
        "page": page[:300] if isinstance(page, str) else "",
    }


@csrf_exempt
def api_public_subscribe(request, list_key):
    """Start signup for one configured public list. No API key.

    Double opt-in lists send a confirmation link. ``optin=single`` lists
    subscribe at once and send the list's welcome template. A filled honeypot
    field gets a normal-looking success with no side effects. Failures are
    logged and, once the client is known, counted by the transactional monitor
    so 5xx and error floods page like any other client API.
    """
    if request.method == "OPTIONS":
        return _public_subscribe_response(request, {}, 204)
    if request.method != "POST":
        return _public_subscribe_response(
            request,
            {"error": {"code": "method_not_allowed", "allowed_methods": ["POST"]}},
            405,
        )
    try:
        spec = public_list(list_key)
        request._transactional_monitor_client_id = load_public_client(spec).id
        body = json_request_body(request)
        if body.get(PUBLIC_SUBSCRIBE_HONEYPOT_FIELD):
            logger.info("relay_public_subscribe_honeypot list=%s", list_key)
            return _public_subscribe_response(request, {"status": "subscribed"}, 200)
        email = body.get("email")
        if not isinstance(email, str):
            raise ApiValidationError({"email": "required"})
        payload = request_public_signup(spec, email, _public_subscribe_consent(request, body))
    except ApiValidationError as exc:
        if exc.status_code >= 500 or exc.status_code == 404:
            logger.error("relay_public_subscribe_failed list=%s status=%s fields=%s", list_key, exc.status_code, exc.errors)
        return _public_subscribe_response(
            request,
            {"error": {"code": "validation_error", "fields": exc.errors}},
            exc.status_code,
        )
    except Exception:
        logger.exception("relay_public_subscribe_failed list=%s", list_key)
        return _public_subscribe_response(request, {"error": {"code": "internal_error"}}, 500)
    return _public_subscribe_response(request, payload, 200)


@csrf_exempt
def api_public_confirm(request, list_key):
    """Finish double opt-in for one configured public list. No API key."""
    if request.method == "OPTIONS":
        return _public_subscribe_response(request, {}, 204)
    if request.method != "POST":
        return _public_subscribe_response(
            request,
            {"error": {"code": "method_not_allowed", "allowed_methods": ["POST"]}},
            405,
        )
    try:
        spec = public_list(list_key)
        body = json_request_body(request)
        token = body.get("token")
        if not isinstance(token, str) or not token.strip():
            raise ApiValidationError({"token": "required"})
        payload = confirm_public_verification(spec, token.strip())
    except ApiValidationError as exc:
        return _public_subscribe_response(
            request,
            {"error": {"code": "validation_error", "fields": exc.errors}},
            exc.status_code,
        )
    return _public_subscribe_response(request, payload, 200)


@csrf_exempt
def api_contact_preferences(request):
    if request.method not in {"GET", "PUT"}:
        return method_not_allowed_response(["GET", "PUT"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        if request.method == "GET":
            payload = get_contact_preferences_for_client(request.GET, client)
        else:
            payload = update_contact_preferences_for_client(json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


CONTACT_PREFERENCE_BATCH_REQUESTS_PER_MINUTE = 20


@csrf_exempt
def api_contact_preferences_batch(request):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    # Cap the batch amplification per client in each web worker. The existing
    # edge limits still apply across workers.
    minute, seconds = divmod(int(timezone.now().timestamp()), 60)
    rate_key = f"contact-preferences-batch:{client.pk}:{minute}"
    cache.add(rate_key, 0, timeout=120)
    try:
        count = cache.incr(rate_key)
    except ValueError:
        # A concurrent cache eviction removed this window's counter.
        count = CONTACT_PREFERENCE_BATCH_REQUESTS_PER_MINUTE + 1
    if count > CONTACT_PREFERENCE_BATCH_REQUESTS_PER_MINUTE:
        return JsonResponse(
            {"error": {"code": "rate_limited"}},
            status=429,
            headers={"Retry-After": str(60 - seconds)},
        )

    try:
        body = json_request_body(request, max_bytes=CONTACT_PREFERENCE_BATCH_MAX_BODY)
        payload = get_contact_preferences_batch_for_client(body, client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, headers={"Cache-Control": "no-store"})


@csrf_exempt
def api_contact_tags(request, contact_id):
    if request.method != "PUT":
        return method_not_allowed_response(["PUT"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = replace_contact_tags_for_client(contact_id, json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_contact_tag(request, contact_id, tag_slug):
    if request.method not in {"POST", "DELETE"}:
        return method_not_allowed_response(["POST", "DELETE"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        data = api_request_data(request)
        if request.method == "POST":
            payload = add_contact_tag_for_client(contact_id, tag_slug, data, client)
        else:
            payload = remove_contact_tag_for_client(contact_id, tag_slug, data, client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_contact_verification(request, contact_id):
    if request.method != "PATCH":
        return method_not_allowed_response(["PATCH"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = update_contact_verification_for_client(contact_id, json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_contact_validation(request, contact_id):
    if request.method != "PATCH":
        return method_not_allowed_response(["PATCH"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = update_contact_validation_for_client(contact_id, json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_contact_suppression(request, contact_id):
    if request.method != "PATCH":
        return method_not_allowed_response(["PATCH"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = update_contact_suppression_for_client(contact_id, json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


def api_contact_history(request, contact_id):
    if request.method != "GET":
        return method_not_allowed_response(["GET"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = get_contact_history_for_client(contact_id, request.GET, client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


def api_transactional_message_status(request, message_id):
    if request.method != "GET":
        return method_not_allowed_response(["GET"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = get_transactional_message_status_for_client(
            message_id,
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


def api_transactional_messages_reconcile(request):
    if request.method != "GET":
        return method_not_allowed_response(["GET"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = get_transactional_messages_since_for_client(request.GET.get("since"), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_recipient_list(request, list_key):
    if request.method not in {"GET", "PUT"}:
        return method_not_allowed_response(["GET", "PUT"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        if request.method == "GET":
            payload = get_recipient_list_for_client(list_key, request.GET, client)
        else:
            payload = upsert_recipient_list_for_client(list_key, json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_recipient_list_member(request, list_key, source_object_key):
    if request.method not in {"DELETE", "PUT"}:
        return method_not_allowed_response(["DELETE", "PUT"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        if request.method == "PUT":
            payload = upsert_recipient_list_member_for_client(
                list_key,
                source_object_key,
                json_request_body(request),
                client,
            )
        else:
            payload = remove_recipient_list_member_for_client(
                list_key,
                source_object_key,
                json_request_body(request),
                client,
            )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_recipient_list_members(request, list_key):
    if request.method != "GET":
        return method_not_allowed_response(["GET"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = get_recipient_list_members_for_client(
            list_key,
            request.GET,
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_recipient_list_bulk_upsert(request, list_key):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = bulk_upsert_recipient_list_members_for_client(list_key, json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_recipient_list_bulk_remove(request, list_key):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = bulk_remove_recipient_list_members_for_client(list_key, json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_recipient_list_reconcile(request, list_key):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = reconcile_recipient_list_for_client(list_key, json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_recipient_list_imports(request, list_key):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = create_recipient_list_import_job_for_client(list_key, json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=202 if payload.get("created") else 200)


@csrf_exempt
def api_recipient_list_import(request, list_key, job_id):
    if request.method != "GET":
        return method_not_allowed_response(["GET"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = get_recipient_list_import_job_for_client(list_key, job_id, request.GET, client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_recipient_list_transactional_send(request, list_key):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = send_transactional_email_to_recipient_list_for_client(
            list_key,
            json_request_body(request),
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=202)


@csrf_exempt
def api_tag_welcome_send(request):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = send_tag_welcome_for_client(
            json_request_body(request),
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=202)


@csrf_exempt
def api_transient_recipient_list_transactional_send(request):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = send_transactional_email_to_transient_recipient_list_for_client(
            json_request_body(request),
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=202)


def api_transient_batch(request, idempotency_key):
    if request.method != "GET":
        return method_not_allowed_response(["GET"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = transient_batch_readback_for_client(idempotency_key, client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_transient_batch_cancel(request, idempotency_key):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = cancel_transient_batch_for_client(idempotency_key, client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_transactional_template(request, template_key):
    if request.method not in {"GET", "PUT"}:
        return method_not_allowed_response(["GET", "PUT"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        if request.method == "GET":
            payload = get_transactional_template_for_client(template_key, client)
        else:
            payload = upsert_transactional_template_for_client(
                template_key,
                json_request_body(request),
                client,
            )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_transactional_templates(request):
    if request.method != "GET":
        return method_not_allowed_response(["GET"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    payload = list_transactional_templates_for_client(client)
    return JsonResponse(payload, status=200)


@csrf_exempt
@require_POST
def api_transactional_template_publish(request, template_key):
    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = publish_transactional_template_for_client(template_key, client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=201)


@csrf_exempt
def api_transactional_template_versions(request, template_key):
    if request.method != "GET":
        return method_not_allowed_response(["GET"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = get_transactional_template_versions_for_client(template_key, client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
@require_POST
def api_transactional_template_preview(request, template_key):
    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = preview_transactional_template_for_client(
            template_key,
            json_request_body(request),
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
@require_POST
def api_transactional_template_test_send(request, template_key):
    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = test_send_transactional_template_for_client(
            template_key,
            json_request_body(request),
            client,
            operator=getattr(request, "_admin_api_client", None) is not None,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)
    except TransactionalSendRejected as exc:
        return JsonResponse(exc.payload, status=exc.status_code)

    return JsonResponse(payload, status=202)


@csrf_exempt
@require_POST
def api_transactional_send(request):
    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = send_transactional_email_for_client(json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)
    except TransactionalSendRejected as exc:
        return JsonResponse(exc.payload, status=exc.status_code)

    return JsonResponse(payload, status=202)


@csrf_exempt
def api_email_layouts(request):
    from mailing.services.email_layouts import list_layouts_for_client, upsert_layout_for_client  # noqa: PLC0415

    if request.method not in {"GET", "PUT"}:
        return method_not_allowed_response(["GET", "PUT"])
    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response
    try:
        if request.method == "GET":
            payload = list_layouts_for_client(client)
        else:
            payload = upsert_layout_for_client(client, json_request_body(request))
    except ApiValidationError as exc:
        return validation_error_response(exc)
    return JsonResponse(payload, status=200)


@csrf_exempt
def api_email_layout_detail(request):
    from mailing.services.email_layouts import get_layout_for_client_api  # noqa: PLC0415

    if request.method != "GET":
        return method_not_allowed_response(["GET"])
    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response
    try:
        payload = get_layout_for_client_api(client, request.GET.get("sender_id", ""))
    except ApiValidationError as exc:
        return validation_error_response(exc)
    return JsonResponse(payload, status=200)


@csrf_exempt
def api_campaigns(request):
    if request.method != "GET":
        return method_not_allowed_response(["GET"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = list_campaigns_for_client(request.GET, client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_campaign(request, external_key):
    if request.method not in {"GET", "PUT"}:
        return method_not_allowed_response(["GET", "PUT"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        if request.method == "GET":
            payload = get_campaign_for_client(
                external_key,
                request.GET,
                client,
            )
            status = 200
        else:
            payload = upsert_campaign_for_client(
                external_key,
                json_request_body(request),
                client,
            )
            status = 201 if payload.get("created") else 200
    except ApiValidationError as exc:
        response = validation_error_response(exc)
        # Clients check GET /api/campaigns/<external_key> before PUT to detect
        # existing drafts/schedules; a missing key on read is not a failed send.
        if (
            request.method == "GET"
            and exc.status_code == 404
            and exc.errors == {"external_key": "not_found"}
        ):
            response._transactional_monitor_expected_lookup_miss = True
        return response

    return JsonResponse(payload, status=status)


@csrf_exempt
def api_campaign_links(request, external_key):
    if request.method != "GET":
        return method_not_allowed_response(["GET"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    campaign = Campaign.objects.filter(client=client, external_key=external_key).first()
    if campaign is None:
        return validation_error_response(ApiValidationError({"external_key": "not_found"}, status_code=404))
    return JsonResponse(campaign_link_click_payload(campaign))


@csrf_exempt
def api_campaign_queue(request, external_key):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = queue_campaign_for_client(
            external_key,
            json_request_body(request),
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_campaign_submit(request, external_key):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = submit_campaign_for_client(
            external_key,
            json_request_body(request),
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    status_code = 201 if payload.get("created") else 200
    return JsonResponse(payload, status=status_code)


@csrf_exempt
def api_campaign_cancel(request, external_key):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = cancel_campaign_for_client(
            external_key,
            json_request_body(request),
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_campaign_pause(request, external_key):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = pause_campaign_for_client(
            external_key,
            json_request_body(request),
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_campaign_resume(request, external_key):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = resume_campaign_for_client(
            external_key,
            json_request_body(request),
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_campaign_stop(request, external_key):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = stop_campaign_for_client(
            external_key,
            json_request_body(request),
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_campaign_preview(request, external_key):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = preview_campaign_for_client(
            external_key,
            json_request_body(request),
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_campaign_test_send(request, external_key):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = test_send_campaign_for_client(
            external_key,
            json_request_body(request),
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_campaign_recount(request, external_key):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = recount_campaign_for_client(
            external_key,
            json_request_body(request),
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_campaign_recipients(request, external_key):
    if request.method != "GET":
        return method_not_allowed_response(["GET"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = campaign_recipients_for_client(
            external_key,
            request.GET,
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_campaign_recipient_retry(request, external_key, recipient_id):
    if request.method != "POST":
        return method_not_allowed_response(["POST"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = retry_campaign_recipient_for_client(
            external_key,
            recipient_id,
            json_request_body(request),
            client,
        )
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=202)


@csrf_exempt
def api_client_senders(request):
    if request.method not in {"GET", "PUT"}:
        return method_not_allowed_response(["GET", "PUT"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        if request.method == "GET":
            payload = get_client_sender_policy_for_client(client)
        else:
            payload = update_client_sender_policy_for_client(json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_client_mailchimp(request):
    # Set-only: a client can write its Mailchimp key/audience/enabled state but
    # the stored key is never returned.
    if request.method != "PUT":
        return method_not_allowed_response(["PUT"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        payload = update_mailchimp_config_for_client(json_request_body(request), client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
def api_client_mailchimp_tag_mappings(request):
    if request.method != "PUT":
        return method_not_allowed_response(["PUT"])

    client, error_response = authenticate_api_request(request)
    if error_response:
        return error_response

    try:
        data = json_request_body(request)
        scope = validate_contact_scope(data, client, require_email=False, require_client=False)
        payload = reconcile_tag_mappings_for_client(scope.audience, data, client)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(payload, status=200)


@csrf_exempt
@require_POST
def ses_webhook(request):
    # Verify + insert only (processing runs on the provider-events worker), and
    # capped per process so a webhook burst can never take every web thread.
    if not _ses_webhook_slots.acquire(blocking=False):
        return JsonResponse(
            {"error": {"code": "webhook_busy", "message": "Retry later."}},
            status=503,
            headers={"Retry-After": "5", "X-Relay-503-Reason": "webhook_busy"},
        )
    try:
        return _ses_webhook(request)
    finally:
        _ses_webhook_slots.release()


class _UnboundedSlots:
    def acquire(self, blocking=True):
        return True

    def release(self):
        pass


_ses_webhook_slots = (
    threading.BoundedSemaphore(settings.RELAY_SES_WEBHOOK_MAX_CONCURRENCY)
    if settings.RELAY_SES_WEBHOOK_MAX_CONCURRENCY
    else _UnboundedSlots()
)


def _ses_webhook(request):
    try:
        # F4: Content-Length gate runs before Django buffers the body.
        check_sns_body_size(request)
        payload = json_request_body(request)
        result = ingest_sns_webhook(payload)
    except SnsSignatureError as exc:
        return JsonResponse({"error": {"code": "invalid_sns_signature", "message": str(exc)}}, status=exc.status_code)
    except SesWebhookError as exc:
        return JsonResponse({"error": {"code": "invalid_sns_message", "message": str(exc)}}, status=exc.status_code)
    except ApiValidationError as exc:
        return validation_error_response(exc)

    return JsonResponse(
        {
            "status": "ok",
            "type": result.message_type,
            "enqueued": result.enqueued,
            "confirmed": result.confirmed,
        },
        status=200,
    )


@staff_member_required
def inbound_message_raw(request, message_id):
    from mailing.aws import s3_client  # noqa: PLC0415

    message = get_object_or_404(InboundMessage, pk=message_id)
    raw = s3_client().get_object(Bucket=message.raw_bucket, Key=message.raw_key)["Body"].read()
    response = HttpResponse(raw, content_type="message/rfc822")
    response["Content-Disposition"] = f'attachment; filename="message-{message.pk}.eml"'
    response["Cache-Control"] = "no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _dmarc_pass_q(prefix=""):
    return Q(**{f"{prefix}dkim": "pass"}) | Q(**{f"{prefix}spf": "pass"})


@staff_member_required
def dmarc_report_list(request):
    from mailing.models import DmarcReport  # noqa: PLC0415

    domain_filter = request.GET.get("domain", "").strip().lower()[:255]
    org_filter = request.GET.get("org", "").strip()[:255]
    date_from = request.GET.get("from", "").strip()[:10]
    date_to = request.GET.get("to", "").strip()[:10]

    queryset = DmarcReport.objects.select_related("attachment__archive__domain")
    if domain_filter:
        queryset = queryset.filter(attachment__archive__domain__name=domain_filter)
    if org_filter:
        queryset = queryset.filter(reporter_org__icontains=org_filter)
    parsed_from = parsed_to = None
    for raw, op in ((date_from, "gte"), (date_to, "lte")):
        if not raw:
            continue
        try:
            value = timezone.datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            value = None
        if value is None:
            continue
        if op == "gte":
            parsed_from = raw
            queryset = queryset.filter(date_begin__gte=value)
        else:
            parsed_to = raw
            queryset = queryset.filter(date_begin__lt=value + timedelta(days=1))
    queryset = queryset.annotate(
        record_count=Count("records"),
        message_total=Sum("records__count"),
        dkim_pass=Count("records", filter=Q(records__dkim="pass")),
        spf_pass=Count("records", filter=Q(records__spf="pass")),
        dmarc_pass_records=Count("records", filter=_dmarc_pass_q("records__")),
        dmarc_pass_messages=Sum("records__count", filter=_dmarc_pass_q("records__")),
    ).order_by("-date_end", "-id")
    page = paginate(request, queryset, per_page=25)

    from mailing.models import DmarcArchive  # noqa: PLC0415

    domains = sorted(DmarcArchive.objects.select_related("domain").values_list("domain__name", flat=True).distinct())
    orgs = sorted(DmarcReport.objects.exclude(reporter_org="").values_list("reporter_org", flat=True).distinct()[:100])
    return render(
        request,
        "mailing/operator/dmarc_list.html",
        {
            "page": page,
            "domain_filter": domain_filter,
            "org_filter": org_filter,
            "date_from": parsed_from or "",
            "date_to": parsed_to or "",
            "domains": domains,
            "orgs": orgs,
            "pagination_querystring": pagination_querystring(request),
        },
    )


@staff_member_required
def dmarc_report_detail(request, report_id):
    from mailing.models import DmarcReport  # noqa: PLC0415

    report = get_object_or_404(
        DmarcReport.objects.select_related("attachment__archive__domain", "attachment__archive"), pk=report_id
    )
    records = list(report.records.order_by("-count", "source_ip"))
    for record in records:
        record.dmarc_pass = record.dkim == "pass" or record.spf == "pass"
        identifiers = record.identifiers or {}
        record.header_from = identifiers.get("header_from", "")
        auth = record.auth_results or {}
        dkim_results = auth.get("dkim") or []
        spf_results = auth.get("spf") or []
        record.dkim_detail = dkim_results[0] if dkim_results else {}
        record.spf_detail = spf_results[0] if spf_results else {}
    total = sum(r.count for r in records)
    passed = sum(r.count for r in records if r.dmarc_pass)
    return render(
        request,
        "mailing/operator/dmarc_detail.html",
        {
            "report": report,
            "records": records,
            "domain": report.attachment.archive.domain,
            "archive": report.attachment.archive,
            "attachment": report.attachment,
            "total_messages": total,
            "passed_messages": passed,
        },
    )


@staff_member_required
def dmarc_report_xml(request, report_id):
    from mailing.models import DmarcReport  # noqa: PLC0415
    from mailing.services.dmarc import xml_documents  # noqa: PLC0415

    report = get_object_or_404(DmarcReport.objects.select_related("attachment"), pk=report_id)
    attachment = report.attachment
    payload = bytes(attachment.payload)
    members = list(xml_documents(payload, attachment.filename))
    chosen = None
    for member, xml in members:
        if member == report.member_name:
            chosen = xml
            break
    if chosen is None and len(members) == 1:
        chosen = members[0][1]
    if chosen is None:
        raise Http404("Report XML not found in stored attachment.")
    response = HttpResponse(chosen, content_type="application/xml")
    response["Content-Disposition"] = f'attachment; filename="dmarc-report-{report.pk}.xml"'
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@staff_member_required
def dmarc_report_attachment(request, report_id, attachment_id):
    from mailing.models import DmarcAttachment  # noqa: PLC0415

    attachment = get_object_or_404(DmarcAttachment, pk=attachment_id, reports__pk=report_id)
    response = HttpResponse(bytes(attachment.payload), content_type="application/octet-stream")
    response["Content-Disposition"] = f'attachment; filename="dmarc-attachment-{attachment.pk}.bin"'
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@staff_member_required
def dmarc_summary(request):
    from django.db.models.functions import TruncDate  # noqa: PLC0415

    from mailing.models import DmarcRecord, DmarcReport  # noqa: PLC0415

    domain_filter = request.GET.get("domain", "").strip().lower()[:255]
    days = request.GET.get("days", "30").strip()
    if days not in {"7", "30", "90", "365"}:
        days = "30"
    since = timezone.now() - timedelta(days=int(days))

    reports = DmarcReport.objects.select_related("attachment__archive__domain").filter(date_begin__gte=since)
    if domain_filter:
        reports = reports.filter(attachment__archive__domain__name=domain_filter)
    report_ids = list(reports.values_list("pk", flat=True))
    record_qs = DmarcRecord.objects.filter(report_id__in=report_ids)

    by_domain = list(
        record_qs.values("report__attachment__archive__domain__name")
        .annotate(
            records=Count("pk"),
            messages=Sum("count"),
            dmarc_pass=Sum("count", filter=_dmarc_pass_q()),
            spf_fail=Count("pk", filter=~Q(spf="pass")),
            dkim_fail=Count("pk", filter=~Q(dkim="pass")),
        )
        .order_by("-messages")
    )
    for row in by_domain:
        messages = row["messages"] or 0
        row["pass_pct"] = round(100.0 * (row["dmarc_pass"] or 0) / messages, 1) if messages else 0.0

    bucket = TruncDate("report__date_begin")
    over_time = list(
        record_qs.annotate(day=bucket)
        .values("day")
        .annotate(
            messages=Sum("count"),
            dmarc_pass=Sum("count", filter=_dmarc_pass_q()),
            spf_fail=Count("pk", filter=~Q(spf="pass")),
            dkim_fail=Count("pk", filter=~Q(dkim="pass")),
        )
        .order_by("day")
    )
    for row in over_time:
        messages = row["messages"] or 0
        row["pass_pct"] = round(100.0 * (row["dmarc_pass"] or 0) / messages, 1) if messages else 0.0

    failing_ips = list(
        record_qs.exclude(_dmarc_pass_q())
        .values("source_ip")
        .annotate(
            messages=Sum("count"),
            orgs=Count("report__reporter_org", distinct=True),
        )
        .order_by("-messages")[:20]
    )
    failing_orgs = list(
        record_qs.exclude(_dmarc_pass_q())
        .values("report__reporter_org")
        .annotate(
            messages=Sum("count"),
            ips=Count("source_ip", distinct=True),
        )
        .order_by("-messages")[:20]
    )

    from mailing.models import DmarcArchive  # noqa: PLC0415

    domains = sorted(DmarcArchive.objects.select_related("domain").values_list("domain__name", flat=True).distinct())
    return render(
        request,
        "mailing/operator/dmarc_summary.html",
        {
            "domain_filter": domain_filter,
            "days": days,
            "domains": domains,
            "by_domain": by_domain,
            "over_time": over_time,
            "failing_ips": failing_ips,
            "failing_orgs": failing_orgs,
            "report_count": len(report_ids),
        },
    )
