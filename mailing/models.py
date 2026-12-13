from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils.text import slugify


class TimeStampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class Organization(models.Model):
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=120, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "organizations"
        ordering = ["slug"]

    def __str__(self):
        return self.name


class Audience(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="audiences")
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=120)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "audiences"
        ordering = ["organization__slug", "slug"]
        constraints = [
            models.UniqueConstraint(fields=["organization", "slug"], name="unique_audience_slug_per_organization"),
        ]

    def __str__(self):
        return f"{self.name} ({self.organization.slug})"


class Client(TimeStampedModel):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="clients")
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=120)
    default_from_email = models.EmailField(max_length=320, blank=True)
    allowed_from_emails = models.JSONField(default=list, blank=True)
    default_sender_id = models.SlugField(max_length=80, blank=True)
    sender_emails = models.JSONField(default=list, blank=True)
    cmp_webhook_url = models.URLField(max_length=2048, blank=True)
    cmp_webhook_token = models.CharField(max_length=255, blank=True)
    relay_webhook_signing_secret = models.CharField(max_length=255, blank=True)
    relay_webhook_allowed_origins = models.JSONField(default=list, blank=True)
    mailchimp_api_key = models.CharField(max_length=255, blank=True)
    mailchimp_list_id = models.CharField(max_length=64, blank=True)
    mailchimp_enabled = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "clients"
        ordering = ["organization__slug", "slug"]
        constraints = [
            models.UniqueConstraint(fields=["organization", "slug"], name="unique_client_slug_per_organization"),
        ]
        indexes = [
            models.Index(fields=["is_active"], name="clients_is_active_idx"),
        ]

    def __str__(self):
        return f"{self.name} ({self.organization.slug})"

    @property
    def active_api_key_count(self):
        return self.api_keys.filter(revoked_at__isnull=True).count()


class ClientApiKey(TimeStampedModel):
    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name="api_keys")
    name = models.CharField(max_length=120)
    key_hash = models.CharField(max_length=255)
    # Fast HMAC-SHA256 verifier (hex digest) for high-entropy API keys.
    # PBKDF2 `key_hash` stays as the legacy fallback (transfer files, rollback);
    # empty means "not upgraded yet" and the first successful PBKDF2 check
    # populates it (intake e5cd1579: PBKDF2 cost ~240 ms per API request).
    key_fast_hash = models.CharField(max_length=128, blank=True, default="")
    public_id = models.CharField(max_length=32, unique=True)
    notes = models.TextField(blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "client_api_keys"
        ordering = ["client__organization__slug", "client__slug", "revoked_at", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["client", "name"],
                condition=models.Q(revoked_at__isnull=True),
                name="unique_active_api_key_name_per_client",
            ),
        ]
        indexes = [
            models.Index(fields=["public_id"], name="client_api_keys_public_id_idx"),
            models.Index(fields=["client", "revoked_at"], name="client_keys_state_idx"),
        ]

    @property
    def is_active(self):
        return self.revoked_at is None

    @property
    def display_prefix(self):
        return f"relay_{self.public_id}"

    def __str__(self):
        return f"{self.client.slug} / {self.name}"


class AdminApiKey(TimeStampedModel):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="relay_admin_api_keys")
    name = models.CharField(max_length=120)
    public_id = models.CharField(max_length=32, unique=True)
    key_hash = models.CharField(max_length=255)
    # Fast HMAC-SHA256 verifier, same scheme as ClientApiKey.key_fast_hash.
    key_fast_hash = models.CharField(max_length=128, blank=True, default="")
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "admin_api_keys"
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "name"], condition=Q(revoked_at__isnull=True), name="unique_active_admin_key_name"
            ),
        ]

    @property
    def display_prefix(self):
        return f"relay_admin_{self.public_id}"


class EmailValidationStatus(models.TextChoices):
    UNKNOWN = "unknown", "Unknown"
    VALID = "valid", "Valid"
    INVALID_SYNTAX = "invalid_syntax", "Invalid syntax"
    NO_MX = "no_mx", "No MX"
    DISPOSABLE = "disposable", "Disposable"
    RISKY = "risky", "Risky"
    MANUALLY_INVALID = "manually_invalid", "Manually invalid"
    EXTERNALLY_VALIDATED = "externally_validated", "Externally validated"


class Contact(TimeStampedModel):
    email = models.EmailField(max_length=320)
    normalized_email = models.EmailField(max_length=320, unique=True)
    verified_at = models.DateTimeField(null=True, blank=True, db_index=True)
    email_validation_status = models.CharField(
        max_length=30,
        choices=EmailValidationStatus.choices,
        default=EmailValidationStatus.UNKNOWN,
        db_index=True,
    )
    email_validation_reason = models.CharField(max_length=255, blank=True)
    email_validated_at = models.DateTimeField(null=True, blank=True, db_index=True)
    global_unsubscribed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    hard_bounced_at = models.DateTimeField(null=True, blank=True)
    complained_at = models.DateTimeField(null=True, blank=True)
    tags = models.ManyToManyField("Tag", through="ContactTag", related_name="contacts")

    class Meta:
        db_table = "contacts"
        ordering = ["normalized_email"]
        indexes = [
            models.Index(fields=["hard_bounced_at"], name="contacts_hard_bounced_idx"),
            models.Index(fields=["complained_at"], name="contacts_complained_idx"),
        ]

    def __str__(self):
        return self.email

    def save(self, *args, **kwargs):
        if self.email:
            self.email = self.email.strip()
            self.normalized_email = self.email.casefold()
        super().save(*args, **kwargs)


class SubscriptionStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    SUBSCRIBED = "subscribed", "Subscribed"
    UNSUBSCRIBED = "unsubscribed", "Unsubscribed"


class Subscription(TimeStampedModel):
    contact = models.ForeignKey(Contact, on_delete=models.CASCADE, related_name="subscriptions")
    audience = models.ForeignKey(Audience, on_delete=models.CASCADE, related_name="subscriptions")
    client = models.ForeignKey(Client, on_delete=models.CASCADE, null=True, blank=True, related_name="subscriptions")
    status = models.CharField(
        max_length=20,
        choices=SubscriptionStatus.choices,
        default=SubscriptionStatus.PENDING,
    )
    verified_at = models.DateTimeField(null=True, blank=True)
    unsubscribed_at = models.DateTimeField(null=True, blank=True)
    unsubscribe_reason = models.CharField(max_length=255, blank=True)

    class Meta:
        db_table = "subscriptions"
        ordering = ["audience__slug", "client__slug", "contact__normalized_email"]
        constraints = [
            models.UniqueConstraint(fields=["contact", "audience", "client"], name="unique_subscription_scope"),
            models.UniqueConstraint(
                fields=["contact", "audience"],
                condition=models.Q(client__isnull=True),
                name="unique_audience_only_subscription_scope",
            ),
        ]
        indexes = [
            models.Index(fields=["audience", "client", "status"], name="subs_aud_cli_status_idx"),
            models.Index(fields=["contact", "updated_at"], name="subs_contact_updated_idx"),
        ]

    def __str__(self):
        client_slug = self.client.slug if self.client_id else "audience"
        return f"{self.contact.normalized_email}: {self.audience.slug}/{client_slug} {self.status}"


class CategoryPreference(TimeStampedModel):
    contact = models.ForeignKey(Contact, on_delete=models.CASCADE, related_name="category_preferences")
    audience = models.ForeignKey(Audience, on_delete=models.CASCADE, related_name="category_preferences")
    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name="category_preferences")
    tag = models.SlugField(max_length=80)
    label = models.CharField(max_length=120, blank=True)
    enabled = models.BooleanField(default=True)
    updated_reason = models.CharField(max_length=255, blank=True)

    class Meta:
        db_table = "category_preferences"
        ordering = ["client__slug", "audience__slug", "contact__normalized_email", "tag"]
        constraints = [
            models.UniqueConstraint(
                fields=["contact", "audience", "client", "tag"],
                name="unique_category_preference_scope",
            ),
        ]
        indexes = [
            models.Index(fields=["client", "audience", "tag", "enabled"], name="cat_pref_scope_tag_enabled_idx"),
            models.Index(fields=["contact", "client", "audience"], name="cat_pref_contact_scope_idx"),
        ]

    def __str__(self):
        state = "enabled" if self.enabled else "disabled"
        return f"{self.contact.normalized_email}: {self.client.slug}/{self.audience.slug}/{self.tag} {state}"


class Tag(models.Model):
    audience = models.ForeignKey(Audience, on_delete=models.CASCADE, related_name="tags")
    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=120, blank=True)

    class Meta:
        db_table = "tags"
        ordering = ["audience__slug", "slug"]
        constraints = [
            models.UniqueConstraint(fields=["audience", "slug"], name="unique_tag_slug_per_audience"),
        ]

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.audience.slug})"


class ContactTag(models.Model):
    contact = models.ForeignKey(Contact, on_delete=models.CASCADE, related_name="contact_tags")
    tag = models.ForeignKey(Tag, on_delete=models.CASCADE, related_name="contact_tags")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "contact_tags"
        ordering = ["tag__audience__slug", "tag__slug", "contact__normalized_email"]
        constraints = [
            models.UniqueConstraint(fields=["contact", "tag"], name="unique_contact_tag"),
        ]
        indexes = [
            models.Index(fields=["tag", "contact"], name="contact_tags_tag_contact_idx"),
        ]

    def __str__(self):
        return f"{self.contact.normalized_email}: {self.tag.slug}"


class ContactSourceMetadata(TimeStampedModel):
    contact = models.ForeignKey(Contact, on_delete=models.CASCADE, related_name="source_metadata")
    audience = models.ForeignKey(Audience, on_delete=models.CASCADE, related_name="contact_source_metadata")
    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name="contact_source_metadata")
    source = models.CharField(max_length=80)
    external_id = models.CharField(max_length=255, blank=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "contact_source_metadata"
        ordering = ["source", "contact__normalized_email"]
        constraints = [
            models.UniqueConstraint(
                fields=["contact", "audience", "client", "source"],
                name="unique_contact_source_metadata_scope",
            ),
        ]
        indexes = [
            models.Index(fields=["source", "external_id"], name="contact_src_ext_idx"),
            models.Index(fields=["audience", "client", "source"], name="contact_src_scope_idx"),
        ]

    def __str__(self):
        return f"{self.contact.normalized_email}: {self.source}"


class RecipientListType(models.TextChoices):
    REGISTRANTS = "registrants", "Registrants"
    HOMEWORK_SUBMITTERS = "homework_submitters", "Homework submitters"
    PROJECT_SUBMITTERS = "project_submitters", "Project submitters"
    CUSTOM = "custom", "Custom"


class RecipientList(TimeStampedModel):
    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name="recipient_lists")
    audience = models.ForeignKey(Audience, on_delete=models.CASCADE, related_name="recipient_lists")
    key = models.CharField(max_length=255)
    type = models.CharField(
        max_length=40,
        choices=RecipientListType.choices,
        default=RecipientListType.CUSTOM,
    )
    name = models.CharField(max_length=255)
    metadata = models.JSONField(default=dict, blank=True)
    member_count = models.PositiveIntegerField(default=0)
    active_member_count = models.PositiveIntegerField(default=0)
    last_reconciled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "recipient_lists"
        ordering = ["client__slug", "audience__slug", "key"]
        constraints = [
            models.UniqueConstraint(fields=["client", "audience", "key"], name="unique_recipient_list_scope_key"),
        ]
        indexes = [
            models.Index(fields=["client", "audience", "type"], name="recip_list_scope_type_idx"),
        ]

    def __str__(self):
        return f"{self.client.slug}/{self.audience.slug}/{self.key}"


class RecipientListMember(TimeStampedModel):
    recipient_list = models.ForeignKey(RecipientList, on_delete=models.CASCADE, related_name="members")
    contact = models.ForeignKey(Contact, on_delete=models.CASCADE, related_name="recipient_list_members")
    email = models.EmailField(max_length=320)
    source_object_key = models.CharField(max_length=255)
    metadata = models.JSONField(default=dict, blank=True)
    active = models.BooleanField(default=True, db_index=True)
    removed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "recipient_list_members"
        ordering = ["recipient_list_id", "source_object_key"]
        constraints = [
            models.UniqueConstraint(fields=["recipient_list", "contact"], name="unique_recipient_list_contact"),
            models.UniqueConstraint(
                fields=["recipient_list", "source_object_key"],
                name="unique_recipient_list_source_object",
            ),
        ]
        indexes = [
            models.Index(fields=["recipient_list", "active"], name="recip_list_member_active_idx"),
        ]

    def __str__(self):
        return f"{self.recipient_list.key}: {self.source_object_key}"


class RecipientListImportJobStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    PROCESSING = "processing", "Processing"
    SUCCEEDED = "succeeded", "Succeeded"
    FAILED = "failed", "Failed"


class RecipientListImportJob(TimeStampedModel):
    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name="recipient_list_import_jobs")
    audience = models.ForeignKey(Audience, on_delete=models.CASCADE, related_name="recipient_list_import_jobs")
    recipient_list = models.ForeignKey(
        RecipientList,
        on_delete=models.SET_NULL,
        related_name="import_jobs",
        null=True,
        blank=True,
    )
    list_key = models.CharField(max_length=255)
    source_url = models.URLField(max_length=2048)
    idempotency_key = models.CharField(max_length=255, blank=True)
    status = models.CharField(
        max_length=20,
        choices=RecipientListImportJobStatus.choices,
        default=RecipientListImportJobStatus.PENDING,
        db_index=True,
    )
    list_defaults = models.JSONField(default=dict, blank=True)
    remove_absent = models.BooleanField(default=False)
    row_count = models.PositiveIntegerField(default=0)
    created_count = models.PositiveIntegerField(default=0)
    updated_count = models.PositiveIntegerField(default=0)
    removed_count = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)
    failed_rows = models.JSONField(default=list, blank=True)
    content_sha256 = models.CharField(max_length=64, blank=True)
    error = models.TextField(blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "recipient_list_import_jobs"
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["client", "idempotency_key"],
                condition=~models.Q(idempotency_key=""),
                name="unique_recipient_list_import_job_idempotency",
            ),
        ]
        indexes = [
            models.Index(fields=["client", "audience", "status"], name="recip_import_scope_status_idx"),
            models.Index(fields=["list_key", "created_at"], name="recip_import_list_created_idx"),
        ]

    def __str__(self):
        return f"{self.client.slug}/{self.audience.slug}/{self.list_key} import {self.status}"


class CampaignStatus(models.TextChoices):
    DRAFT = "draft", "Draft"
    SCHEDULED = "scheduled", "Scheduled"
    QUEUED = "queued", "Queued"
    SNAPSHOTTING = "snapshotting", "Snapshotting"
    SENDING = "sending", "Sending"
    SENT = "sent", "Sent"
    CANCELLED = "cancelled", "Cancelled"
    FAILED = "failed", "Failed"


def normalize_tag_filter(value):
    return sorted({slugify(str(tag).strip()) for tag in (value or []) if str(tag).strip()})


def normalize_category_tag(value):
    if not isinstance(value, str) or not value.strip():
        return ""
    return slugify(value.strip())


class Campaign(TimeStampedModel):
    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="campaigns")
    audience = models.ForeignKey(Audience, on_delete=models.PROTECT, related_name="campaigns")
    external_key = models.CharField(max_length=180, blank=True, db_index=True)
    subject = models.CharField(max_length=255)
    preview_text = models.CharField(max_length=255, blank=True)
    html_body = models.TextField(blank=True)
    text_body = models.TextField(blank=True)
    template_key = models.CharField(max_length=120, blank=True)
    template_version = models.PositiveIntegerField(null=True, blank=True)
    context = models.JSONField(default=dict, blank=True)
    sender_id = models.CharField(max_length=80, blank=True)
    # Sender-owned unsubscribe endpoint (https, contains "{token}"). Empty means Relay's own
    # /unsubscribe/<token> page; set, it drives the body link and List-Unsubscribe headers.
    unsubscribe_url_template = models.CharField(max_length=500, blank=True)
    allow_unverified = models.BooleanField(default=False)
    status = models.CharField(
        max_length=20,
        choices=CampaignStatus.choices,
        default=CampaignStatus.DRAFT,
    )
    scheduled_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    category_tag = models.SlugField(max_length=80, blank=True)
    recipient_list_key = models.CharField(max_length=255, blank=True)
    include_tags = models.JSONField(default=list, blank=True)
    exclude_tags = models.JSONField(default=list, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    recipient_count = models.PositiveIntegerField(default=0)
    sent_count = models.PositiveIntegerField(default=0)
    skipped_count = models.PositiveIntegerField(default=0)
    # Lock-free halt flag for pause / resume / stop of a SENDING campaign.
    # Set and cleared by a plain UPDATE (never SELECT ... FOR UPDATE) so the
    # operator action never waits behind the senders' FOR SHARE row locks.
    # send_halt_reason is "" (running), "paused" (halted, resumable) or
    # "stopped" (halted permanently; the campaign is CANCELLED).
    send_halted_at = models.DateTimeField(null=True, blank=True)
    send_halt_reason = models.CharField(max_length=20, blank=True, default="")
    delivered_count = models.PositiveIntegerField(default=0)
    unique_open_count = models.PositiveIntegerField(default=0)
    open_count = models.PositiveIntegerField(default=0)
    unique_click_count = models.PositiveIntegerField(default=0)
    click_count = models.PositiveIntegerField(default=0)
    unsubscribe_count = models.PositiveIntegerField(default=0)
    bounce_count = models.PositiveIntegerField(default=0)
    complaint_count = models.PositiveIntegerField(default=0)
    # Campaign consolidation (mailing.services.campaign_consolidation): a source
    # campaign whose recipients and events were moved into ``merged_into``. The
    # row is kept (never deleted) with ``merge_snapshot`` holding its pre-merge
    # counters/status so the merge can be rolled back exactly.
    merged_into = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="merged_sources"
    )
    merge_snapshot = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "campaigns"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["client", "audience", "status"], name="campaign_client_aud_status_idx"),
            models.Index(fields=["scheduled_at"], name="campaign_scheduled_at_idx"),
            models.Index(fields=["client", "status", "updated_at"], name="campaign_cli_status_upd_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["client", "external_key"],
                condition=~Q(external_key=""),
                name="unique_campaign_external_key_per_client",
            ),
        ]

    def save(self, *args, **kwargs):
        self.category_tag = normalize_category_tag(self.category_tag)
        self.include_tags = normalize_tag_filter(self.include_tags)
        self.exclude_tags = normalize_tag_filter(self.exclude_tags)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.subject


class CampaignDispatch(TimeStampedModel):
    """Durable dispatch intent for a due scheduled campaign."""
    campaign = models.OneToOneField(Campaign, on_delete=models.CASCADE, related_name="scheduled_dispatch")
    payloads = models.JSONField(default=list)
    correlation_id = models.UUIDField()
    enqueued_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)

    class Meta:
        db_table = "campaign_dispatches"
        indexes = [models.Index(fields=["enqueued_at"], name="campaign_dispatch_pending_idx")]


class CampaignDispatchBatch(models.Model):
    """One batch task created from a dispatch intent; unique per campaign + batch index.

    Written in the same transaction as the task row, so a re-run of the
    dispatcher can never create the same batch twice.
    """
    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name="dispatch_batches")
    batch_index = models.PositiveIntegerField()
    task_id = models.UUIDField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "campaign_dispatch_batches"
        constraints = [
            models.UniqueConstraint(fields=["campaign", "batch_index"], name="campaign_dispatch_batch_unique"),
        ]


class TaskHeartbeat(models.Model):
    """Last liveness signal of a RUNNING task; the row is removed when the task ends."""
    task_id = models.UUIDField(primary_key=True)
    worker_id = models.CharField(max_length=200, blank=True)
    beat_at = models.DateTimeField()

    class Meta:
        db_table = "task_heartbeats"


class CampaignTaskAlert(models.Model):
    """Loud, durable warning on a campaign (stale batch task, recovery outcome).

    Kept off the Campaign row on purpose: updating it would queue behind the
    senders' row locks.
    """
    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name="task_alerts")
    task_id = models.UUIDField(unique=True)
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "campaign_task_alerts"
        ordering = ["-created_at"]


class SendFingerprintState(models.TextChoices):
    # A sender holds the right to send this content to this address; SES outcome not yet recorded.
    RESERVED = "reserved", "Reserved"
    SENT = "sent", "Sent"
    # SES definitely did not send (throttled, rejected, cancelled, bounced): the slot is free again.
    RELEASED = "released", "Released"


class SendFingerprint(models.Model):
    """One row per (client, address, rendered-content hash): the cross-sender duplicate guard.

    Every campaign and transactional send reserves its row atomically (unique index +
    ``INSERT .. ON CONFLICT DO NOTHING``) before the SES call; the loser is skipped as
    ``duplicate_blocked``. No bodies, subjects or tokens are stored, only the hash.
    """
    client = models.ForeignKey("Client", on_delete=models.CASCADE, related_name="send_fingerprints")
    email = models.CharField(max_length=320)
    content_hash = models.CharField(max_length=64)
    state = models.CharField(max_length=10, choices=SendFingerprintState.choices, default=SendFingerprintState.RESERVED)
    # Who holds/held the slot: exactly one of these is set, so a redelivered retry of the
    # same message is recognised as the owner rather than as a duplicate.
    campaign_recipient_id = models.BigIntegerField(null=True, blank=True)
    transactional_message_id = models.BigIntegerField(null=True, blank=True)
    reserved_at = models.DateTimeField()
    sent_at = models.DateTimeField(null=True, blank=True)
    override_id = models.BigIntegerField(null=True, blank=True)

    class Meta:
        db_table = "send_fingerprints"
        constraints = [
            models.UniqueConstraint(fields=["client", "email", "content_hash"], name="unique_send_fingerprint"),
        ]
        indexes = [
            models.Index(fields=["reserved_at"], name="send_fp_reserved_at_idx"),
            models.Index(fields=["campaign_recipient_id"], name="send_fp_camp_recipient_idx"),
            models.Index(fields=["transactional_message_id"], name="send_fp_tx_message_idx"),
        ]


class SendDedupeOverride(models.Model):
    """Audited, narrow permission to re-send content the guard would block.

    Scope is a campaign (every recipient of it) or one address + content hash. Rows are
    never deleted; ``uses`` counts how many sends relied on it.
    """
    client = models.ForeignKey("Client", on_delete=models.CASCADE, related_name="send_dedupe_overrides")
    campaign = models.ForeignKey("Campaign", null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    email = models.CharField(max_length=320, blank=True)
    content_hash = models.CharField(max_length=64, blank=True)
    reason = models.TextField()
    created_by = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    uses = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "send_dedupe_overrides"
        indexes = [models.Index(fields=["client", "expires_at"], name="send_override_client_exp_idx")]


class CampaignRecipientStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    # Claimed by a sender; the SES call is in flight or its outcome is not yet recorded.
    SENDING = "sending", "Sending"
    SENT = "sent", "Sent"
    SKIPPED = "skipped", "Skipped"
    FAILED = "failed", "Failed"
    # The SES call's outcome is ambiguous (timeout after send, connection reset, crash,
    # expired lease). Never auto-resent; reconciled from SES events or resent by an operator.
    UNKNOWN = "unknown", "Unknown"
    BOUNCED = "bounced", "Bounced"
    COMPLAINED = "complained", "Complained"
    UNSUBSCRIBED = "unsubscribed", "Unsubscribed"


class CampaignRecipientSkipReason(models.TextChoices):
    UNVERIFIED = "unverified", "Unverified"
    INVALID_EMAIL = "invalid_email", "Invalid email"
    GLOBAL_UNSUBSCRIBE = "global_unsubscribe", "Global unsubscribe"
    CLIENT_UNSUBSCRIBE = "client_unsubscribe", "Client unsubscribe"
    AUDIENCE_UNSUBSCRIBE = "audience_unsubscribe", "Audience unsubscribe"
    HARD_BOUNCE = "hard_bounce", "Hard bounce"
    COMPLAINT = "complaint", "Complaint"
    DUPLICATE = "duplicate", "Duplicate"
    SUPPRESSED = "suppressed", "Suppressed"
    # Same rendered content already sent (or in flight) to this address for this client.
    DUPLICATE_BLOCKED = "duplicate_blocked", "Duplicate blocked"


class CampaignRecipient(TimeStampedModel):
    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name="recipients")
    contact = models.ForeignKey(Contact, on_delete=models.PROTECT, related_name="campaign_recipients")
    email = models.EmailField(max_length=320)
    context = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=20,
        choices=CampaignRecipientStatus.choices,
        default=CampaignRecipientStatus.PENDING,
    )
    skip_reason = models.CharField(
        max_length=30,
        choices=CampaignRecipientSkipReason.choices,
        blank=True,
    )
    tracking_token_hash = models.CharField(max_length=255, unique=True, null=True, blank=True)
    unsubscribe_token_hash = models.CharField(max_length=255, unique=True, null=True, blank=True)
    ses_message_id = models.CharField(max_length=255, blank=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    first_opened_at = models.DateTimeField(null=True, blank=True, db_index=True)
    first_clicked_at = models.DateTimeField(null=True, blank=True, db_index=True)
    open_count = models.PositiveIntegerField(default=0)
    click_count = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    claim_owner = models.CharField(max_length=64, blank=True)
    # Original campaign of a recipient moved by a campaign consolidation; used by rollback.
    merged_from_campaign_id = models.BigIntegerField(null=True, blank=True)

    class Meta:
        db_table = "campaign_recipients"
        ordering = ["campaign_id", "contact__normalized_email"]
        constraints = [
            models.UniqueConstraint(fields=["campaign", "contact"], name="unique_campaign_recipient_contact"),
        ]
        indexes = [
            models.Index(fields=["campaign", "status"], name="campaign_recip_status_idx"),
            models.Index(fields=["campaign", "email", "id"], name="camp_recip_camp_email_id_idx"),
            models.Index(fields=["campaign", "status", "contact"], name="camp_recip_camp_st_cnt_idx"),
            models.Index(fields=["campaign", "skip_reason", "contact"], name="camp_recip_camp_skip_cnt_idx"),
            models.Index(fields=["contact", "sent_at"], name="camp_recip_contact_sent_idx"),
            models.Index(fields=["contact", "created_at"], name="camp_recip_contact_created_idx"),
            models.Index(fields=["campaign", "sent_at"], name="camp_recip_sent_idx"),
            models.Index(
                fields=["claimed_at"],
                name="camp_recip_claimed_idx",
                condition=models.Q(status__in=["sending", "unknown"]),
            ),
        ]

    def __str__(self):
        return f"{self.campaign_id}: {self.email} ({self.status})"


class EmailTemplate(TimeStampedModel):
    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="email_templates")
    key = models.SlugField(max_length=120)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    subject = models.CharField(max_length=255)
    html_body = models.TextField(blank=True)
    text_body = models.TextField(blank=True)
    markdown_body = models.TextField(blank=True)
    markdown_layout_context = models.BooleanField(default=False)
    category = models.CharField(max_length=80, blank=True)
    required_context = models.JSONField(default=list, blank=True)
    example_context = models.JSONField(default=dict, blank=True)
    default_sender_id = models.CharField(max_length=80, blank=True)
    is_transactional = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    # Duplicate-send guard: identical rendered content to one address inside this many seconds
    # is blocked. NULL uses RELAY_DEDUPE_TRANSACTIONAL_WINDOW_SECONDS; 0 turns the guard off
    # for this template (OTP / password-reset style mail that legitimately repeats).
    dedupe_window_seconds = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        db_table = "email_templates"
        ordering = ["client__slug", "key"]
        constraints = [
            models.UniqueConstraint(fields=["client", "key"], name="unique_email_template_client_key"),
        ]
        indexes = [
            models.Index(fields=["client", "is_transactional"], name="email_tpl_client_tx_idx"),
            models.Index(fields=["client", "is_transactional", "is_active"], name="email_tpl_tx_active_idx"),
        ]

    def __str__(self):
        return f"{self.key} ({self.client.slug})"


class EmailTemplateVersion(TimeStampedModel):
    """Immutable published snapshot of one email template draft.

    Rows are write-once: ``publish`` always creates a new version number and
    ``save``/``delete`` refuse to touch an existing row.
    """

    template = models.ForeignKey(EmailTemplate, on_delete=models.PROTECT, related_name="versions")
    version = models.PositiveIntegerField()
    subject = models.CharField(max_length=255)
    html_body = models.TextField(blank=True)
    text_body = models.TextField(blank=True)
    markdown_body = models.TextField(blank=True)
    markdown_layout_context = models.BooleanField(default=False)
    required_context = models.JSONField(default=list, blank=True)
    category = models.CharField(max_length=80, blank=True)

    class Meta:
        db_table = "email_template_versions"
        ordering = ["template_id", "-version"]
        constraints = [
            models.UniqueConstraint(fields=["template", "version"], name="unique_email_template_version"),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValueError("email template versions are immutable")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("email template versions are immutable")

    def __str__(self):
        return f"{self.template.key} v{self.version} ({self.template.client.slug})"


class EmailLayout(TimeStampedModel):
    """Per-client (per-site) email layout: own header/footer/HTML shell.

    Each client/site owns its layout template; markdown templates render
    inside their own client's layout. ``sender_id`` empty means the client
    default; a non-empty ``sender_id`` overrides the default for that
    sender. The shell is a full Django template receiving ``subject``,
    ``body_html``, ``footer_note``, ``brand_name``, ``brand_website_url``
    and ``brand_logo_url``. There is deliberately no shared Relay-branded
    shell and no generic default: a client without a layout fails loudly
    with ``MissingEmailLayout`` instead of rendering.
    """

    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="email_layouts")
    sender_id = models.SlugField(max_length=80, blank=True, default="")
    brand_name = models.CharField(max_length=120)
    logo_url = models.URLField(max_length=2048, blank=True, default="")
    website_url = models.URLField(max_length=2048, blank=True, default="")
    layout_html = models.TextField()

    class Meta:
        db_table = "email_layouts"
        ordering = ["client__organization__slug", "client__slug", "sender_id"]
        constraints = [
            models.UniqueConstraint(fields=["client", "sender_id"], name="unique_email_layout_client_sender"),
        ]
        indexes = [
            models.Index(fields=["client", "sender_id"], name="email_layout_client_sender_idx"),
        ]

    def __str__(self):
        scope = self.sender_id or "default"
        return f"{self.client.slug}/{scope} ({self.brand_name})"


class TransactionalMessageStatus(models.TextChoices):
    QUEUED = "queued", "Queued"
    SENDING = "sending", "Sending"
    SENT = "sent", "Sent"
    FAILED = "failed", "Failed"
    SKIPPED = "skipped", "Skipped"
    BOUNCED = "bounced", "Bounced"
    COMPLAINED = "complained", "Complained"
    # Identical rendered content was already sent to this address inside the dedupe window.
    DUPLICATE_BLOCKED = "duplicate_blocked", "Duplicate blocked"


class TransactionalCampaign(TimeStampedModel):
    """One idempotent recipient-list send, delivered by transactional workers."""

    client = models.ForeignKey(Client, on_delete=models.PROTECT)
    recipient_list = models.ForeignKey(RecipientList, on_delete=models.PROTECT)
    template_key = models.CharField(max_length=120)
    idempotency_key = models.CharField(max_length=255)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["client", "idempotency_key"], name="unique_tx_campaign_client_key"),
        ]


class TransactionalMessage(TimeStampedModel):
    inbound_source = models.ForeignKey("InboundMessage", on_delete=models.PROTECT, null=True, blank=True)
    campaign = models.ForeignKey(TransactionalCampaign, null=True, blank=True, on_delete=models.PROTECT, related_name="messages")
    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="transactional_messages")
    contact = models.ForeignKey(Contact, on_delete=models.PROTECT, related_name="transactional_messages")
    email = models.EmailField(max_length=320)
    from_email_id = models.CharField(max_length=80, blank=True)
    from_email = models.EmailField(max_length=320, blank=True)
    template = models.ForeignKey(EmailTemplate, on_delete=models.PROTECT, related_name="transactional_messages")
    template_key = models.CharField(max_length=120)
    template_version = models.PositiveIntegerField(null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=TransactionalMessageStatus.choices,
        default=TransactionalMessageStatus.QUEUED,
    )
    idempotency_key = models.CharField(max_length=255, blank=True)
    subject = models.CharField(max_length=255)
    html_body = models.TextField(blank=True)
    text_body = models.TextField(blank=True)
    context = models.JSONField(default=dict, blank=True)
    ses_message_id = models.CharField(max_length=255, blank=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    first_opened_at = models.DateTimeField(null=True, blank=True)
    first_clicked_at = models.DateTimeField(null=True, blank=True)
    open_count = models.PositiveIntegerField(default=0)
    click_count = models.PositiveIntegerField(default=0)
    metadata = models.JSONField(default=dict, blank=True)
    last_error = models.TextField(blank=True)

    class Meta:
        db_table = "transactional_messages"
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["client", "idempotency_key"],
                condition=~models.Q(idempotency_key=""),
                name="unique_transactional_client_idempotency",
            ),
        ]
        indexes = [
            models.Index(fields=["contact", "created_at"], name="tx_msg_contact_created_idx"),
            models.Index(fields=["status", "created_at", "id"], name="tx_msg_status_created_id_idx"),
            models.Index(fields=["client", "status", "created_at"], name="tx_msg_cli_status_created_idx"),
            models.Index(fields=["client", "created_at"], name="tx_msg_client_created_idx"),
        ]

    def __str__(self):
        return f"{self.email} {self.template_key} ({self.status})"


class EmailEventType(models.TextChoices):
    QUEUED = "queued", "Queued"
    SKIPPED = "skipped", "Skipped"
    SENT = "sent", "Sent"
    DELIVERED = "delivered", "Delivered"
    OPEN = "open", "Open"
    CLICK = "click", "Click"
    SUBSCRIBE = "subscribe", "Subscribe"
    UNSUBSCRIBE = "unsubscribe", "Unsubscribe"
    BOUNCE = "bounce", "Bounce"
    COMPLAINT = "complaint", "Complaint"
    FAILED = "failed", "Failed"
    DUPLICATE_BLOCKED = "duplicate_blocked", "Duplicate blocked"


class EmailEvent(models.Model):
    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, null=True, blank=True, related_name="events")
    campaign_recipient = models.ForeignKey(
        CampaignRecipient,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="events",
    )
    transactional_message = models.ForeignKey(
        TransactionalMessage,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="events",
    )
    contact = models.ForeignKey(Contact, on_delete=models.PROTECT, null=True, blank=True, related_name="email_events")
    client = models.ForeignKey(Client, on_delete=models.PROTECT, null=True, blank=True, related_name="email_events")
    audience = models.ForeignKey(Audience, on_delete=models.PROTECT, null=True, blank=True, related_name="email_events")
    event_type = models.CharField(max_length=20, choices=EmailEventType.choices)
    provider_event_id = models.CharField(max_length=255, blank=True)
    url = models.URLField(max_length=2048, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    country = models.CharField(max_length=2, null=True, blank=True)
    city = models.CharField(max_length=128, null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Original campaign of an event moved by a campaign consolidation; used by rollback.
    merged_from_campaign_id = models.BigIntegerField(null=True, blank=True)

    class Meta:
        db_table = "email_events"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["contact", "created_at"], name="email_evt_contact_created_idx"),
            models.Index(fields=["contact", "client", "created_at"], name="email_evt_cnt_cli_created_idx"),
            models.Index(fields=["campaign", "created_at", "id"], name="email_evt_camp_created_id_idx"),
            models.Index(fields=["campaign", "event_type", "created_at"], name="email_events_campaign_type_idx"),
            models.Index(fields=["campaign_recipient", "event_type"], name="email_evt_recipient_type_idx"),
            models.Index(fields=["client", "created_at"], name="email_evt_client_created_idx"),
            models.Index(fields=["client", "event_type", "created_at"], name="email_evt_cli_type_created_idx"),
            models.Index(fields=["event_type", "created_at"], name="email_evt_type_created_idx"),
            models.Index(fields=["audience", "client", "created_at"], name="email_evt_aud_cli_created_idx"),
            models.Index(fields=["audience", "event_type", "created_at"], name="email_evt_aud_type_created_idx"),
            models.Index(fields=["provider_event_id"], name="email_events_provider_evt_idx"),
            models.Index(fields=["created_at", "id"], name="email_evt_created_id_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["provider_event_id"],
                condition=~models.Q(provider_event_id=""),
                name="unique_nonempty_provider_event_id",
            ),
        ]

    def __str__(self):
        return f"{self.event_type} at {self.created_at}"


class ContactMonthlyEngagement(models.Model):
    """Per-contact per-month open/click counts rolled up from raw email_events.

    Written by the scheduler-owned daily rollup (one GROUP BY per complete day),
    never by request paths. The archive only deletes rolled-up days, so these
    rows plus ContactEngagementSummary keep list-health and engagement filters
    working after old raw events move to S3 Parquet. Counts exclude erased
    (contact-less) rows.
    """

    contact = models.ForeignKey(Contact, on_delete=models.CASCADE, related_name="monthly_engagement")
    audience = models.ForeignKey(Audience, on_delete=models.CASCADE, related_name="monthly_engagement")
    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name="monthly_engagement")
    year_month = models.CharField(max_length=7, help_text="YYYY-MM of the event day (UTC).")
    opens = models.PositiveIntegerField(default=0)
    clicks = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "contact_monthly_engagement"
        constraints = [
            models.UniqueConstraint(
                fields=["contact", "audience", "client", "year_month"],
                name="unique_contact_scope_month",
            ),
        ]
        indexes = [
            models.Index(fields=["audience", "client", "year_month"], name="contact_month_scope_ym_idx"),
        ]

    def __str__(self):
        return f"{self.contact_id} {self.year_month}: {self.opens} opens, {self.clicks} clicks"


class ContactEngagementSummary(models.Model):
    """Exact per-contact first/last engagement instants, maintained incrementally.

    Updated by the daily rollup (min/max merge over each newly rolled day), so
    deleting rolled-up raw events never loses these instants. Bounce/complaint/
    unsubscribe instants keep contact diagnostics working for archived history.
    """

    contact = models.OneToOneField(
        Contact, on_delete=models.CASCADE, primary_key=True, related_name="engagement_summary"
    )
    first_open_at = models.DateTimeField(null=True, blank=True)
    last_open_at = models.DateTimeField(null=True, blank=True)
    first_click_at = models.DateTimeField(null=True, blank=True)
    last_click_at = models.DateTimeField(null=True, blank=True)
    last_bounce_at = models.DateTimeField(null=True, blank=True)
    last_complaint_at = models.DateTimeField(null=True, blank=True)
    last_unsubscribe_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "contact_engagement_summary"

    def __str__(self):
        return f"engagement summary for contact {self.contact_id}"


class CampaignLinkStat(models.Model):
    """Per-campaign per-link click totals surviving the raw-event archive.

    Totals are exact (accumulated from complete rolled-up days). Unique
    clickers is a documented approximation: day-uniques summed across days,
    so a contact clicking the same link on two different days counts twice.
    For single-send newsletters that cross-day repeat is negligible, and
    recent (unarchived) campaigns are always computed exactly from live
    events; the view unions both and prefers live rows when no summary exists.
    """

    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name="link_stats")
    url = models.URLField(max_length=2048)
    total_clicks = models.PositiveIntegerField(default=0)
    unique_clickers = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "campaign_link_stats"
        constraints = [
            models.UniqueConstraint(fields=["campaign", "url"], name="unique_campaign_link_stat"),
        ]

    def __str__(self):
        return f"{self.campaign_id} {self.url}: {self.total_clicks} clicks"


class EngagementRollupDay(models.Model):
    """Ledger of event days fully rolled into the engagement summaries.

    The archive may only delete days present here: presence means every event
    of that UTC day is folded into ContactMonthlyEngagement (and the other
    summaries), so deleting the raw rows loses nothing the summaries need.
    """

    day = models.DateField(primary_key=True, help_text="UTC event date already rolled up.")
    rolled_up_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "engagement_rollup_days"

    def __str__(self):
        return f"rolled up {self.day}"


class CallbackEndpoint(TimeStampedModel):
    """Tenant-scoped callback destination and signing secret.

    One endpoint per client. The signing secret is a dedicated callback
    credential, separate from every client API key, and is write-only once
    provisioned: it is never serialized by any API or operator view. Rotation
    keeps the previous secret for a bounded verification overlap so a receiver
    can verify either secret while the switch propagates.
    """

    client = models.OneToOneField(Client, on_delete=models.CASCADE, related_name="callback_endpoint")
    url = models.URLField(max_length=2048)
    signing_secret = models.CharField(max_length=255)
    previous_signing_secret = models.CharField(max_length=255, blank=True)
    secret_rotated_at = models.DateTimeField(null=True, blank=True)
    contract_version = models.PositiveIntegerField(default=1)
    enabled = models.BooleanField(default=True)
    disabled_at = models.DateTimeField(null=True, blank=True)
    disabled_reason = models.CharField(max_length=255, blank=True)

    class Meta:
        db_table = "callback_endpoints"
        ordering = ["client__organization__slug", "client__slug"]

    def rotate_secret(self, new_secret, *, rotated_at):
        self.previous_signing_secret = self.signing_secret
        self.signing_secret = new_secret
        self.secret_rotated_at = rotated_at
        self.save(update_fields=["previous_signing_secret", "signing_secret", "secret_rotated_at", "updated_at"])

    def disable(self, reason, *, disabled_at):
        self.enabled = False
        self.disabled_at = disabled_at
        self.disabled_reason = reason[:255]
        self.save(update_fields=["enabled", "disabled_at", "disabled_reason", "updated_at"])

    def enable(self):
        self.enabled = True
        self.disabled_at = None
        self.disabled_reason = ""
        self.save(update_fields=["enabled", "disabled_at", "disabled_reason", "updated_at"])

    def __str__(self):
        state = "enabled" if self.enabled else "disabled"
        return f"{self.client.slug} callback endpoint ({state})"


class ClientCallbackStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    DELIVERED = "delivered", "Delivered"
    FAILED = "failed", "Failed"


class ClientCallback(TimeStampedModel):
    """Outbox row for one tenant-scoped, versioned, redacted callback event.

    Created in the same transaction as the transport transition it announces
    and dispatched only after that transaction commits. The exact canonical
    body and its hash are persisted, so every attempt signs and sends the same
    logical event. Rows carry no recipient, body, context, credential, or raw
    provider data: redaction is enforced at creation, not at delivery.
    """

    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="client_callbacks")
    endpoint = models.ForeignKey(CallbackEndpoint, on_delete=models.PROTECT, related_name="callbacks")
    email_event = models.ForeignKey(
        EmailEvent,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="client_callbacks",
    )
    transactional_message = models.ForeignKey(
        TransactionalMessage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="client_callbacks",
    )
    campaign_recipient = models.ForeignKey(
        CampaignRecipient,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="client_callbacks",
    )
    event_id = models.UUIDField(unique=True, editable=False)
    event_type = models.CharField(max_length=80)
    contract_version = models.PositiveIntegerField(default=1)
    client_reference = models.CharField(max_length=255, blank=True)
    message_kind = models.CharField(max_length=20, blank=True)
    message_ref = models.CharField(max_length=64, blank=True)
    template_key = models.CharField(max_length=120, blank=True)
    sequence = models.PositiveIntegerField(default=0)
    payload = models.JSONField(default=dict)
    body = models.TextField()
    body_hash = models.CharField(max_length=64)
    status = models.CharField(
        max_length=20,
        choices=ClientCallbackStatus.choices,
        default=ClientCallbackStatus.PENDING,
    )
    attempt_count = models.PositiveIntegerField(default=0)
    max_attempts = models.PositiveIntegerField(default=8)
    next_attempt_at = models.DateTimeField(db_index=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    response_status_class = models.CharField(max_length=8, blank=True)
    last_error_code = models.CharField(max_length=64, blank=True)
    last_error = models.CharField(max_length=500, blank=True)

    class Meta:
        db_table = "client_callbacks"
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["client", "event_id"], name="unique_client_callback_event"),
        ]
        indexes = [
            models.Index(fields=["status", "next_attempt_at"], name="client_cb_status_next_idx"),
            models.Index(fields=["client", "status", "created_at"], name="client_cb_cli_status_idx"),
            models.Index(
                fields=["client", "message_kind", "message_ref", "sequence"],
                name="client_cb_msg_seq_idx",
            ),
        ]

    def __str__(self):
        return f"{self.event_type} {self.event_id} ({self.status})"


class CmpCallbackStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    DELIVERED = "delivered", "Delivered"
    FAILED = "failed", "Failed"


class CmpCallback(TimeStampedModel):
    email_event = models.OneToOneField(
        EmailEvent,
        on_delete=models.CASCADE,
        related_name="cmp_callback",
    )
    contact = models.ForeignKey(
        Contact,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cmp_callbacks",
    )
    client = models.ForeignKey(
        Client,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cmp_callbacks",
    )
    audience = models.ForeignKey(
        Audience,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cmp_callbacks",
    )
    event_id = models.CharField(max_length=120, unique=True)
    event_type = models.CharField(max_length=80)
    callback_url = models.URLField(max_length=2048)
    payload = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=20,
        choices=CmpCallbackStatus.choices,
        default=CmpCallbackStatus.PENDING,
    )
    attempt_count = models.PositiveIntegerField(default=0)
    max_attempts = models.PositiveIntegerField(default=8)
    next_attempt_at = models.DateTimeField(db_index=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    response_status = models.PositiveIntegerField(null=True, blank=True)
    last_error = models.TextField(blank=True)

    class Meta:
        db_table = "cmp_callbacks"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["status", "next_attempt_at"], name="cmp_cb_status_next_idx"),
            models.Index(fields=["client", "status", "created_at"], name="cmp_cb_client_status_idx"),
        ]

    def __str__(self):
        return f"{self.event_type} {self.event_id} ({self.status})"


class OperatorAudit(models.Model):
    actor = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="operator_audits"
    )
    action = models.CharField(max_length=120, db_index=True)
    target_type = models.CharField(max_length=80, db_index=True)
    target_id = models.PositiveBigIntegerField(db_index=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "operator_audits"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["target_type", "target_id", "created_at"], name="op_audit_target_created_idx"),
            models.Index(fields=["actor", "created_at"], name="op_audit_actor_created_idx"),
        ]

    def __str__(self):
        actor = self.actor.username if self.actor_id else "unknown"
        return f"{self.action} {self.target_type}:{self.target_id} by {actor}"


class MailchimpTagMapping(TimeStampedModel):
    """Maps a recipient-list path node to a Mailchimp tag for a client audience.

    When a contact becomes an active member of ``list_key`` (a recipient-list
    tree node such as ``ai-dev-tools-zoomcamp-2026:@registered`` or the audience
    root ``<all>``), Datamailer pushes the contact to the client's Mailchimp
    audience and applies ``tag``.
    """

    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name="mailchimp_tag_mappings")
    audience = models.ForeignKey(Audience, on_delete=models.CASCADE, related_name="mailchimp_tag_mappings")
    list_key = models.CharField(max_length=255)
    tag = models.CharField(max_length=200)
    enabled = models.BooleanField(default=True)

    class Meta:
        db_table = "mailchimp_tag_mappings"
        ordering = ["client__slug", "audience__slug", "list_key", "tag"]
        constraints = [
            models.UniqueConstraint(
                fields=["client", "audience", "list_key", "tag"],
                name="unique_mailchimp_tag_mapping",
            ),
        ]
        indexes = [
            models.Index(fields=["client", "audience", "list_key"], name="mc_tag_map_scope_key_idx"),
        ]

    def __str__(self):
        return f"{self.client.slug}/{self.audience.slug}/{self.list_key} -> {self.tag}"


class MailchimpSyncStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    DELIVERED = "delivered", "Delivered"
    FAILED = "failed", "Failed"


class MailchimpSync(TimeStampedModel):
    """Outbox row for a one-way Datamailer -> Mailchimp tag sync.

    Mirrors :class:`CmpCallback`: enqueued after commit, dispatched with
    exponential backoff by ``process_mailchimp_syncs``.
    """

    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="mailchimp_syncs")
    audience = models.ForeignKey(
        Audience, on_delete=models.PROTECT, null=True, blank=True, related_name="mailchimp_syncs"
    )
    contact = models.ForeignKey(
        Contact, on_delete=models.PROTECT, null=True, blank=True, related_name="mailchimp_syncs"
    )
    email = models.EmailField(max_length=320)
    list_key = models.CharField(max_length=255)
    tag = models.CharField(max_length=200)
    mailchimp_list_id = models.CharField(max_length=64)
    dedup_key = models.CharField(max_length=255, unique=True)
    status = models.CharField(
        max_length=20,
        choices=MailchimpSyncStatus.choices,
        default=MailchimpSyncStatus.PENDING,
    )
    attempt_count = models.PositiveIntegerField(default=0)
    max_attempts = models.PositiveIntegerField(default=8)
    next_attempt_at = models.DateTimeField(db_index=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    response_status = models.PositiveIntegerField(null=True, blank=True)
    last_error = models.TextField(blank=True)

    class Meta:
        db_table = "mailchimp_syncs"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["status", "next_attempt_at"], name="mc_sync_status_next_idx"),
            models.Index(fields=["client", "status", "created_at"], name="mc_sync_client_status_idx"),
        ]

    def __str__(self):
        return f"{self.email} {self.list_key} -> {self.tag} ({self.status})"


# ---------------------------------------------------------------------------
# Inbound mail
#
# Inbound mail is a mailbox, not a feed. The previous path parsed each message,
# published an event and kept nothing, which works for a downstream consumer with
# its own system of record but leaves nothing to read. A message is therefore
# stored here with its headers, a short text snippet, and a pointer to the raw
# MIME and the body parts in object storage.
#
# The bodies stay in S3 on purpose. Inbound mail is unbounded in size and
# retention, and the disk-fill that disqualified an inbound path in production
# was a host-disk problem. Headers are what the console lists, searches and
# sorts on, so they are cheap to index; bodies are read one at a time, on
# demand, by an operator who has already decided to open one.
#
# This is a receiving mailbox, not a sending one. Nothing here is a Contact and
# nothing here is deliverable, so a message is never suppressed, bounced or
# unsubscribed.
# ---------------------------------------------------------------------------


class InboundAddress(TimeStampedModel):
    """An address Relay receives for, created in the application.

    This is the table that replaces the `local.email_forward_mapping` map in
    main/aisl: adding an address is a row here rather than an edit to Terraform
    and an apply. It is deliberately not a Contact and not a RecipientList --
    this address is where mail arrives, not who gets sent mail to.

    Not client-scoped. Inbound is a property of the Relay service, and a
    receiving address does not belong to the tenant that happens to be selected
    in the console.
    """

    local_part = models.CharField(max_length=64)
    domain = models.CharField(max_length=255)
    note = models.CharField(max_length=255, blank=True)
    # Retired rather than deleted, so the address that a historical message was
    # filed under still resolves to something.
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "inbound_addresses"
        ordering = ["domain", "local_part"]
        constraints = [
            models.UniqueConstraint(fields=["local_part", "domain"], name="unique_inbound_address"),
        ]

    def __str__(self):
        return self.address

    @property
    def address(self):
        return f"{self.local_part}@{self.domain}"


class InboundMessageState(models.TextChoices):
    RECEIVED = "received", "Received"
    BLOCKED = "blocked", "Blocked sender"
    READ = "read", "Read"


class InboundMessage(TimeStampedModel):
    """One accepted inbound message, addressed to a Relay-owned address."""

    # 512, not 998: a unique constraint on this column needs a btree index, and
    # Postgres caps an index entry at 2704 bytes. 512 characters is 2048 bytes in
    # the worst case, whereas 998 could reach 3992 and fail at insert time on a
    # long id rather than at migration time. save() truncates.
    message_id = models.CharField(max_length=512, blank=True)
    state = models.CharField(max_length=20, choices=InboundMessageState.choices, default=InboundMessageState.RECEIVED)

    subject = models.CharField(max_length=998, blank=True)
    snippet = models.TextField(blank=True)

    # The From header verbatim, and the address SES actually delivered to. The
    # forwarding Lambda used to rewrite the header to "Sender via domain" and
    # set Reply-To to the original sender; nothing rewrites anything here, so
    # from_header stays what the sender claimed and reply_to stays empty.
    from_header = models.CharField(max_length=998, blank=True)
    sender_address = models.CharField(max_length=320, blank=True, db_index=True)
    sender_domain = models.CharField(max_length=255, blank=True, db_index=True)
    to_header = models.CharField(max_length=998, blank=True)
    cc_header = models.CharField(max_length=998, blank=True)

    # The local part that matched, so an address created in the application is
    # what a message is filed under, and so the list can be grouped by address
    # without re-parsing a header.
    recipient = models.CharField(max_length=320, blank=True, db_index=True)
    recipient_domain = models.CharField(max_length=255, blank=True)
    recipient_address = models.CharField(max_length=320, blank=True)
    # The Relay-owned address this arrived for. SET_NULL rather than CASCADE:
    # deleting an address should not delete the mail that was already received
    # for it, which is the only record that it ever existed.
    inbound_address = models.ForeignKey(
        InboundAddress,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="messages",
    )

    sent_at = models.DateTimeField(null=True, blank=True)
    size_bytes = models.PositiveIntegerField(default=0)
    attachment_count = models.PositiveIntegerField(default=0)

    # Raw MIME exactly as SES stored it, plus the extracted body parts. The
    # console reads the body from the text pointer; nothing renders body_html
    # without an operator deciding to.
    raw_bucket = models.CharField(max_length=255, blank=True)
    raw_key = models.CharField(max_length=1024, blank=True)
    body_text_key = models.CharField(max_length=1024, blank=True)
    body_html_key = models.CharField(max_length=1024, blank=True)

    # SES verdicts, kept because they are the cheapest available signal about
    # whether to believe a message. x-ses-spam-verdict in particular is why a
    # cold pitch can be separated from real mail without reading it.
    spam_verdict = models.CharField(max_length=64, blank=True)
    virus_verdict = models.CharField(max_length=64, blank=True)
    spf_verdict = models.CharField(max_length=64, blank=True)
    dkim_verdict = models.CharField(max_length=64, blank=True)
    dmarc_verdict = models.CharField(max_length=64, blank=True)

    read_at = models.DateTimeField(null=True, blank=True)
    blocked_rule = models.ForeignKey(
        "BlockedSender",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="blocked_messages",
    )

    class Meta:
        db_table = "inbound_messages"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["state", "created_at"], name="inbound_msg_state_created_idx"),
            models.Index(fields=["sender_address", "created_at"], name="inbound_msg_sender_created_idx"),
            models.Index(fields=["recipient", "created_at"], name="inbound_msg_rcpt_created_idx"),
        ]
        constraints = [
            # One row per Message-ID, so a redelivery of the same message is
            # recognised as a replay instead of filling the mailbox. Scoped to
            # non-empty ids because many real senders omit the header and those
            # messages are distinguished by bucket and key instead.
            models.UniqueConstraint(
                fields=["message_id"],
                condition=~models.Q(message_id=""),
                name="unique_nonempty_inbound_message_id",
            ),
        ]

    def __str__(self):
        return f"{self.sender_address} -> {self.recipient_address}: {self.subject[:60]}"

    def save(self, *args, **kwargs):
        # The unique constraint is on message_id, so a value longer than the
        # column is truncated rather than a database error. A truncated id still
        # deduplicates, and losing the tail of a malformed id costs nothing.
        if len(self.message_id) > 512:
            self.message_id = self.message_id[:512]
        super().save(*args, **kwargs)

    @property
    def is_spam(self):
        return self.spam_verdict.strip().lower() == "yes"

    @property
    def has_body(self):
        return bool(self.body_text_key or self.body_html_key)


class BlockedSender(TimeStampedModel):
    """A sender Relay refuses to file.

    One row per address or domain. The ingest path checks this before storing,
    so blocking a sender discards future mail from it rather than filtering a
    mailbox that already has to be read.
    """

    class Scope(models.TextChoices):
        ADDRESS = "address", "Exact address"
        DOMAIN = "domain", "Whole domain"

    scope = models.CharField(max_length=10, choices=Scope.choices, default=Scope.ADDRESS)
    value = models.CharField(max_length=320)
    reason = models.TextField(blank=True)

    # Set when an operator marks a message as spam, so the UI can show what a
    # block was derived from and so the same sender is not blocked twice from
    # two different messages.
    origin_message = models.ForeignKey(
        InboundMessage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="origin_blocks",
    )
    origin = models.CharField(max_length=32, blank=True)

    class Meta:
        db_table = "blocked_senders"
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["scope", "value"], name="unique_blocked_sender_scope_value"),
        ]
        indexes = [
            models.Index(fields=["scope", "value"], name="blocked_sender_scope_value_idx"),
        ]

    def __str__(self):
        return f"{self.scope}: {self.value}"

# Kept in a separate module so routing configuration stays together.
from mailing.inbound_routing_models import InboundDelivery, InboundDomain, InboundMailbox  # noqa: E402,F401


class TransactionalRequestMinute(models.Model):
    client = models.ForeignKey(Client, on_delete=models.CASCADE)
    minute = models.DateTimeField(db_index=True)
    total = models.PositiveIntegerField(default=0)
    errors = models.PositiveIntegerField(default=0)
    # HTTP 5xx subset of errors. 4xx are client-side (bad input, bad key);
    # 5xx are Relay-side and page at low volume, 4xx only as a flood.
    server_errors = models.PositiveIntegerField(default=0)
    # HTTP 404 template_key/template_version not_found subset of errors. Each
    # occurrence is a client email that did not deliver, so it stays in the
    # error total and reports as its own alert class at any volume.
    missing_template = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["client", "minute"], name="tx_request_client_minute_unique")]


class TransactionalMonitorState(models.Model):
    client = models.ForeignKey(Client, on_delete=models.CASCADE)
    kind = models.CharField(max_length=32)
    last_alert_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["client", "kind"], name="tx_monitor_client_kind_unique")]


class SesRateLimitBucket(models.Model):
    """One token-bucket row per SES account/region (mailing/ses_rate_limiter.py).

    Every SES send path acquires a permit against this row in a short locked
    transaction, so any number of sender processes share one account-wide
    budget. ``tokens`` may go slightly negative: kind="transactional" sends
    may overdraw by the configured reserve while bulk sends cannot.
    """

    key = models.CharField(max_length=128, primary_key=True)
    tokens = models.FloatField(default=0)
    capacity = models.FloatField(default=9)
    base_rate = models.FloatField(default=45)
    penalty_factor = models.FloatField(default=1.0)
    penalty_expires_at = models.DateTimeField(null=True, blank=True)
    last_refill = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ses_rate_limit_buckets"

    def __str__(self):
        return f"{self.key} ({self.tokens:.1f}/{self.capacity:.0f} tokens)"
from mailing.device_login_models import DeviceLogin  # noqa: E402,F401
from mailing.dmarc_models import DmarcArchive, DmarcAttachment, DmarcRecord, DmarcReport  # noqa: E402,F401
from mailing.lead_capture_models import LeadEvent, LeadMaterial  # noqa: E402,F401
from mailing.newsletter_models import NewsletterBlock, NewsletterIssue, NewsletterTestSend  # noqa: E402,F401
from mailing.sending_domain_models import SendingDomain  # noqa: E402,F401
