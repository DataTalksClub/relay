"""Command-line interface for Relay operator and client APIs."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import urllib.parse
import uuid as uuid_module

from . import __version__, auth, config
from .api import ApiError, DatamailerClient
from .templates import template_for


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "handler", None):
        parser.print_help()
        return 2
    try:
        return args.handler(args)
    except ApiError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return 1
    except auth.LoginError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:  # pragma: no cover
        return 130


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="relay",
        description="Manage Relay campaigns, contacts, templates, and sends from the terminal.",
    )
    parser.add_argument("--version", action="version", version=f"relay {__version__}")

    sub = parser.add_subparsers(dest="command")

    p_auth = sub.add_parser("auth", help="Log in to Relay with the shared OAuth device flow.")
    auth_sub = p_auth.add_subparsers(dest="auth_command", required=True)
    p_login = auth_sub.add_parser("login", help="Pair this CLI with Relay.")
    p_login.add_argument("--url", help="Relay base URL.")
    p_login.add_argument("--timeout", type=int, default=900, help="Seconds to wait for browser approval (default: 900).")
    p_login.set_defaults(handler=cmd_auth_login)
    auth_sub.add_parser("logout", help="Forget the saved Relay credential.").set_defaults(handler=cmd_auth_logout)
    auth_sub.add_parser("status", help="Show the configured Relay URL and login state.").set_defaults(handler=cmd_auth_status)

    p_api = sub.add_parser("api", help="Call a Relay API endpoint directly (useful for less common operator actions).")
    _add_connection_args(p_api)
    p_api.add_argument("method", choices=("GET", "POST", "PUT", "PATCH", "DELETE"))
    p_api.add_argument("path", help="Path beginning with /api/, for example /api/admin/dashboard.")
    p_api.add_argument("--data-file", help="JSON request body; use - to read stdin.")
    p_api.add_argument("--json", action="store_true", help="Print JSON (the default).")
    p_api.set_defaults(handler=cmd_api)

    p_operator = sub.add_parser("operator", help="Run a supported Relay operator action through the admin API.")
    _add_connection_args(p_operator)
    p_operator.add_argument("resource", choices=("campaigns", "contacts", "subscriptions", "templates", "lists", "newsletters", "messages", "stats", "complaints", "archive", "schedules", "jobs", "dead-letters", "events"))
    p_operator.add_argument("action", choices=("list", "show", "create", "edit", "delete", "stats", "queue", "cancel", "pause", "resume", "stop", "recipients", "recipient-retry", "assume-sent", "unknown-recipients", "unknown-resend", "state", "subscriptions", "tag-add", "tag-remove", "tag-welcome", "preferences", "erase", "erase-suppression-orphan", "history", "validation", "suppression", "verification", "import", "import-show", "csv-export", "csv-import", "overview", "workers", "tags", "tag-create", "tag-edit", "recipient-list", "recipient-list-upsert", "members", "member-upsert", "member-remove", "members-upsert", "members-reconcile", "list-send", "retry", "bulk-retry", "versions", "publish", "block-types", "block-add", "block-show", "block-edit", "block-delete", "preview", "test-send", "export"))
    p_operator.add_argument("--id", type=int, help="Record id for show or an action.")
    p_operator.add_argument("--ids", help="Comma-separated record ids, e.g. for `subscriptions delete`.")
    p_operator.add_argument("--uuid", help="UUID of a schedule, job, or dead letter for show/retry actions.")
    p_operator.add_argument("--client-id", type=int, help="Explicit Relay client id for scoped operations.")
    p_operator.add_argument("--query", help="Text search for list actions that support it.")
    p_operator.add_argument("--status", help="Filter `messages list` by delivery status, e.g. bounced, skipped, failed.")
    p_operator.add_argument("--suppression", choices=("global_unsubscribed", "hard_bounced", "complained"), help="Filter contacts by suppression state.")
    p_operator.add_argument("--client-slug", help="Client slug required by some campaign API operations.")
    p_operator.add_argument("--audience", help="Audience slug required by some campaign API operations.")
    p_operator.add_argument("--full", action="store_true", help="Export the entire contacts audience as CSV, all subscription states, without a row cap.")
    p_operator.add_argument("--output", help="Write contacts csv-export to a private file instead of stdout.")
    p_operator.add_argument("--key", help="Newsletter issue key for issue actions.")
    p_operator.add_argument("--block-id", type=int, help="Newsletter block id.")
    p_operator.add_argument("--recipient-id", type=int, help="Campaign recipient id.")
    p_operator.add_argument("--audience-id", type=int, help="Audience id for tag listing.")
    p_operator.add_argument("--source-key", help="External source object key for a recipient list member.")
    p_operator.add_argument("--job-id", type=int, help="Recipient list import job id.")
    p_operator.add_argument("--data-file", help="JSON request body; use - to read stdin.")
    p_operator.add_argument("--resource-name", help="Archive resource name for paged exports.")
    p_operator.add_argument("--offset", type=int, default=0, help="Page offset for archive export and messages list.")
    p_operator.add_argument("--limit", type=int, default=200, help="Page size (max 200) for archive export and messages list.")
    p_operator.add_argument("--include-removed", action="store_true", help="Include removed recipient-list members.")
    p_operator.add_argument("--confirm", action="store_true", help="Confirm a state-changing action (queue, send, delete). Without it, `subscriptions delete` is a dry run.")
    p_operator.add_argument("--json", action="store_true", help="Print JSON (the default).")
    p_operator.set_defaults(handler=cmd_operator)

    p_campaigns = sub.add_parser("campaigns", help="Inspect client-scoped campaign data.")
    campaigns_sub = p_campaigns.add_subparsers(dest="campaigns_command", required=True)
    p_campaign_list = campaigns_sub.add_parser("list", help="List campaigns owned by the authenticated client.")
    _add_connection_args(p_campaign_list)
    p_campaign_list.add_argument("--audience", help="Filter by audience slug.")
    p_campaign_list.add_argument("--status", help="Filter by campaign status (e.g. draft, scheduled, sent, cancelled).")
    p_campaign_list.add_argument("--query", help="Filter by external key or subject substring.")
    p_campaign_list.add_argument("--limit", type=int, default=50, help="Page size (1..200, default: 50).")
    p_campaign_list.add_argument("--offset", type=int, default=0, help="Page offset (default: 0).")
    p_campaign_list.add_argument("--json", action="store_true", help="Print the raw JSON response.")
    p_campaign_list.set_defaults(handler=cmd_campaign_list)
    p_campaign_links = campaigns_sub.add_parser("links", help="Show tracked clicks grouped by destination URL.")
    _add_connection_args(p_campaign_links)
    p_campaign_links.add_argument("external_key", help="Campaign external key.")
    p_campaign_links.add_argument("--json", action="store_true", help="Print the raw JSON response.")
    p_campaign_links.set_defaults(handler=cmd_campaign_links)

    # --- configure --------------------------------------------------------
    p_configure = sub.add_parser("configure", help="Save the Relay URL and client API key to the config file.")
    p_configure.add_argument("--url", help="Relay base URL, e.g. https://relay.example.com")
    p_configure.add_argument("--api-key", dest="api_key", help="Relay client API key (relay_...).")
    p_configure.add_argument("--default-to", dest="default_to", help="Default recipient for `relay send`.")
    p_configure.add_argument("--default-from", dest="default_from", help="Default sender id for `relay send`.")
    p_configure.set_defaults(handler=cmd_configure)

    # --- send -------------------------------------------------------------
    p_send = sub.add_parser("send", help="Send an email. Body may come from --body, --body-file, or stdin.")
    _add_connection_args(p_send)
    p_send.add_argument(
        "--to",
        action="append",
        default=[],
        metavar="EMAIL",
        help="Recipient email; repeatable, comma-separated also accepted "
        "(defaults to the configured default_to).",
    )
    p_send.add_argument("--subject", "-s", help="Subject line.")
    p_send.add_argument("--body", "-b", help="Message body. If omitted, read from --body-file or stdin.")
    p_send.add_argument("--body-file", dest="body_file", help="Read the body from this file ('-' for stdin).")
    p_send.add_argument("--html", action="store_true", help="Treat the body as raw HTML instead of plain text.")
    p_send.add_argument("--from", dest="from_", help="Sender id (defaults to the client's default sender).")
    p_send.add_argument(
        "--attach", dest="attachments", action="append", default=[], metavar="FILE",
        help="Attach UTF-8 text (repeatable): max 10 files, 1,000,000 bytes each, 2,000,000 bytes total.",
    )
    p_send.add_argument("--dry-run", action="store_true", help="Validate and render without queueing or delivery.")
    p_send.add_argument("--idempotency-key", dest="idempotency_key", help="Dedupe key; replays return the prior send.")
    p_send.add_argument("--json", action="store_true", help="Print the raw JSON response.")
    p_send.set_defaults(handler=cmd_send)

    # --- status -----------------------------------------------------------
    p_status = sub.add_parser("status", help="Show delivery status for a transactional message id.")
    _add_connection_args(p_status)
    p_status.add_argument("message_id", help="Message id returned by `relay send`.")
    p_status.add_argument("--json", action="store_true", help="Print the raw JSON response.")
    p_status.set_defaults(handler=cmd_status)

    # --- whoami -----------------------------------------------------------
    p_whoami = sub.add_parser("whoami", help="Verify the URL + token and show the authenticated client.")
    _add_connection_args(p_whoami)
    p_whoami.add_argument("--json", action="store_true", help="Print the raw JSON response.")
    p_whoami.set_defaults(handler=cmd_whoami)

    # --- senders ----------------------------------------------------------
    p_senders = sub.add_parser("senders", help="Show or set the client's sender addresses.")
    _add_connection_args(p_senders)
    p_senders.add_argument(
        "--set",
        dest="set_senders",
        action="append",
        metavar="id=email",
        help="Define a sender, e.g. --set 'results=Agent <agent@example.com>'. Repeatable.",
    )
    p_senders.add_argument("--delete", action="append", default=[], help="Remove a sender id.")
    p_senders.add_argument("--default", dest="default_sender", help="Sender id to use as the default.")
    p_senders.add_argument("--json", action="store_true", help="Print the raw JSON response.")
    p_senders.set_defaults(handler=cmd_senders)

    routing = sub.add_parser("inbound", help="Manage domain routing with an admin API key.")
    _add_connection_args(routing)
    routing.add_argument("resource", choices=("domains", "mailboxes", "deliveries", "dmarc", "dmarc-summary"))
    routing.add_argument("--id", type=int)
    routing.add_argument("--data-file", help="Create or patch from a JSON file; use - for stdin.")
    routing.set_defaults(handler=cmd_inbound)
    domains = sub.add_parser("domains", help="Manage sending domains through Relay.")
    _add_connection_args(domains)
    domains.add_argument("--admin", action="store_true", help="Use an admin key to authorize domains and provider routes.")
    domains.add_argument("--id", type=int)
    domains.add_argument("--data-file", help="Register/update a domain from JSON; - reads stdin.")
    domains.add_argument("--verify", action="store_true")
    domains.add_argument("--delete", action="store_true", help="Disable a domain.")
    domains.set_defaults(handler=cmd_domains)

    p_layout = sub.add_parser("layout", help="Show or set the client's email layout (own header/footer/shell).")
    _add_connection_args(p_layout)
    p_layout.add_argument("--set-html", dest="set_html", help="Set layout_html from this string.")
    p_layout.add_argument("--set-file", dest="set_file", help="Set layout_html from this file.")
    p_layout.add_argument("--brand", dest="brand_name", help="Brand display name for the layout.")
    p_layout.add_argument("--website", dest="website_url", help="Brand website URL.")
    p_layout.add_argument("--logo", dest="logo_url", help="Brand logo URL.")
    p_layout.add_argument("--sender", dest="sender_id", default="", help="Per-sender override id.")
    p_layout.add_argument("--json", action="store_true", help="Print the raw JSON response.")
    p_layout.set_defaults(handler=cmd_layout)
    return parser


def _add_connection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--url", help="Override the configured Relay base URL.")
    parser.add_argument("--api-key", dest="api_key", help="Override the configured API key.")


def _client(args) -> DatamailerClient:
    settings = config.resolve(args)
    return DatamailerClient(settings.base_url, settings.api_key)


# --- command handlers -----------------------------------------------------


def cmd_auth_login(args) -> int:
    settings = config.resolve(args)
    url = (getattr(args, "url", None) or settings.base_url).rstrip("/")
    if not url:
        raise auth.LoginError("No Relay URL configured. Pass --url or set RELAY_URL.")
    if args.timeout <= 0:
        raise auth.LoginError("--timeout must be a positive number of seconds.")
    auth.login(url, timeout=args.timeout)
    print(f"Logged in to {url}; credential saved to {config.config_path()}.")
    return 0


def cmd_auth_logout(_args) -> int:
    revoked = auth.logout()
    if revoked:
        print("Logged out. The saved API credential was removed.")
    else:
        print("Local credential removed; Relay could not revoke the admin key. Revoke it in Relay admin settings.")
    return 0


def cmd_auth_status(_args) -> int:
    settings = config.resolve(_args)
    print(f"Relay URL: {settings.base_url or '(not configured)'}")
    if not settings.api_key:
        print("Login: not logged in")
        return 0
    if not settings.base_url:
        print("Login: configured (no Relay URL configured)")
        return 0
    try:
        result = DatamailerClient(settings.base_url, settings.api_key, timeout=5.0).whoami()
    except ApiError as exc:
        if exc.status in (401, 403):
            print("Login: expired/rejected")
            return 1
        print(f"Login: configured (unverified: {exc.message})")
        return 0
    if isinstance(result, dict) and "user" in result:
        user_info = result.get("user") or {}
        identity = user_info.get("email") or user_info.get("username") or "admin"
        print(f"Login: valid ({identity})")
    else:
        client_info = result.get("client", {}) if isinstance(result, dict) else {}
        identity = client_info.get("slug") or client_info.get("name") or "client"
        print(f"Login: valid ({identity})")
    return 0


def cmd_api(args) -> int:
    if (
        not args.path.startswith("/api/")
        or ".." in args.path.split("/")
        or any(character in args.path for character in "?#\r\n")
    ):
        raise ApiError("API path must begin with /api/ and cannot contain '..'.")
    payload = None
    if args.data_file:
        try:
            if args.data_file == "-":
                if sys.stdin.isatty():
                    raise ApiError("No JSON was piped to stdin; pass a file path or pipe a JSON object.")
                payload = json.load(sys.stdin)
            else:
                with open(args.data_file, encoding="utf-8") as handle:
                    payload = json.load(handle)
        except (OSError, ValueError):
            raise ApiError("Could not read request JSON.") from None
    if payload is not None and not isinstance(payload, dict):
        raise ApiError("Request JSON must be an object.")

    _, result = _client(args).request(args.method, args.path, payload=payload)
    print(json.dumps(result, indent=2, default=str))
    return 0


def cmd_campaign_list(args) -> int:
    query: dict[str, object] = {}
    if args.audience:
        query["audience"] = args.audience
    if args.status:
        query["status"] = args.status
    if args.query:
        query["query"] = args.query
    if args.limit != 50:
        query["limit"] = args.limit
    if args.offset != 0:
        query["offset"] = args.offset

    _, result = _client(args).request("GET", "/api/campaigns", query=query or None)
    if args.json:
        print(json.dumps(result, indent=2, default=str))
        return 0

    campaigns = result.get("campaigns", []) if isinstance(result, dict) else []
    if not campaigns:
        print("No campaigns found.")
        return 0

    print("External key\tStatus\tAudience\tSent\tDelivered\tUnique opens\tUnique clicks\tSent at\tSubject")
    for item in campaigns:
        print(
            f"{item.get('external_key', '')}\t{item.get('status', '')}\t{item.get('audience', '')}\t"
            f"{item.get('sent_count', 0)}\t{item.get('delivered_count', 0)}\t"
            f"{item.get('unique_open_count', 0)}\t{item.get('unique_click_count', 0)}\t"
            f"{item.get('sent_at') or ''}\t{item.get('subject', '')}"
        )
    return 0


def cmd_campaign_links(args) -> int:
    external_key = urllib.parse.quote(args.external_key, safe="")
    _, result = _client(args).request("GET", f"/api/campaigns/{external_key}/links")
    if args.json:
        print(json.dumps(result, indent=2, default=str))
        return 0

    links = result.get("links", []) if isinstance(result, dict) else []
    if not links:
        print("No tracked link clicks have been recorded.")
        return 0

    print("URL\tTotal clicks\tUnique clickers")
    for link in links:
        print(f"{link['url']}\t{link['total_clicks']}\t{link['unique_clickers']}")
    return 0


def cmd_operator(args) -> int:
    resource, action = args.resource, args.action
    query = None
    method = "GET"
    payload = None
    if args.data_file:
        try:
            if args.data_file == "-":
                if sys.stdin.isatty():
                    raise ApiError("No JSON was piped to stdin; pass a file path or pipe a JSON object.")
                payload = json.load(sys.stdin)
            else:
                with open(args.data_file, encoding="utf-8") as handle:
                    payload = json.load(handle)
        except (OSError, ValueError):
            raise ApiError("Could not read request JSON.") from None
    if payload is not None and not isinstance(payload, dict):
        raise ApiError("Request JSON must be an object.")

    issue_key = urllib.parse.quote(args.key or "", safe="")

    if resource == "campaigns":
        if action == "list":
            path = "/api/admin/campaigns"
            list_query: dict[str, object] = {}
            if args.client_id:
                list_query["client_id"] = args.client_id
            if args.audience_id:
                list_query["audience_id"] = args.audience_id
            if args.status:
                list_query["status"] = args.status
            if args.query:
                list_query["query"] = args.query
            if args.offset:
                list_query["offset"] = args.offset
            if args.limit != 200:
                list_query["limit"] = args.limit
            query = list_query or None
        elif action == "show" and args.id:
            path = f"/api/admin/campaigns/{args.id}"
        elif action == "stats" and args.id:
            path = f"/api/admin/campaigns/{args.id}/overview"
        elif action in {"create", "edit"} and args.client_id and (action == "create" or args.id):
            path = f"/api/admin/clients/{args.client_id}/campaign-drafts"
            if args.id:
                path += f"/{args.id}"
            method = "POST" if action == "create" else "PATCH"
        elif action == "queue" and args.id:
            path = f"/api/admin/campaigns/{args.id}/queue"
            method = "POST"
            if not args.confirm:
                raise ApiError("Queueing sends email. Repeat with --confirm to queue this campaign.")
            payload = payload or {"confirm": True}
        elif action == "assume-sent" and args.id and args.recipient_id:
            path = f"/api/admin/campaigns/{args.id}/recipients/{args.recipient_id}/assume-sent"
            method = "POST"
            if not args.confirm:
                raise ApiError("Assume-sent changes campaign results. Repeat with --confirm.")
            payload = payload or {}
        elif action in {"cancel", "pause", "resume", "stop", "recipients", "recipient-retry", "unknown-recipients", "unknown-resend", "preview", "test-send"}:
            if not args.client_id or not args.key:
                raise ApiError(f"Campaign {action} requires --client-id and --key.")
            if not args.client_slug or not args.audience:
                raise ApiError(f"Campaign {action} requires --client-slug and --audience for API scope.")
            path = f"/api/admin/clients/{args.client_id}/campaigns/{issue_key}"
            if action in {"recipients", "unknown-recipients"}:
                path += "/" + ("recipients" if action == "recipients" else "unknown-recipients")
                query = {"client": args.client_slug, "audience": args.audience}
            elif action == "recipient-retry":
                if not args.recipient_id:
                    raise ApiError("Campaign recipient retry requires --recipient-id.")
                path += f"/recipients/{args.recipient_id}/retry"
                method = "POST"
            elif action == "unknown-resend":
                path += "/unknown-recipients/resend"
                method = "POST"
            elif action in {"preview", "test-send"}:
                path += "/" + action
                method = "POST"
            else:
                path += "/" + action
                method = "POST"
            if action in {"test-send", "recipient-retry", "unknown-resend"} and not args.confirm:
                raise ApiError(f"Campaign {action} can send email. Repeat with --confirm.")
            if action in {"cancel", "pause", "resume", "stop"} and not args.confirm:
                raise ApiError(f"Campaign {action} changes delivery state. Repeat with --confirm.")
            if method == "POST":
                payload = dict(payload or {})
                payload.setdefault("client", args.client_slug)
                payload.setdefault("audience", args.audience)
                if action == "preview":
                    payload.setdefault("block_id", args.block_id)
        else:
            raise ApiError("Campaign action needs a valid --id, --client-id, or supported action.")
    elif resource in {"contacts", "complaints"}:
        if action == "list":
            path = "/api/admin/contacts"
            if resource == "complaints":
                query = {"suppression": "complained"}
            elif args.query or args.suppression:
                query = {key: value for key, value in {"q": args.query, "suppression": args.suppression}.items() if value}
        elif action == "show" and args.id:
            path = f"/api/admin/contacts/{args.id}"
        elif action == "stats" and args.id:
            path = f"/api/admin/contacts/{args.id}/overview"
        elif action in {"history", "validation", "suppression", "verification"} and args.id and args.client_id:
            path = f"/api/admin/clients/{args.client_id}/contacts/{args.id}/{action}"
            if action in {"validation", "suppression", "verification"}:
                method = "PATCH"
        elif action == "export" and args.client_id:
            path = f"/api/admin/clients/{args.client_id}/contacts"
            query = {key: value for key, value in {"q": args.query, "suppression": args.suppression}.items() if value}
        elif action == "csv-export" and args.client_id:
            if not args.audience or not args.client_slug:
                raise ApiError("CSV export requires --audience and --client-slug in addition to --client-id.")
            path = f"/api/admin/clients/{args.client_id}/contacts.csv"
            query = {key: value for key, value in {
                "q": args.query, "suppression": args.suppression,
                "audience": args.audience, "client": args.client_slug,
            }.items() if value}
            if args.full:
                query["full"] = "true"
        elif action == "csv-import" and args.client_id:
            path = f"/api/admin/clients/{args.client_id}/contacts/imports/csv"
            method = "POST"
            if payload is None:
                raise ApiError('CSV import requires --data-file with a JSON object containing a "csv" field.')
            if not payload.get("dry_run") and not args.confirm:
                raise ApiError("CSV import changes contacts. Set dry_run in the JSON or repeat with --confirm.")
        elif action == "import" and args.client_id:
            path = f"/api/admin/clients/{args.client_id}/contacts/imports"
            method = "POST"
        elif action == "state" and args.id:
            path = f"/api/admin/contacts/{args.id}/state"
            method = "POST"
            if not args.confirm:
                raise ApiError("Changing contact state requires --confirm.")
        elif action in {"subscriptions", "tag-add", "tag-remove"} and args.id and args.client_id:
            suffix = {"subscriptions": "subscriptions", "tag-add": "tags/add", "tag-remove": "tags/remove"}[action]
            path = f"/api/admin/clients/{args.client_id}/contacts/{args.id}/{suffix}"
            method = "POST"
        elif action == "tag-welcome" and args.client_id:
            path = f"/api/admin/clients/{args.client_id}/contacts/tag-welcome-send"
            method = "POST"
            if not args.confirm:
                raise ApiError("Tag welcome send can send email. Repeat with --confirm.")
        elif action == "erase-suppression-orphan" and resource == "contacts":
            # Operator-only: deletes one contact that only records a suppression
            # (for example a global unsubscribe with no client relationship).
            # Dry run unless --confirm; --confirm also needs the --id from it.
            if not payload or not payload.get("email") or not payload.get("reason"):
                raise ApiError('Suppression orphan erasure requires --data-file with "email" and "reason".')
            if {"confirm", "dry_run", "contact_id"} & set(payload):
                raise ApiError("Pass --confirm and --id as flags, not in the JSON body.")
            path = "/api/admin/contacts/erase-suppression-orphan"
            method = "POST"
            if args.confirm:
                if not args.id:
                    raise ApiError("Erasing a suppression orphan requires --id with the contact_id from the dry run.")
                payload = {**payload, "contact_id": args.id, "confirm": True}
            else:
                payload = {**payload, "dry_run": True}
        elif action in {"preferences", "erase"} and args.client_id:
            path = f"/api/admin/clients/{args.client_id}/contacts/{action}"
            method = "PUT" if action == "preferences" else "POST"
            if action == "erase" and not args.confirm:
                raise ApiError("Contact erasure is irreversible. Repeat with --confirm.")
        else:
            raise ApiError("Contact action requires an appropriate --id and, for scoped operations, --client-id.")
    elif resource == "subscriptions":
        if action == "list":
            path = "/api/admin/subscriptions"
            query = {key: value for key, value in {"client_id": args.client_id, "audience_id": args.audience_id, "offset": args.offset or None, "limit": args.limit}.items() if value}
        elif action == "show" and args.id:
            path = f"/api/admin/subscriptions/{args.id}"
        elif action == "delete":
            if not args.client_id or not args.ids:
                raise ApiError("Subscription delete requires --client-id and --ids (comma-separated subscription ids).")
            ids = _parse_ids(args.ids)
            path = f"/api/admin/clients/{args.client_id}/subscriptions/delete"
            method = "POST"
            # Dry run unless --confirm: Relay reports the rows and deletes nothing.
            payload = {"ids": ids, "confirm": True} if args.confirm else {"ids": ids, "dry_run": True}
        else:
            raise ApiError("Subscription actions support list, show --id, or delete --client-id --ids [--confirm].")
    elif resource == "templates":
        if action == "list":
            path = "/api/admin/templates"
        elif action == "show" and args.id:
            path = f"/api/admin/templates/{args.id}"
        elif action == "create" and not args.key:
            path = "/api/admin/templates"
            method = "POST"
        elif action == "edit" and args.id:
            path = f"/api/admin/templates/{args.id}"
            method = "PATCH"
        elif action == "delete" and args.id:
            if not args.confirm:
                raise ApiError("Deleting a template is permanent. Repeat with --confirm.")
            path = f"/api/admin/templates/{args.id}"
            method = "DELETE"
        elif action in {"show", "create", "edit", "publish", "versions", "preview", "test-send"}:
            if not args.client_id or not args.key:
                raise ApiError(f"Transactional template {action} requires --client-id and --key.")
            path = f"/api/admin/clients/{args.client_id}/transactional/templates/{issue_key}"
            if action == "show":
                pass
            elif action == "create" or action == "edit":
                method = "PUT"
            elif action == "publish":
                path += "/publish"
                method = "POST"
                if not args.confirm:
                    raise ApiError("Publishing changes the active template. Repeat with --confirm.")
                payload = payload or {}
            elif action in {"versions", "preview", "test-send"}:
                path += "/" + ("versions" if action == "versions" else action)
                method = "GET" if action == "versions" else "POST"
                if action == "preview" and payload is None:
                    payload = {}
                if action == "test-send" and not args.confirm:
                    raise ApiError("Template test-send sends real email. Repeat with --confirm.")
        else:
            raise ApiError("Template actions support list/show and keyed transactional template operations.")
    elif resource == "newsletters":
        if action == "block-types":
            if not args.client_id:
                raise ApiError("Newsletter block-types requires --client-id.")
            path = f"/api/admin/clients/{args.client_id}/newsletter-block-types"
        else:
            if not args.client_id:
                raise ApiError("Newsletter actions require --client-id.")
            path = f"/api/admin/clients/{args.client_id}/newsletter-issues"
            if action == "list":
                pass
            elif not args.key:
                raise ApiError("Newsletter issue actions require --key.")
            elif action in {"show", "create", "edit"}:
                path += f"/{issue_key}"
                if action in {"create", "edit"}:
                    method = "PUT"
            elif action == "block-add":
                path += f"/{issue_key}/blocks"
                method = "POST"
            elif action in {"block-show", "block-edit", "block-delete"} and args.block_id:
                path += f"/{issue_key}/blocks/{args.block_id}"
                method = {"block-show": "GET", "block-edit": "PUT", "block-delete": "DELETE"}[action]
                if action == "block-delete" and not args.confirm:
                    raise ApiError("Deleting a newsletter block is permanent. Repeat with --confirm.")
            elif action in {"preview", "test-send"}:
                path += f"/{issue_key}/{action}"
                method = "POST"
                if action == "test-send" and not args.confirm:
                    raise ApiError("Newsletter test-send sends real email. Repeat with --confirm.")
                if action == "preview" and payload is None:
                    payload = {"block_id": args.block_id}
            else:
                raise ApiError("Unsupported newsletter action or missing --block-id.")
    elif resource == "messages":
        if action == "list":
            path = "/api/admin/transactional-messages"
            query = {"offset": args.offset, "limit": args.limit}
            query |= {key: value for key, value in {"client_id": args.client_id, "status": args.status}.items() if value}
        elif action == "show" and args.id:
            path = f"/api/admin/transactional-messages/{args.id}"
        elif action == "retry" and args.id:
            if not args.confirm:
                raise ApiError("Retrying may send email. Repeat with --confirm to retry this message.")
            path = f"/api/admin/transactional-messages/{args.id}/retry"
            method = "POST"
            payload = payload or {}
        elif action == "bulk-retry":
            path = "/api/admin/transactional-messages/retry"
            method = "POST"
            if payload is None:
                raise ApiError("Bulk retry requires --data-file with filters and dry_run/confirm.")
            if args.confirm:
                payload["confirm"] = True
            elif not payload.get("dry_run"):
                raise ApiError("Bulk retry can send email. Use dry_run in the JSON file or repeat with --confirm.")
        else:
            raise ApiError("Message actions support list, show --id, or retry --id --confirm.")
    elif resource == "lists":
        if action == "tags":
            if not args.audience_id:
                raise ApiError("List tag action requires --audience-id.")
            path = "/api/admin/tags"
            query = {"audience_id": args.audience_id}
        elif action == "tag-create":
            path = "/api/admin/tags"
            method = "POST"
        elif action == "tag-edit" and args.id:
            path = f"/api/admin/tags/{args.id}"
            method = "PATCH"
        elif action in {"recipient-list", "recipient-list-upsert", "members", "member-upsert", "member-remove", "members-upsert", "members-reconcile", "import", "import-show", "list-send"}:
            if not args.client_id or not args.key or not args.client_slug or not args.audience:
                raise ApiError(f"Recipient-list {action} requires --client-id, --client-slug, --audience, and --key.")
            path = f"/api/admin/clients/{args.client_id}/recipient-lists/{issue_key}"
            if action == "recipient-list":
                query = {"client": args.client_slug, "audience": args.audience}
            elif action == "recipient-list-upsert":
                method = "PUT"
            elif action == "members":
                path += "/members"
                query = {
                    "client": args.client_slug,
                    "audience": args.audience,
                    "limit": args.limit,
                    "include_removed": str(args.include_removed).lower(),
                }
            elif action == "member-upsert" or action == "member-remove":
                if not args.source_key:
                    raise ApiError(f"Recipient-list {action} requires --source-key.")
                path += f"/members/{urllib.parse.quote(args.source_key, safe='')}"
                method = "PUT" if action == "member-upsert" else "DELETE"
                if action == "member-remove" and not args.confirm:
                    raise ApiError("Removing a list member is permanent. Repeat with --confirm.")
            elif action == "members-upsert":
                path += "/members/bulk-upsert"
                method = "POST"
            elif action == "members-reconcile":
                path += "/members/reconcile"
                method = "POST"
                if not args.confirm:
                    raise ApiError("List reconciliation can remove absent members. Repeat with --confirm.")
            elif action == "import":
                path += "/imports"
                method = "POST"
            elif action == "import-show" and args.job_id:
                path += f"/imports/{args.job_id}"
                query = {"client": args.client_slug, "audience": args.audience}
            elif action == "list-send":
                path += "/transactional-send"
                method = "POST"
                if not args.confirm:
                    raise ApiError("Sending to a recipient list sends real email. Repeat with --confirm.")
            else:
                raise ApiError("Unsupported recipient-list action or missing --job-id.")
        elif action == "list":
            path = "/api/admin/audiences"
        elif action == "show" and args.id:
            path = f"/api/admin/audiences/{args.id}"
        elif action == "overview" and args.id:
            path = f"/api/admin/audiences/{args.id}/overview"
        elif action in {"create", "edit"} and (action == "create" or args.id):
            path = "/api/admin/audiences"
            if args.id:
                path += f"/{args.id}"
            method = "POST" if action == "create" else "PATCH"
        else:
            raise ApiError("List actions support list, show, create, and edit with --id.")
    elif resource == "stats":
        if action == "workers":
            path = "/api/admin/workers"
        elif action == "list":
            path = "/api/admin/dashboard"
        else:
            raise ApiError("Use `operator stats list` for the dashboard or `operator stats workers` for service health.")
    elif resource == "schedules":
        if action == "list":
            path = "/api/admin/schedules"
        elif action == "show" and args.uuid:
            path = f"/api/admin/schedules/{_record_uuid(args.uuid)}"
        else:
            raise ApiError("Schedule actions support list, or show with --uuid.")
    elif resource == "jobs":
        if action == "list":
            path = "/api/admin/jobs"
        elif action == "show" and args.uuid:
            path = f"/api/admin/jobs/{_record_uuid(args.uuid)}"
        elif action == "retry" and args.uuid:
            path = f"/api/admin/jobs/{_record_uuid(args.uuid)}/retry"
            method = "POST"
            if not args.confirm:
                raise ApiError("Retrying a job re-runs it. Repeat with --confirm.")
            payload = payload or {}
        else:
            raise ApiError("Job actions support list, show --uuid, or retry --uuid --confirm.")
    elif resource == "dead-letters":
        if action == "list":
            path = "/api/admin/dead-letters"
        elif action == "retry" and args.uuid:
            path = f"/api/admin/dead-letters/{_record_uuid(args.uuid)}/retry"
            method = "POST"
            if not args.confirm:
                raise ApiError("Retrying a dead letter re-runs it. Repeat with --confirm.")
            payload = payload or {}
        else:
            raise ApiError("Dead-letter actions support list or retry --uuid --confirm.")
    elif resource == "events":
        if action == "list":
            path = "/api/admin/events"
            if args.client_id:
                query = {"client_id": args.client_id}
        else:
            raise ApiError("Email activity supports list, optionally filtered with --client-id.")
    else:  # archive
        if action != "export":
            raise ApiError("Archive supports export only.")
        path = "/api/admin/transfer/export"
        query = {"offset": args.offset, "limit": args.limit}
        if args.resource_name:
            query["resource"] = args.resource_name

    if method in {"POST", "PATCH"} and payload is None:
        raise ApiError("This action requires --data-file with a JSON object.")
    if method == "PUT" and payload is None:
        raise ApiError("This action requires --data-file with a JSON object.")
    if method in {"POST", "PATCH", "PUT"} and payload is not None and not isinstance(payload, dict):
        raise ApiError("Request JSON must be an object.")
    if resource == "lists" and action in {"recipient-list-upsert", "member-upsert", "member-remove", "members-upsert", "members-reconcile", "import", "list-send"}:
        if payload is None:
            raise ApiError("This action requires --data-file with a JSON object.")
        payload.setdefault("client", args.client_slug)
        payload.setdefault("audience", args.audience)
    _, result = _client(args).request(method, path, payload=payload, query=query)
    if isinstance(result, dict) and set(result) == {"raw"} and isinstance(result["raw"], str):
        if resource == "contacts" and action == "csv-export" and args.output:
            # Exclusive creation avoids overwriting an existing backup or following a symlink.
            try:
                fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                    handle.write(result["raw"])
            except OSError as exc:
                raise ApiError("Could not write CSV backup; use a new writable output path.") from exc
        else:
            print(result["raw"], end="")
        return 0
    print(json.dumps(result, indent=2, default=str))
    return 0


def cmd_configure(args) -> int:
    url = args.url or _prompt("Relay URL", config.resolve(args).url)
    api_key = args.api_key or _prompt("Client API key (relay_...)", "", secret=True)
    values = {"url": url, "api_key": api_key}
    if args.default_to is not None:
        values["default_to"] = args.default_to
    if args.default_from is not None:
        values["default_from"] = args.default_from

    path = config.save_file(values)
    print(f"Saved configuration to {path}")
    return 0


def split_recipients(values) -> list:
    """Flatten --to values: repeatable flags, comma/space separated lists."""
    if isinstance(values, str):
        values = [values]
    recipients = []
    for value in values or []:
        for token in str(value).replace(",", " ").split():
            token = token.strip()
            if token and token not in recipients:
                recipients.append(token)
    return recipients


def cmd_send(args) -> int:
    settings = config.resolve(args)
    client = DatamailerClient(settings.base_url, settings.api_key)

    recipients = split_recipients(args.to) or split_recipients(settings.default_to)
    if not recipients:
        raise ApiError("No recipient. Pass --to or set a default with `relay configure --default-to`.")
    if not args.subject:
        raise ApiError("Missing --subject.")

    body = _read_body(args)
    if not body:
        raise ApiError("Empty body. Pass --body, --body-file, or pipe text on stdin.")

    template_key, template = template_for(args.html)
    attachments = _read_attachments(getattr(args, "attachments", []) or [])
    from_sender = args.from_ or settings.default_from
    dry_run = getattr(args, "dry_run", False)

    results = []
    for recipient in recipients:
        payload = {
            "email": recipient,
            "template_key": template_key,
            "context": {"subject": args.subject, "body": body},
        }
        if attachments:
            payload["message_parts"] = attachments
        if dry_run:
            payload["dry_run"] = True
        if from_sender:
            payload["from_email"] = from_sender
        if args.idempotency_key:
            payload["idempotency_key"] = (
                args.idempotency_key if len(recipients) == 1 else f"{args.idempotency_key}:{recipient}"
            )

        try:
            result = client.send(payload)
        except ApiError as exc:
            if not exc.is_template_not_found or dry_run:
                raise
            # First use against this deployment: provision the generic template, then retry once.
            client.upsert_template(template_key, template)
            result = client.send(payload)
        results.append((recipient, result))

    if args.json:
        print(json.dumps([result for _, result in results] if len(results) > 1 else results[0], indent=2))
        return 0

    action = "Dry run for" if dry_run else "Sent to"
    for recipient, result in results:
        message = result.get("message", {}) if isinstance(result, dict) else {}
        print(f"{action} {message.get('email', recipient)}")
        print(f"  message id: {message.get('id')}")
        print(f"  status:     {message.get('status')}")
        if result.get("idempotent_replay"):
            print("  (idempotent replay of an earlier send)")
    return 0


def cmd_status(args) -> int:
    result = _client(args).message_status(args.message_id)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    message = result.get("message", {}) if isinstance(result, dict) else {}
    print(f"message {message.get('id')}: {message.get('status')}")
    print(f"  to:      {message.get('email')}")
    print(f"  subject: {message.get('subject')}")
    if message.get("ses_message_id"):
        print(f"  ses id:  {message.get('ses_message_id')}")
    events = result.get("events", []) if isinstance(result, dict) else []
    for event in events:
        print(f"  - {event.get('created_at')}  {event.get('event_type')}")
    return 0


def cmd_whoami(args) -> int:
    result = _client(args).whoami()
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    if isinstance(result, dict) and "user" in result:
        user_info = result.get("user") or {}
        key_info = result.get("key") or {}
        print(f"operator: {user_info.get('email') or user_info.get('username')}")
        if key_info.get("name"):
            print(f"key:      {key_info.get('name')} ({key_info.get('prefix')})")
        return 0
    client_info = result.get("client", {}) if isinstance(result, dict) else {}
    print(f"client:  {client_info.get('name')} ({client_info.get('organization')}/{client_info.get('slug')})")
    print(f"default sender: {result.get('default_sender_id') or '(none configured)'}")
    senders = result.get("senders") or []
    if senders:
        print("senders:")
        for sender in senders:
            print(f"  - {sender.get('id')}: {sender.get('email')}")
    return 0


def cmd_senders(args) -> int:
    client = _client(args)
    if not args.set_senders and not args.default_sender and not args.delete:
        return _print_senders(client.get_senders(), args.json)
    current = client.get_senders()
    senders = {item['id']: item for item in current.get('senders', [])}
    for item in args.set_senders or []:
        sender_id, sep, email = item.partition("=")
        if not sep or not sender_id.strip() or not email.strip():
            raise ApiError("Use --set id=email.")
        senders[sender_id.strip()] = {"id": sender_id.strip(), "email": email.strip()}
    for sender_id in args.delete:
        if sender_id not in senders:
            raise ApiError(f"Unknown sender: {sender_id}")
        del senders[sender_id]
    default = args.default_sender or current.get('default_sender_id') or next(iter(senders), '')
    if default not in senders:
        raise ApiError("Select a remaining sender with --default before deleting the default.")
    result = client.set_senders({'senders': list(senders.values()), 'default_sender_id': default})
    return _print_senders(result, args.json)


def _print_senders(result, as_json: bool) -> int:
    if as_json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"default sender: {result.get('default_sender_id') or '(none configured)'}")
    for sender in result.get("senders") or []:
        print(f"  - {sender.get('id')}: {sender.get('email')}")
    return 0


def cmd_layout(args) -> int:
    client = _client(args)
    if not args.set_html and not args.set_file and not args.brand_name:
        result = client.get_layouts()
        if args.json:
            print(json.dumps(result, indent=2))
            return 0
        for item in result.get("layouts", []):
            print(f"{item.get('sender_id') or 'default'}: {item.get('brand_name')}")
        return 0
    layout_html = args.set_html or ""
    if args.set_file:
        with open(args.set_file, encoding="utf-8") as handle:
            layout_html = handle.read()
    payload = {
        "sender_id": args.sender_id or "",
        "brand_name": args.brand_name or "",
        "website_url": args.website_url or "",
        "logo_url": args.logo_url or "",
        "layout_html": layout_html,
    }
    result = client.set_layout(payload)
    print(json.dumps(result, indent=2) if args.json else f"layout saved: {result.get('brand_name')}")
    return 0


# --- helpers --------------------------------------------------------------


def _parse_ids(value: str) -> list[int]:
    parts = [part.strip() for part in value.split(",")]
    if not parts or any(not part.isdigit() or int(part) <= 0 for part in parts):
        raise ApiError("--ids must be a comma-separated list of positive integer ids.")
    ids = [int(part) for part in parts]
    if len(set(ids)) != len(ids):
        raise ApiError("--ids contains duplicate ids.")
    return ids


def _record_uuid(value: str) -> str:
    try:
        return str(uuid_module.UUID(value))
    except (ValueError, AttributeError):
        raise ApiError("--uuid must be a valid UUID (jobs, schedules, and dead letters use UUID ids).") from None


def _read_body(args) -> str:
    if args.body is not None:
        return args.body
    if args.body_file:
        if args.body_file == "-":
            return sys.stdin.read()
        with open(args.body_file, encoding="utf-8") as handle:
            return handle.read()
    if not sys.stdin.isatty():
        return sys.stdin.read()
    return ""


MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 1_000_000
MAX_ATTACHMENT_TOTAL_BYTES = 2_000_000


def _read_attachments(paths: list[str]) -> list[dict]:
    """Read text attachments with the same UTF-8 byte budgets as the API."""
    import mimetypes  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    if len(paths) > MAX_ATTACHMENTS:
        raise ApiError(f"Too many attachments ({len(paths)}): max {MAX_ATTACHMENTS}.")
    parts = []
    total = 0
    for path in paths:
        try:
            with open(path, "rb") as handle:
                raw = handle.read(MAX_ATTACHMENT_BYTES + 1)
        except OSError:
            raise ApiError(f"Could not read attachment: {path}") from None
        if len(raw) > MAX_ATTACHMENT_BYTES:
            raise ApiError(f"Attachment too large (max {MAX_ATTACHMENT_BYTES} bytes): {path}")
        total += len(raw)
        if total > MAX_ATTACHMENT_TOTAL_BYTES:
            raise ApiError(f"Attachments too large (max {MAX_ATTACHMENT_TOTAL_BYTES} bytes total).")
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ApiError(f"Attachment must be UTF-8 text: {path}") from None
        content_type, _ = mimetypes.guess_type(str(path))
        if not content_type or not content_type.startswith("text/"):
            raise ApiError(f"Attachment must be a text file (.csv, .txt): {path}")
        parts.append({
            "content_type": content_type,
            "content": content,
            "filename": Path(path).name,
            "disposition": "attachment",
        })
    return parts


def _prompt(label: str, default: str, *, secret: bool = False) -> str:
    suffix = f" [{default}]" if default and not secret else ""
    if secret:
        value = getpass.getpass(f"{label}: ")
    else:
        value = input(f"{label}{suffix}: ").strip()
    return value or default


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


def cmd_inbound(args):
    path = "/api/admin/inbound-" + args.resource
    if args.id is not None:
        path += f"/{args.id}"
    payload = None
    method = "GET"
    if args.resource == "dmarc-summary":
        _, result = _client(args).request(method, "/api/admin/inbound-dmarc-summary")
        print(json.dumps(result, indent=2))
        return 0
    if args.data_file:
        if args.resource in {"deliveries", "dmarc"}:
            raise ApiError("Deliveries and DMARC archives are read-only.")
        try:
            if args.data_file == "-":
                payload = json.load(sys.stdin)
            else:
                with open(args.data_file) as stream:
                    payload = json.load(stream)
        except (OSError, ValueError):
            raise ApiError("Could not read routing JSON.") from None
        method = "PATCH" if args.id is not None else "POST"
    _, result = _client(args).request(method, path, payload=payload)
    print(json.dumps(result, indent=2))
    return 0


def cmd_domains(args):
    if not args.admin and (args.id or args.data_file or args.verify or args.delete):
        raise ApiError("Domain authorization requires --admin and an admin API key.")
    if args.verify and args.delete or args.data_file and (args.verify or args.delete):
        raise ApiError("Choose one domain action.")
    path = '/api/admin/sending-domains' if args.admin else '/api/client/sending-domains'
    if args.id:
        path += f'/{args.id}'
    method, payload = 'GET', None
    if args.verify or args.delete:
        if not args.id:
            raise ApiError('--id is required.')
        method = 'POST' if args.verify else 'DELETE'
        if args.verify:
            path += '/verify'
    if args.data_file:
        try:
            if args.data_file == '-':
                payload = json.load(sys.stdin)
            else:
                with open(args.data_file) as stream:
                    payload = json.load(stream)
        except (OSError, ValueError):
            raise ApiError('Could not read domain JSON.') from None
        method = 'PATCH' if args.id else 'POST'
    _, result = _client(args).request(method, path, payload=payload)
    print(json.dumps(result, indent=2))
    return 0
