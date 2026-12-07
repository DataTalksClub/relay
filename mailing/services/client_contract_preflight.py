"""Deploy preflight checks for fail-loud client configuration contracts.

Prevents a Relay deploy from enabling or running fail-loud contracts
(``MissingEmailLayout``, ``origin_not_configured``,
``webhook_signing_secret_not_configured``) while any active client lacks
the required configuration.
"""

from dataclasses import dataclass

from django.core.management.base import CommandError

from jobs.models import Job, Schedule
from jobs.services import TASK_TYPE_WEBHOOK
from mailing.models import Client, EmailLayout, EmailTemplate
from mailing.services.email_layouts import ensure_default_layouts


@dataclass(frozen=True)
class ClientContractViolation:
    client_label: str
    config_name: str
    error_code: str
    remediation: str

    def format_line(self) -> str:
        return (
            f"- {self.client_label}: missing {self.config_name} "
            f"({self.error_code}). Fix: {self.remediation}"
        )


class ClientContractPreflightError(RuntimeError):
    """Raised when one or more active clients lack required fail-loud config."""

    def __init__(self, violations: list[ClientContractViolation]):
        self.violations = violations
        details = "\n".join(v.format_line() for v in violations)
        super().__init__(
            f"Active client fail-loud contract check failed ({len(violations)} issue(s)):\n{details}"
        )


def _has_valid_webhook_origins(raw_origins) -> bool:
    """Return True when at least one valid https:// origin is configured."""
    from mailing.management.commands.set_client_webhook_contract import _normalize_origin  # noqa: PLC0415

    if not isinstance(raw_origins, list):
        return False
    valid = []
    for item in raw_origins:
        if not isinstance(item, str) or not item.strip():
            continue
        try:
            valid.append(_normalize_origin(item))
        except CommandError:
            return False
    return bool(valid)


def _client_uses_webhooks(client: Client) -> bool:
    has_secret = bool((client.relay_webhook_signing_secret or "").strip())
    has_origins = any(isinstance(v, str) and v.strip() for v in (client.relay_webhook_allowed_origins or []))
    if has_secret or has_origins:
        return True
    if Job.objects.filter(client=client, task_type=TASK_TYPE_WEBHOOK).exists():
        return True
    return Schedule.objects.filter(client=client, task_type=TASK_TYPE_WEBHOOK, enabled=True).exists()


def _client_uses_markdown_layouts(client: Client) -> bool:
    return EmailTemplate.objects.filter(client=client, is_active=True).exclude(markdown_body="").exists()


def check_client_fail_loud_contracts() -> int:
    """Verify all active clients satisfy enabled fail-loud config contracts.

    Returns the number of active clients checked. Raises
    :class:`ClientContractPreflightError` naming every violating client and
    missing config if any contract would fail loudly at runtime.
    """
    clients = list(
        Client.objects.filter(is_active=True)
        .select_related("organization")
        .order_by("organization__slug", "slug")
    )
    violations: list[ClientContractViolation] = []

    for client in clients:
        org_slug = client.organization.slug if client.organization_id else ""
        label = f"{org_slug}/{client.slug}" if org_slug else client.slug
        org_flag = f" --organization {org_slug}" if org_slug else ""

        if _client_uses_markdown_layouts(client):
            has_default_layout = EmailLayout.objects.filter(client=client, sender_id="").exists()
            if not has_default_layout:
                violations.append(
                    ClientContractViolation(
                        client_label=label,
                        config_name="email_layout",
                        error_code="layout_not_found",
                        remediation=f"python manage.py set_email_layout {client.slug}{org_flag} ...",
                    )
                )

        if _client_uses_webhooks(client):
            if not _has_valid_webhook_origins(client.relay_webhook_allowed_origins):
                violations.append(
                    ClientContractViolation(
                        client_label=label,
                        config_name="relay_webhook_allowed_origins",
                        error_code="origin_not_configured",
                        remediation=(
                            f"python manage.py set_client_webhook_contract {client.slug}{org_flag} "
                            "--origin https://<origin>"
                        ),
                    )
                )
            if not (client.relay_webhook_signing_secret or "").strip():
                violations.append(
                    ClientContractViolation(
                        client_label=label,
                        config_name="relay_webhook_signing_secret",
                        error_code="webhook_signing_secret_not_configured",
                        remediation=(
                            f"python manage.py set_client_webhook_contract {client.slug}{org_flag} "
                            "--origin https://<origin> --signing-secret-env <ENV_VAR>"
                        ),
                    )
                )

    if violations:
        raise ClientContractPreflightError(violations)
    return len(clients)


def remediate_and_check_client_contracts(*, remediate_layouts: bool = True) -> dict:
    """Optionally provision known default layouts, then fail closed on any missing contract."""
    created = updated = 0
    if remediate_layouts:
        created, updated = ensure_default_layouts()
    checked = check_client_fail_loud_contracts()
    return {"checked": checked, "layouts_created": created, "layouts_updated": updated}
