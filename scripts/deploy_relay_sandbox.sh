#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "usage: $0 [--environment sandbox|production|development] <git-commit>" >&2
}

help() {
  cat <<HELP
Usage: $0 [--environment sandbox|production|development] <git-commit>

Deploy one Relay release on this host. The host is prepared by Terraform
(sandbox/relay, main/relay, or main/dev in DataTalksClub/aws-infra).

Options:
  --environment sandbox|production|development  Target environment. Default: sandbox.
  --help                                        Show this help.

The environment selects the CloudWatch log group, the web listener address,
the release health check, and the environment-specific bootstrap of
/etc/relay/runtime.env. Sandbox keeps a local PostgreSQL container and Caddy;
production uses the RDS database and the shared load balancer, publishes the
web container on all interfaces, starts no PostgreSQL or Caddy, no inbound
mail ingress, and gives every container an explicit memory limit.
Development also uses the shared RDS database and the shared load balancer:
it runs no PostgreSQL, Caddy, or inbound mail drain, gives every container an
explicit memory limit, pins the dev.relay.datatalks.club host settings, and
bootstraps its client scope and API key from RELAY_BOOTSTRAP_API_KEY.
HELP
}

environment=sandbox
while [[ $# -gt 0 ]]; do
  case "$1" in
    --environment)
      if [[ $# -lt 2 ]]; then
        usage
        exit 2
      fi
      environment="$2"
      shift 2
      ;;
    --environment=*)
      environment="${1#*=}"
      shift
      ;;
    --help)
      help
      exit 0
      ;;
    --)
      shift
      break
      ;;
    -*)
      usage
      exit 2
      ;;
    *)
      break
      ;;
  esac
done

if [[ $# -ne 1 ]]; then
  usage
  exit 2
fi
release="$1"

case "$environment" in
  sandbox) ;;
  production) ;;
  development) ;;
  *)
    usage
    exit 2
    ;;
esac

case "$environment" in
  sandbox)
    log_group="/relay/sandbox/host"
    web_bind="127.0.0.1:8000"
    public_health_url="https://relay.dtcdev.click/health/ready"
    ;;
  production)
    log_group="/relay/production/host"
    web_bind="0.0.0.0:8000"
    # The production host is private behind the shared ALB; there is no public
    # health URL to poll from outside. The local readiness check and the
    # in-host smoke test below are the release gate.
    public_health_url=""
    ;;
  development)
    log_group="/relay/dev/host"
    # The development host sits behind the shared ALB/CloudFront path, so the
    # web container binds the ALB target port on all interfaces.
    web_bind="0.0.0.0:8000"
    public_health_url="https://dev.relay.datatalks.club/health/ready"
    ;;
esac

readonly environment
readonly release
readonly app_dir="/opt/relay"
readonly runtime_env="/etc/relay/runtime.env"
readonly infra_env="/etc/relay/infrastructure.env"
readonly image="relay:${release}"
readonly network="relay"
readonly log_group
readonly web_bind
readonly public_health_url

if [[ ! -f "$infra_env" ]]; then
  echo "missing $infra_env; Terraform bootstrap has not completed" >&2
  exit 1
fi

install -d -m 0755 /etc/relay /var/lib/relay/postgres /var/lib/relay/caddy-data /var/lib/relay/caddy-config
git config --system --get-all safe.directory | grep -Fxq "$app_dir" || \
  git config --system --add safe.directory "$app_dir"

secret_from_secrets_manager() {
  local key="$1"
  local arn region
  arn="$(sed -n "s/^${key}=//p" "$infra_env")"
  if [[ -z "$arn" ]]; then
    echo "${key} is missing from $infra_env" >&2
    exit 1
  fi
  region="$(sed -n 's/^AWS_REGION=//p' "$infra_env")"
  aws --region "$region" secretsmanager get-secret-value \
    --secret-id "$arn" \
    --query SecretString \
    --output text
}

if [[ ! -f "$runtime_env" ]]; then
  umask 077
  if [[ "$environment" == sandbox ]]; then
    secret_key="$(openssl rand -hex 48)"
    postgres_password="$(openssl rand -hex 32)"
    api_public_id="dtccourses$(openssl rand -hex 4)"
    api_secret="$(openssl rand -hex 32)"
    status_token="$(openssl rand -hex 32)"
    cat >"$runtime_env" <<ENV
DEBUG=False
SECRET_KEY=${secret_key}
ALLOWED_HOSTS=relay.dtcdev.click,127.0.0.1,localhost
CSRF_TRUSTED_ORIGINS=https://relay.dtcdev.click
DATABASE_URL=postgresql://relay:${postgres_password}@127.0.0.1:5432/relay
POSTGRES_DB=relay
POSTGRES_USER=relay
POSTGRES_PASSWORD=${postgres_password}
DEFAULT_FROM_EMAIL=DataTalksClub Relay <relay@dtcdev.click>
AWS_SES_REGION=us-east-1
AWS_SES_CONFIGURATION_SET=datamailer-sandbox
RELAY_API_DOCS_BASE_URL=https://relay.dtcdev.click
RELAY_BOOTSTRAP_API_KEY=relay_${api_public_id}_${api_secret}
TASKDECK_STATUS_TOKEN=${status_token}
RELAY_REQUIRE_TASK_ROLES=True
RELAY_WORKER_STATUS_SYSTEMD_ENABLED=False
# Shared Cognito login for this sandbox host. Relay refuses to start with
# DEBUG=False and these unset, because guessing them is how a deployment ends up
# sending its operators to another host's callback. They are host identity, not
# secrets: the same sandbox pool and public client the authorize URL shows.
AUTH_BASE_URL=https://auth.dtcdev.click
AUTH_CLIENT_ID=41gcnc18qjtq61rsag9iqoepmk
AUTH_CALLBACK_URL=https://relay.dtcdev.click/auth/callback
AUTH_LOGOUT_URL=https://relay.dtcdev.click/
AUTH_ISSUER=https://cognito-idp.us-east-1.amazonaws.com/us-east-1_H7nJu52Bs
ENV
  elif [[ "$environment" == development ]]; then
    # Development mirrors the production secret pattern: the Django secret
    # key and DATABASE_URL come from Secrets Manager (the shared dev RDS
    # database), so a missing secret fails the deploy here. The dev
    # infrastructure.env does not carry the public hostname, so the host
    # settings are pinned here; everything else (PUBLIC_BASE_URL,
    # DEFAULT_FROM_EMAIL, AWS_SES_*) flows from infrastructure.env. The
    # bootstrap API key follows the sandbox pattern so the release smoke
    # test can submit system.echo. No send mode is ever written here: the
    # dry-run posture stays operator-owned.
    secret_key="$(secret_from_secrets_manager RELAY_SECRET_KEY_SECRET_ARN)"
    database_url="$(secret_from_secrets_manager RELAY_DATABASE_URL_SECRET_ARN)"
    status_token="$(openssl rand -hex 32)"
    api_public_id="dtccourses$(openssl rand -hex 4)"
    api_secret="$(openssl rand -hex 32)"
    cat >"$runtime_env" <<ENV
DEBUG=False
SECRET_KEY=${secret_key}
DATABASE_URL=${database_url}
ALLOWED_HOSTS=dev.relay.datatalks.club,127.0.0.1,localhost
CSRF_TRUSTED_ORIGINS=https://dev.relay.datatalks.club
RELAY_BOOTSTRAP_API_KEY=relay_${api_public_id}_${api_secret}
TASKDECK_STATUS_TOKEN=${status_token}
RELAY_REQUIRE_TASK_ROLES=True
RELAY_WORKER_STATUS_SYSTEMD_ENABLED=False
ENV
  else
    # Production keeps every name-derived value in infrastructure.env
    # (ALLOWED_HOSTS including the instance IP, CSRF_TRUSTED_ORIGINS,
    # DEFAULT_FROM_EMAIL, AWS_SES_REGION, AWS_SES_CONFIGURATION_SET,
    # PUBLIC_BASE_URL, AUTH_*). This file holds only secrets: the Django
    # secret key and DATABASE_URL come from Secrets Manager, and the status
    # token is generated here. The client API key is generated by
    # scripts/provision_production_tenant.sh, not here.
    secret_key="$(secret_from_secrets_manager RELAY_SECRET_KEY_SECRET_ARN)"
    database_url="$(secret_from_secrets_manager RELAY_DATABASE_URL_SECRET_ARN)"
    status_token="$(openssl rand -hex 32)"
    cat >"$runtime_env" <<ENV
DEBUG=False
SECRET_KEY=${secret_key}
DATABASE_URL=${database_url}
RELAY_API_DOCS_BASE_URL=https://relay.datatalks.club
TASKDECK_STATUS_TOKEN=${status_token}
RELAY_REQUIRE_TASK_ROLES=True
RELAY_WORKER_STATUS_SYSTEMD_ENABLED=False
ENV
  fi
  chmod 0600 "$runtime_env"
fi

set_runtime_value() {
  local key="$1"
  local value="$2"
  if grep -q "^${key}=" "$runtime_env"; then
    sed -i "s|^${key}=.*$|${key}=${value}|" "$runtime_env"
  else
    printf '%s=%s\n' "$key" "$value" >>"$runtime_env"
  fi
}

if [[ "$environment" == sandbox ]]; then
  set_runtime_value DEFAULT_FROM_EMAIL 'DataTalksClub Relay <relay@dtcdev.click>'
  set_runtime_value AWS_SES_REGION us-east-1
  set_runtime_value AWS_SES_CONFIGURATION_SET datamailer-sandbox
  set_runtime_value RELAY_PUBLIC_LISTS 'pocketshell org=pocketshell client=pocketshell audience=pocketshell category=newsletter template=confirm-signup confirm_base=https://pocketshell.io/'
  set_runtime_value RELAY_PUBLIC_SUBSCRIBE_ORIGINS 'https://pocketshell.io,https://www.pocketshell.io,http://localhost:4000,http://127.0.0.1:4000'
  # Shared Cognito login for this sandbox host. Relay refuses to start with
  # DEBUG=False and these unset, so an existing runtime.env gets them here.
  set_runtime_value AUTH_BASE_URL https://auth.dtcdev.click
  set_runtime_value AUTH_CLIENT_ID 41gcnc18qjtq61rsag9iqoepmk
  set_runtime_value AUTH_CALLBACK_URL https://relay.dtcdev.click/auth/callback
  set_runtime_value AUTH_LOGOUT_URL https://relay.dtcdev.click/
  set_runtime_value AUTH_ISSUER https://cognito-idp.us-east-1.amazonaws.com/us-east-1_H7nJu52Bs
elif [[ "$environment" == development ]]; then
  # The DTC website calls the private in-VPC API at RELAY_INTERNAL_URL from
  # infrastructure.env (aws-infra main/dev website_service.tf), so Django
  # would see that hostname as the request Host. infrastructure.env carries
  # no internal URL at the audited revision, so this stays a no-op until the
  # infra operator exports the seam; the public hostname stays the primary
  # contract. Host names only — a wildcard or list value is ignored, never
  # turned into an allowed host.
  dev_internal_url="$(sed -n 's/^RELAY_INTERNAL_URL=//p' "$infra_env")"
  dev_internal_url="${dev_internal_url//[[:space:]]/}"
  # ALB target-group checks send Host=<instance private IP>; website-dev
  # calls the private DNS name. Discover the primary IPv4 and pin both.
  dev_private_ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
  dev_hosts="dev.relay.datatalks.club,relay-dev.website.internal,127.0.0.1,localhost"
  if [[ -n "$dev_private_ip" ]]; then
    dev_hosts="dev.relay.datatalks.club,relay-dev.website.internal,${dev_private_ip},127.0.0.1,localhost"
  fi
  if [[ -n "$dev_internal_url" ]]; then
    dev_internal_host="${dev_internal_url#*://}"
    dev_internal_host="${dev_internal_host%%:*}"
    dev_internal_host="${dev_internal_host%%/*}"
    if [[ -n "$dev_internal_host" && "$dev_internal_host" != *[*]* && "$dev_internal_host" != *,* && ",${dev_hosts}," != *",${dev_internal_host},"* ]]; then
      dev_hosts="${dev_hosts%,127.0.0.1,localhost},${dev_internal_host},127.0.0.1,localhost"
    fi
  fi
  set_runtime_value ALLOWED_HOSTS "$dev_hosts"
elif [[ "$environment" == production ]]; then
  sandbox_role="$(sed -n 's/^RELAY_SANDBOX_EMAIL_SEND_ROLE_ARN=//p' "$infra_env")"
  if [[ -n "$sandbox_role" ]]; then
    set_runtime_value RELAY_SES_DOMAIN_ROUTES "dtcdev.click role=${sandbox_role} region=us-east-1 configuration_set=datamailer-sandbox;pocketshell.io role=${sandbox_role} region=us-east-1 configuration_set=datamailer-sandbox"
  fi
  set_runtime_value RELAY_PUBLIC_LISTS 'pocketshell org=pocketshell client=pocketshell audience=pocketshell category=newsletter template=confirm-signup confirm_base=https://pocketshell.io/;agent-git-lab org=agent-git-lab client=agent-git-lab audience=agent-git-lab category=newsletter template=confirm-signup confirm_base=https://alexeygrigorev.com/cloudflare-agent-git/subscribe/'
  set_runtime_value RELAY_PUBLIC_SUBSCRIBE_ORIGINS 'https://pocketshell.io,https://www.pocketshell.io,http://localhost:4000,http://127.0.0.1:4000,https://alexeygrigorev.com'
  if ! grep -q '^RELAY_TRANSFER_TOKEN=.' "$runtime_env"; then
    set_runtime_value RELAY_TRANSFER_TOKEN "$(openssl rand -hex 32)"
  fi
fi

grep -q '^RELAY_EMAIL_SEND_ROLE_ARN=' "$infra_env" || {
  echo "RELAY_EMAIL_SEND_ROLE_ARN is missing from $infra_env" >&2
  exit 1
}

email_role_arn="$(sed -n 's/^RELAY_EMAIL_SEND_ROLE_ARN=//p' "$infra_env")"
if ! grep -q '^RELAY_TASK_ROLE_ARNS=' "$runtime_env"; then
  printf 'RELAY_TASK_ROLE_ARNS={"email.send":"%s"}\n' "$email_role_arn" >>"$runtime_env"
fi

if [[ ! -d "$app_dir/.git" ]]; then
  if [[ -f "$app_dir/README" ]]; then
    mv "$app_dir/README" /var/lib/relay/bootstrap-readme
  fi
  git -C "$app_dir" init
fi
if git -C "$app_dir" remote get-url origin >/dev/null 2>&1; then
  git -C "$app_dir" remote set-url origin https://github.com/DataTalksClub/relay.git
else
  git -C "$app_dir" remote add origin https://github.com/DataTalksClub/relay.git
fi
git -C "$app_dir" fetch --prune origin "$release"
git -C "$app_dir" checkout --force "$release"
git -C "$app_dir" clean -ffd -e .env

retry_docker_pull() {
  local image="$1"
  local delays=(5 15 30)
  local max_attempts=$(( ${#delays[@]} + 1 ))
  local attempt=1
  local output rc lowered

  while true; do
    if output="$(docker pull "$image" 2>&1)"; then
      [[ -n "$output" ]] && printf '%s\n' "$output"
      return 0
    else
      rc=$?
    fi

    lowered="$(printf '%s' "$output" | tr '[:upper:]' '[:lower:]')"
    if [[ "$lowered" == *"manifest unknown"* || "$lowered" == *"unauthorized"* || "$lowered" == *"denied"* || "$lowered" == *"authentication required"* || "$lowered" == *"no space left on device"* ]]; then
      printf '%s\n' "$output" >&2
      return "$rc"
    fi

    if (( attempt <= ${#delays[@]} )) && [[ "$lowered" =~ (connection\ reset|i/o\ timeout|tls\ handshake\ timeout|context\ deadline\ exceeded|unexpected\ eof|\beof\b|connection\ refused|broken\ pipe|temporary\ failure\ in\ name\ resolution|server\ misbehaving|network\ is\ unreachable|internal\ server\ error|bad\ gateway|service\ unavailable|gateway\ timeout|too\ many\ requests|(http\ status|status|http)[[:space:]:=]*5[0-9]{2}|\b50[0234]\b) ]]; then
      local delay="${delays[$((attempt - 1))]}"
      printf 'docker pull %s attempt %d/%d failed with exit code %d (retrying in %ss): %s\n' \
        "$image" "$attempt" "$max_attempts" "$rc" "$delay" "$output" >&2
      sleep "$delay"
      attempt=$((attempt + 1))
      continue
    fi

    printf '%s\n' "$output" >&2
    return "$rc"
  done
}

docker network inspect "$network" >/dev/null 2>&1 || docker network create "$network"
docker build --pull --tag "$image" "$app_dir"
if [[ "$environment" == sandbox ]]; then
  retry_docker_pull postgres:17-alpine
  retry_docker_pull caddy:2-alpine
fi

log_options=(
  --log-driver awslogs
  --log-opt awslogs-region=eu-west-1
  --log-opt "awslogs-group=${log_group}"
)

# The production host has 2 GiB and no PostgreSQL, so every container carries
# an explicit memory limit (the main/relay host contract). The development
# host has 1 GiB plus 2 GB swap and no PostgreSQL, so it carries the same
# limits table. The sandbox host keeps its historical limits-free invocations.
memory_args=()
set_memory_args() {
  memory_args=()
  if [[ "$environment" == sandbox ]]; then
    return 0
  fi
  case "$1" in
    relay-web) memory_args=(--memory 384m) ;;
    relay-worker) memory_args=(--memory 512m) ;;
    relay-provider-events-worker) memory_args=(--memory 256m) ;;
    relay-tracking-worker) memory_args=(--memory 256m) ;;
    relay-scheduler) memory_args=(--memory 96m) ;;
    relay-ses-ingress|relay-sandbox-ses-ingress|relay-sandbox-inbound-ingress) memory_args=(--memory 128m) ;;
    relay-cmp-callbacks) memory_args=(--memory 96m) ;;
    relay-client-callbacks) memory_args=(--memory 96m) ;;
    relay-recipient-imports) memory_args=(--memory 128m) ;;
  esac
}

replace_container() {
  local name="$1"
  shift
  docker rm -f "$name" >/dev/null 2>&1 || true
  docker run --detach --name "$name" --restart unless-stopped \
    "${memory_args[@]}" \
    "${log_options[@]}" --log-opt "awslogs-stream=${name}" "$@"
}

if [[ "$environment" == sandbox ]]; then
  set_memory_args relay-postgres
  replace_container relay-postgres \
    --env-file "$runtime_env" \
    --publish 127.0.0.1:5432:5432 \
    --volume /var/lib/relay/postgres:/var/lib/postgresql/data \
    postgres:17-alpine

  for _ in $(seq 1 60); do
    if docker exec relay-postgres pg_isready -U relay -d relay >/dev/null 2>&1; then
      break
    fi
    sleep 2
  done
  docker exec relay-postgres pg_isready -U relay -d relay
fi

run_app() {
  docker run --rm --network host \
    --env-file "$infra_env" \
    --env-file "$runtime_env" \
    "$image" "$@"
}

run_app python manage.py migrate --noinput
run_app python manage.py collectstatic --noinput

if [[ "$environment" == sandbox ]]; then
  run_app python manage.py provision_client_scope \
    --organization datatalksclub \
    --organization-name DataTalksClub \
    --audience dtc-courses \
    --audience-name "DataTalksClub Courses" \
    --client dtc-courses \
    --client-name "DTC Courses"
  run_app python manage.py provision_client_api_key \
    --organization datatalksclub \
    --client dtc-courses \
    --name sandbox-deployment
  run_app python manage.py set_client_senders dtc-courses \
    --organization datatalksclub \
    --default-sender courses \
    --sender 'courses=DataTalks.Club Courses <courses@dtcdev.click>' \
    --sender 'no-reply=DataTalksClub <no-reply@dtcdev.click>'
elif [[ "$environment" == development ]]; then
  # Development provisions the same client scope and registers the generated
  # RELAY_BOOTSTRAP_API_KEY as its deployment key so the release smoke test
  # can submit system.echo. It sets no senders and no public-list env: no
  # email is sent from development.
  run_app python manage.py provision_client_scope \
    --organization datatalksclub \
    --organization-name DataTalksClub \
    --audience dtc-courses \
    --audience-name "DataTalksClub Courses" \
    --client dtc-courses \
    --client-name "DTC Courses"
  run_app python manage.py provision_client_api_key \
    --organization datatalksclub \
    --client dtc-courses \
    --name development-deployment
  run_app python manage.py set_client_webhook_contract dtc-courses \
    --organization datatalksclub \
    --origin https://dev.datatalks.club
  run_app python manage.py set_client_webhook_contract dtc-courses \
    --organization datatalksclub \
    --origin https://dev.datatalks.club \
    --check
else
  bash "$app_dir/scripts/provision_production_tenant.sh"
fi

if [[ "$environment" == development ]]; then
  # Development intentionally leaves RELAY_PUBLIC_LISTS empty (no public
  # double-opt-in email from this host). Skip the command that requires it.
  echo "Skipping provision_public_signup on development (RELAY_PUBLIC_LISTS intentionally empty)."
else
  run_app python manage.py provision_public_signup
fi

app_container_args=(
  --network host
  --env-file "$infra_env"
  --env-file "$runtime_env"
  "$image"
)

set_memory_args relay-web
replace_container relay-web "${app_container_args[@]}" \
  gunicorn -c gunicorn.conf.py --bind "$web_bind" --workers 3 --worker-class gthread --threads 8 --timeout 60 --access-logfile - relay.wsgi:application
set_memory_args relay-worker
replace_container relay-worker "${app_container_args[@]}" \
  python manage.py db_worker --queue-name transactional,default --interval 1
set_memory_args relay-campaign-worker
replace_container relay-campaign-worker "${app_container_args[@]}" \
  python manage.py db_worker --queue-name campaign --interval 1
set_memory_args relay-provider-events-worker
replace_container relay-provider-events-worker "${app_container_args[@]}" \
  python manage.py db_worker --queue-name provider-events --interval 1
set_memory_args relay-tracking-worker
replace_container relay-tracking-worker "${app_container_args[@]}" \
  python manage.py db_worker --queue-name tracking --interval 1
set_memory_args relay-scheduler
replace_container relay-scheduler "${app_container_args[@]}" \
  python manage.py run_relay_scheduler --interval 15
set_memory_args relay-ses-ingress
replace_container relay-ses-ingress "${app_container_args[@]}" \
  python manage.py drain_sqs_ingress ses-webhooks --batch-size 10 --wait-time 20
# Sandbox SES events and inbound mail stay in the sandbox account. Production
# drains those queues too, with the host role granted on the queue policies.
# Stop the sandbox host's copies of these drains before this deploy, or the
# two consumers split the same messages.
sandbox_ses_queue="$(sed -n 's/^SQS_SANDBOX_SES_WEBHOOKS_QUEUE_URL=//p' "$infra_env" || true)"
sandbox_inbound_queue="$(sed -n 's/^SQS_SANDBOX_INBOUND_EMAIL_QUEUE_URL=//p' "$infra_env" || true)"
if [[ -n "$sandbox_ses_queue" ]]; then
  set_memory_args relay-sandbox-ses-ingress
  replace_container relay-sandbox-ses-ingress "${app_container_args[@]}" \
    python manage.py drain_sqs_ingress sandbox-ses-webhooks --batch-size 10 --wait-time 20
fi
if [[ -n "$sandbox_inbound_queue" ]]; then
  set_memory_args relay-sandbox-inbound-ingress
  replace_container relay-sandbox-inbound-ingress "${app_container_args[@]}" \
    python manage.py drain_sqs_ingress sandbox-inbound-email --batch-size 10 --wait-time 20
fi
if [[ "$environment" == sandbox ]]; then
  set_memory_args relay-inbound-ingress
  replace_container relay-inbound-ingress "${app_container_args[@]}" \
    python manage.py drain_sqs_ingress inbound-email --batch-size 10 --wait-time 20
fi
set_memory_args relay-cmp-callbacks
replace_container relay-cmp-callbacks "${app_container_args[@]}" \
  python manage.py process_cmp_callbacks --batch-size 25 --idle-sleep 5
set_memory_args relay-client-callbacks
replace_container relay-client-callbacks "${app_container_args[@]}" \
  python manage.py process_client_callbacks --batch-size 25 --idle-sleep 5
set_memory_args relay-recipient-imports
replace_container relay-recipient-imports "${app_container_args[@]}" \
  python manage.py process_recipient_list_imports --batch-size 10 --idle-sleep 5

if [[ "$environment" == sandbox ]]; then
  replace_container relay-caddy \
    --network host \
    --entrypoint caddy \
    --volume "$app_dir/deploy/Caddyfile:/etc/caddy/Caddyfile:ro" \
    --volume /var/lib/relay/caddy-data:/data \
    --volume /var/lib/relay/caddy-config:/config \
    caddy:2-alpine run --config /etc/caddy/Caddyfile --adapter caddyfile
fi

if [[ "$environment" == sandbox ]]; then
  required_containers=(
    relay-postgres
    relay-web
    relay-worker
    relay-provider-events-worker
    relay-tracking-worker
    relay-scheduler
    relay-ses-ingress
    relay-inbound-ingress
    relay-cmp-callbacks
    relay-client-callbacks
    relay-recipient-imports
    relay-caddy
  )
else
  required_containers=(
    relay-web
    relay-worker
    relay-provider-events-worker
    relay-tracking-worker
    relay-scheduler
    relay-ses-ingress
    relay-cmp-callbacks
    relay-client-callbacks
    relay-recipient-imports
  )
fi
if [[ -n "${sandbox_ses_queue:-}" ]]; then
  required_containers+=(relay-sandbox-ses-ingress)
fi
if [[ -n "${sandbox_inbound_queue:-}" ]]; then
  required_containers+=(relay-sandbox-inbound-ingress)
fi

for _ in $(seq 1 60); do
  if curl --fail --silent http://127.0.0.1:8000/health/ready >/dev/null; then
    break
  fi
  sleep 2
done
curl --fail --show-error --silent http://127.0.0.1:8000/health/ready

for container in "${required_containers[@]}"; do
  [[ "$(docker inspect --format '{{.State.Running}}' "$container")" == "true" ]]
done

run_app python scripts/smoke_test_relay.py --base-url http://127.0.0.1:8000
if [[ "$environment" == sandbox ]]; then
  run_app python scripts/upsert_cmp_templates.py \
    --base-url http://127.0.0.1:8000
fi

if [[ -n "$public_health_url" ]]; then
  curl --fail --show-error --silent --retry 20 --retry-delay 3 "$public_health_url"
fi
echo "Relay ${environment} deployed: ${release}"
echo "containers: $(docker ps --format '{{.Names}}' | sort | tr '\n' ' ')"
