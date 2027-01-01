# Relay deployment

Relay development runs at `https://dev.relay.datatalks.club` (Coolify
resource `relay-dev`, `relay_dev` database). Delivery is owned by the
`Deploy Relay Dev (Contabo)` workflow in
[`.github/workflows/deploy-dev.yml`](../.github/workflows/deploy-dev.yml):
push to `main` runs the test gate, builds `linux/amd64` into GHCR, and the
Coolify deploy API rolls the DEV service (web + DB workers + scheduler +
callback dispatchers; no `ses-ingress` — DEV has no SQS queue and must never
drain the production queue).

Production (`https://relay.datatalks.club`, Coolify resource `relay-staging`,
`relay` database) is promoted ONLY by the manually dispatched
`Deploy Relay Prod (Contabo)` workflow in
[`.github/workflows/deploy-prod.yml`](../.github/workflows/deploy-prod.yml):
it promotes one dev-proven release (the `dev-release` artifact of a
successful deploy-dev run on main, latest by default or a named tag for
rollback) through the `production` GitHub environment (required reviewer).
A push to `main` can never deploy production: deploy-dev.yml only knows the
DEV service UUID.

The old AWS EC2/SSM development path is retired. Its host
`i-0a3d2851cb906dc69` (main account `387546586013`, `eu-west-1`, Terraform
`DataTalksClub/aws-infra/main/dev`) was terminated on 2026-10-22 at 04:29 UTC
(CloudTrail `TerminateInstances` by `ml-in-action`; previous state `running`),
after the last green SSM deploy (run `39714002383`). The next push-to-main run
(`39761744485`) then failed with
`InvalidInstanceId: Instances not in a valid state for account` because the
repository variable `RELAY_DEVELOPMENT_INSTANCE_ID` still pointed at the
terminated instance. The variable was removed and the workflow below no
longer sends SSM commands, so this failure mode cannot recur. Note for
aws-infra: its `main/dev` root still declares `aws_instance.relay_host`, so
the next Terraform apply would try to recreate the host — that drift belongs
to aws-infra, not to this repo.

Recovery evidence checked on 2026-10-23:

- [Failed development run 39761744485](https://github.com/DataTalksClub/relay/actions/runs/39761744485)
  passed AWS credential setup, then failed `SendCommand` at
  `2026-10-22T10:18:37Z`. Its deploy log records the terminated instance,
  account `387546586013`, and `eu-west-1`, consistent with the cutover
  history above rather than an account or region mismatch.
- Commit `74ddb69ed6162bcc51327f1e6b67166f93085731` removed the SSM calls.
  The resulting [Deploy Relay Development run 39765630943](https://github.com/DataTalksClub/relay/actions/runs/39765630943)
  passed both tests and public development health verification. This was a
  health gate; image delivery was separately verified by the successful
  [Coolify run 39765630710](https://github.com/DataTalksClub/relay/actions/runs/39765630710)
  for the same commit.
- Commit `410bb4fd97783990d8cb3945511e4ddff3d408e7` consolidated delivery
  and development health verification into `deploy-dev.yml` and deleted
  `deploy-development.yml`. The current development workflow uses Coolify
  secrets and contains no AWS credential setup, instance variable, or SSM
  command. It does not require access to the retired AWS host.

The old sandbox host `relay.dtcdev.click` (`i-03b7cd5de0a10a889`, sandbox
account `817685572750`) had its push-to-main auto-deploy retired on
2026-10-05 during the dtcdev→Relay transfer (the failed run `37253575983`
stays preserved as the record of why). That run's `InvalidInstanceId` is
historical evidence about the SSM target at that moment, not a statement
that the host is stopped: the same unchanged instance was later
independently observed healthy and serving `relay.dtcdev.click`. The manual
dispatch of `Deploy Relay Sandbox` remains, so any use of the retired
auto-deploy is a conscious choice. The sandbox sections below describe that
retired deployment surface.

## Development deployment

The `Deploy Relay Dev (Contabo)` workflow in
[`.github/workflows/deploy-dev.yml`](../.github/workflows/deploy-dev.yml)
runs the full test gate, builds the release image, applies
[`deploy/coolify/docker-compose.dev.yml`](../deploy/coolify/docker-compose.dev.yml)
to the DEV service, and verifies the development entry point. Push to
`main` (ignoring `docs/**` and `*.md`) and manual
`workflow_dispatch` both trigger it; development and production deploy runs
serialize together in the `relay-deploy` concurrency group and never cancel
each other.

| Aspect | Value |
|---|---|
| Delivery | `Deploy Relay Dev (Contabo)` workflow (GHA → GHCR → Coolify deploy API) |
| Public entry | `https://dev.relay.datatalks.club` served by the Contabo host |
| Release gate | Coolify `running:healthy` + `https://dev.relay.datatalks.club/health/ready` |
| Proven-release record | `dev-release` artifact (`image_tag`, `source_sha`, `dev_run_id`) |

The workflow needs no AWS credentials; it uses the `development` GitHub
environment and the `COOLIFY_RELAY_DEV_SERVICE_UUID` secret.

Relay exposes `/health/live` as a DB-free process liveness check and
`/health/ready` as the DB-backed readiness check. The rolling-web sidecar,
Traefik service labels, and their probe URL are maintained in the separate
[machine-management rolling-web deployment](https://github.com/alexeygrigorev/machine-management/blob/main/deployments/coolify-rolling-web.md).
Changes to that routing and probe configuration belong with the shared
rolling-web infrastructure owner.

### Migration startup gate

The release image runs `scripts/container-entrypoint.sh` before every role's
command, including web, database workers, scheduler, and callback dispatchers.
It runs `python /app/manage.py migrate_before_start` and only executes the
application command after migrations succeed. A migration failure exits the
container before new web code can serve or new workers can consume tasks.
Container restarts run the gate again. Do not override the image entrypoint
in service definitions.

`migrate_before_start` holds a PostgreSQL session advisory lock while applying
migrations, so containers starting together wait for one migration runner.
The lock is released after success or failure (and PostgreSQL releases it if
the connection dies). Each waiting container checks/applies migrations itself
before starting. SQLite development/test environments run migrations without
the PostgreSQL lock. Schema changes must still support any older containers
that remain running during a rolling deployment.

## Production promotion

The `Deploy Relay Prod (Contabo)` workflow in
[`.github/workflows/deploy-prod.yml`](../.github/workflows/deploy-prod.yml)
is `workflow_dispatch` only (`confirm_production: true`, optional
`image_tag`). It resolves the tag to a dev-proven release — the
`dev-release` artifact of a successful deploy-dev run on main — refuses any
tag no successful DEV run proved, applies
[`deploy/coolify/docker-compose.staging.yml`](../deploy/coolify/docker-compose.staging.yml)
to the prod service through the `production` GitHub environment (required
reviewer), and verifies `https://relay.datatalks.club/health/ready`.
The `production` environment requires review by `alexeygrigorev`, does not
allow admins to bypass the review (`can_admins_bypass: false`), and permits
the dispatcher to approve their own run (`prevent_self_review: false`;
single-owner repo — the approval step itself remains mandatory and a dispatch
never promotes without it). Branch policy limits deploys to `main`.
The retired `Deploy Relay Development` SSM/health-poll workflow
(`deploy-development.yml`) was deleted; its health-gate role is absorbed by
deploy-dev.yml. The Coolify workflows verify their own entry point after
each deploy.

### Email layouts are CLI-owned

Operators publish layouts through `relay layout --set-file`. Deploy preflight
checks database identity, ownership and migrations. An email that requires an
unpublished layout reports `MissingEmailLayout` at render time. Operators can
run `manage.py check_client_contracts` separately to diagnose missing layouts
and webhook settings.

The host runner probes `db_preflight --help` with no database network. It
requires the `--layout-policy {read-only}` option and the schema-only capability
before running preflight with database access. This rejects both images that
rewrote published layouts and images that blocked deployment on missing
client configuration. Install the current runner as
`/usr/local/sbin/relay-db-preflight` on contabo-b before deploying this change
([installation details](database-ownership.md#host-runner-installation-and-credentials)).
The production workflow also rejects images that predate CLI-owned layouts
before asking for production approval. Rollbacks require an image with
schema-only preflight.

### PgBouncer rollout and application rollback

The normal production workflow checks out the selected release's Compose
template. On an application rollback to a template that predates PgBouncer
and the PostgreSQL connection monitor, it retains both live definitions
only when they match the workflow's trusted sidecar configuration, including
the network and observation command. It checks both actual sidecar containers
against their saved image tags, registry digests and health before applying
the plan. It leaves the public rolling application's pool settings in place.
The application containers get the earlier release's commands and routing.
The earlier release below predates the PgBouncer settings in Django and uses
the direct database URL. The public follower continues to use the normal
tag-based rolling switch.

Use these exact inputs to select the releases for the December 15 rollout.
Dispatch is subject to the production reviewer and the separate maintenance
gate below.

| Input | Forward | Application rollback |
|---|---|---|
| `image_tag` | `20261215-030305-84c6e24` | `20261214-101131-59a2c04` |
| `dev_run_id` | [49450540328](https://github.com/DataTalksClub/relay/actions/runs/49450540328) | [49260705531](https://github.com/DataTalksClub/relay/actions/runs/49260705531) |
| `expected_image_digest` | `sha256:47b384f06de53fed13f6c61d6e68e67f20b00fcb8037420ef94343101740ed89` | `sha256:9dfdf4969feee4a64336fb96116ce9f48a4eb458513a62265d8c00a6e02cad55` |

The forward plan has 35 services at the candidate digest. The rollback plan
has 33 application services at the prior digest and two sidecars at the
candidate digest. The release guard still rejects unknown live service names
and web configuration drift. The runtime gate requires the exact planned
service set, new and healthy containers with their per-service image digests,
and the public tag and source SHA. For the rolling app, confirm the actual
public container digest independently as part of the production readback.
Both the Compose web and public rolling web used the rollback digest during
the December 15 read-only inspection.

The release workflow configures the connection monitor to call
`monitor_postgres_connections --once` on each sample. That command prints
utilization and returns before alert evaluation, including above 80%. The
monitor gets no SMTP mount or configuration. To validate on development
without a monitor container, execute that same command in the already
running development web container. It reads shared PostgreSQL statistics
through the development DSN. The operator owns the internal test message.

#### Maintenance gate for the three exited components

[Run 49452824619](https://github.com/DataTalksClub/relay/actions/runs/49452824619)
was rejected by the Compose guard before applying the release. The stored
production source contains image-only entries for `provider-events-worker-4`,
`provider-events-worker-5`, and `provider-events-worker-6` at
`20261212-192539-348463b`. All three containers are exited. Their Coolify
components are already excluded from aggregate status and have no domain.
`provider-events-worker`, `provider-events-worker-2`, and
`provider-events-worker-3` are the running consumers.

On 2026-12-15, an isolated VM passed the save and restore trial on Coolify
v4.4.7 at the installed controller image digest
`sha256:df5d62a743dd0a786cb604a9550243ef5ca04f610056852aff8b69faa9a06698`.
Fixture `qvv1kc2xknympfj6ge41dnnb` used three exited image-only Alpine
containers and a single healthy HTTP service with a synthetic environment
binding and named volume. It used Docker Engine 29.1.3 and Compose 2.40.3.
The HTTP probe ran on guest loopback. The VM, its Docker resources, and
its disk and SSH keys were removed after the trial. The trial used only
fixture resources and sent no mail.

- Saving via `PATCH /api/v1/services/{uuid}` with base64-encoded
  `docker_compose_raw` and `instant_deploy: false` removed exactly the three
  definitions from Source and from the generated Deployable Compose in
  Coolify. It retained the component rows and UUIDs, status exclusions,
  domain settings, environment and storage bindings, and all four Docker
  container IDs. The three Coolify components still reported exited, and
  the server-side Compose file and all three exited Docker rows stayed in
  place. Saving the original Source bytes through the same
  endpoint restored both exports byte-for-byte, with the same component
  and container identities. The restored Source and Deployable SHA-256
  fingerprints were `369bffa2add0e0d57b0a6614e6292e74cf4fe38b6f5dccb3c048a8436f82d959`
  and `4ed0759314da92b4ff050736012246ccfab84d14176931fe4d35cae4a7aeecad`.
- Coolify's [service deployment action](https://github.com/coollabsio/coolify/blob/v4.4.7/app/Actions/Service/StartService.php),
  dispatched with `instant_deploy: true`, used `--remove-orphans --force-recreate`.
  It removed the three exited containers and replaced the HTTP container.
  Restoring Source recovered both Compose exports. The subsequent deployment
  recreated all four containers under new Docker IDs. The loopback probe
  sampled eight failed requests during omission and twelve during rollback.
  That measures interruption in the single-container fixture and leaves
  production public traffic and PgBouncer behavior to the production gate.
- A separate fixture trial removed only the three inspected exited Docker
  IDs using non-forced `docker container rm`. The running service retained its
  ID, health, and volume, with 17 successful loopback probes and zero
  failures during the operation and save-only Source restore. Restoring
  Source left the deleted runtime rows absent. Force recreation and orphan
  reconciliation are unnecessary for a configuration round trip or for
  removing those exact exited containers.

The first production change requires separate owner approval for a **save-only
omission** in `relay-staging` (`fjnzwomg8n42lztloo34just`). Before the write,
privately export the exact Source and Deployable bytes and fingerprints.
Inventory component UUIDs, exclusions, domains, environment and storage
bindings, all running IDs and health, and the digest and readiness SHA of
the public rolling web. Confirm the three image-only entries are still the
only extras. Re-resolve the full Docker IDs in the target Compose project
and verify workers 4, 5, and 6 match baseline prefixes `40b3033623eb`,
`d0986dcf47bb`, and `0a7576cc946d`, respectively, and are still exited
with code 0, unmounted, domainless, and excluded. Verify the three live
provider-event consumers are healthy. Stop for drift before writing.

Save the omission with `instant_deploy: false`. Read both exports back,
confirm exactly those three omissions, and repeat the component, runtime,
and public checks. Use the saved original Source as the revert point. If
readback differs beyond the expected omissions, restore the original
Source through a save-only PATCH and verify both byte hashes and the
bindings. The strict release runtime gate still rejects the three old
Docker rows after a save-only change. Any removal requires separate
approval and another exact-ID, state, and mount check. The fixture
demonstrated scoped Docker removal while retaining the Coolify component
records. A config rollback cannot recreate deleted Docker IDs. A new
production release still requires its reviewer and the guarded forward and
rollback workflow above.

### Scoped transactional template rehearsals

Set `TRANSACTIONAL_TEST_SEND_SCOPED_ALLOWLIST` as a production runtime
environment variable on the public Coolify rolling web application before
promoting the release. It defaults to an empty object. Scope grants by the
client's numeric ID, with one published template version and mailbox per grant.

```json
{"42":{"email":"staff@example.com","template_key":"event-registration","template_version":2,"grant_id":"7d8406dd-70cc-4fb9-93c0-7eea8c315850"}}
```

Keep the grant UUID fixed for the same rehearsal so a retry can reuse the
existing message receipt. Remove the runtime grant after the rehearsal. See
[Test Send a Template](api.md#test-send-a-template) for the operator route and
the no-delivery validation request.

### Retired AWS EC2/SSM development path (record)

Until 2026-10-22 the host below served development. It is kept
as a record only: the instance was terminated during the Contabo cutover and
`Deploy Relay Development` no longer uses it.

| Aspect | Value (retired) |
|---|---|
| Region | `eu-west-1` |
| Account | `387546586013` (main) |
| Host | one private `t4g.micro` ARM64 instance in the website VPC, reached through SSM (`i-0a3d2851cb906dc69`, terminated 2026-10-22) |
| Public entry | `https://dev.relay.datatalks.club` behind the dev CloudFront/ALB path on port 8000 |
| Database | shared dev RDS Postgres `dtc_relay_dev` via `RELAY_DATABASE_URL_SECRET_ARN` |
| Queues | one dev-owned pair, `ses-webhooks` and its DLQ; no sandbox queue drains |
| Logs | CloudWatch group `/relay/dev/host` |
| Secrets | Secrets Manager containers only; the deploy never populates values |

The retired deploy assumed the role in the `RELAY_DEPLOYMENT_DEPLOY_ROLE_ARN`
repository variable through the `development` GitHub environment and sent
one SSM command to `RELAY_DEVELOPMENT_INSTANCE_ID` (since removed).

The retired host checked out the exact `GITHUB_SHA` and ran
`scripts/deploy_relay_sandbox.sh --environment development <sha>`. The
development branch of that script:

- fetches `SECRET_KEY` and `DATABASE_URL` from Secrets Manager and fails
  loudly if either is missing;
- pins `ALLOWED_HOSTS` and `CSRF_TRUSTED_ORIGINS` to
  `dev.relay.datatalks.club` (dev `infrastructure.env` does not carry them);
  `PUBLIC_BASE_URL`, `DEFAULT_FROM_EMAIL` (`relay-dev@datatalks.club`),
  `AWS_SES_*` and `RELAY_EMAIL_SEND_ROLE_ARN` flow from
  `infrastructure.env`;
- also adds the private in-VPC API host to `ALLOWED_HOSTS` when
  `infrastructure.env` exports a `RELAY_INTERNAL_URL` key — the DTC website
  calls Relay at that URL (`aws-infra main/dev` `website_service.tf` sets the
  website's `RELAY_BASE_URL` to it), and Django would see that hostname as
  the request Host. Current `main/dev` exports the key
  (`http://relay-dev.website.internal:8000`), so the website's private calls
  are allowed; if the key is ever absent, only the public hostname stays
  allowed. The value is never wildcarded; host names only;
- starts no PostgreSQL and no Caddy: gunicorn binds `0.0.0.0:8000` for the
  shared ALB target, and public TLS terminates on the CloudFront/ALB path;
- gives every container an explicit `--memory` limit (the production limits
  table) because the host has 1 GiB plus 2 GB swap;
- drains only the dev-owned `ses-webhooks` queue; no `inbound-email` and no
  `relay-sandbox-*` drains;
- provisions the `datatalksclub`/`dtc-courses` client scope and registers the
  generated `RELAY_BOOTSTRAP_API_KEY` as `development-deployment`, without
  setting client senders;
- never writes `RELAY_DRY_RUN` — the variable stays operator-owned, and no
  email may be exercised on the development host. Enforced dry-run
  (relay#43) must be on the deployed head before any development worker
  starts.

The retired release gate was: `/health/ready` answers, every
required container runs, and a `system.echo` task completes through the
worker. The retired workflow then polled
`https://dev.relay.datatalks.club/health/ready` from outside.

### First-deploy operator follow-up (website client)

The first development deploy only proves the host serves and the worker
drains. The dev website (`https://dev.datatalks.club`) becomes a working
Relay client only after these out-of-band steps — secret values are never
printed, committed, or pasted into chat:

1. The deploy generated `RELAY_BOOTSTRAP_API_KEY` into the host-only
   `/etc/relay/runtime.env` (mode `0600`) and registered it as the
   `development-deployment` key. Copy that value into the dev website's
   `website-dev/integrations` secret (`RELAY_API_KEY` JSON key), following
   the production tenant pattern
   (`scripts/provision_production_tenant.sh`). Alternatively, provision the
   already-shared key into the dev database with
   `provision_client_api_key --organization datatalksclub --client
   dtc-courses --name <name> --raw-key-env <env>`; either way, exactly one
   key value must match on both sides.
2. On the dev host, `deploy_relay_sandbox.sh --environment development`
   runs `set_client_webhook_contract` to set `relay_webhook_allowed_origins`
   to `https://dev.datatalks.club`. If the webhook signing secret also needs
   to be set or rotated from an environment variable (never printed), run:
   `python manage.py set_client_webhook_contract dtc-courses --organization datatalksclub --origin https://dev.datatalks.club --signing-secret-env <ENV_VAR>`
   (and `--check` to verify the origin allowlist is non-empty).
   `relay_webhook_signing_secret` must equal the website's `RELAY_WEBHOOK_SECRET`.
3. Verify in-VPC before touching the website deploy:
   `GET http://relay-dev.website.internal:8000/api/schedules` with the
   website key answers `200` (any `origin_not_allowed` /
   `origin_not_configured` / `401` here is a client-row problem, not a
   host problem: `origin_not_configured` means the client's webhook
   origin allowlist was never provisioned, `origin_not_allowed` means
   the URL's origin is not on the provisioned list).
4. Only then run the website `Deploy Dev` with an empty
   `confirm_dev_schema_reset` — its `sync_relay_schedules` gate must stay
   enabled and green; never skip it silently.

### Roll back the development host

Pick a known-good commit, then dispatch `Deploy Relay Development` for that
ref (or run the same script through SSM):

```bash
git -C /opt/relay fetch origin <commit>
git -C /opt/relay checkout --force <commit>
bash /opt/relay/scripts/deploy_relay_sandbox.sh --environment development <commit>
```

## Sandbox deployment (retired)

Relay runs at `https://relay.dtcdev.click` in AWS sandbox account
`817685572750` in `eu-west-1`, and we keep its Terraform in
`DataTalksClub/aws-infra/sandbox/relay`.

## Operator sign-in

Shared Cognito login is the only way into `/admin/` and the operator UI. There
is no local password form and no address allowlist on a deployed host: every
operator arrives through the identity provider, and the callback creates the
Django user without a usable password. If the identity provider is unreachable,
recovery is a shell on the host, not a login page.

Each deployment therefore has to name its own pool and hostname. The host
environment must set `AUTH_BASE_URL`, `AUTH_CLIENT_ID`, `AUTH_CALLBACK_URL`
and `AUTH_ISSUER`; Django refuses to start with `DEBUG=False` and any of them
missing. `AUTH_CALLBACK_URL` is `https://<this host>/auth/callback` and the
user pool client must list it as an allowed redirect URI, or sign-in stops at
the provider. `AUTH_LOGOUT_URL` and `AUTH_JWKS_URL` are optional. On Coolify
(dev/prod) these live in the service environment, not in this repo; the legacy
sandbox EC2 path below writes them into `/etc/relay/runtime.env` instead.

## Release checks

The GitHub Actions workflow deploys a commit only after lint, migrations,
Django checks and the full test suite pass. It finds the EC2 host by its
`Name=relay-sandbox-web` tag, checks that the instance is running and its SSM
agent is Online, then sends it one SSM command. Set the repository variable
`RELAY_SANDBOX_INSTANCE_ID` only to pin a specific instance.

The host builds one image and starts these containers:

- `relay-postgres`
- `relay-web`
- `relay-worker`
- `relay-scheduler`
- `relay-ses-ingress`
- `relay-inbound-ingress`
- `relay-cmp-callbacks`
- `relay-recipient-imports`
- `relay-caddy`

The deploy script checks every container, calls `/health/ready`, submits a
`system.echo` task and waits for the worker to finish it. A missing or broken
worker therefore fails the release.

## Check the host

Use Systems Manager instead of SSH:

```bash
instance_id=$(aws ec2 describe-instances \
  --region eu-west-1 \
  --filters Name=tag:Name,Values=relay-sandbox-web Name=instance-state-name,Values=running \
  --query 'Reservations[].Instances[].InstanceId' --output text)
aws ssm start-session --region eu-west-1 --target "$instance_id"
```

List the running release:

```bash
docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
git -C /opt/relay rev-parse HEAD
curl -fsS https://relay.dtcdev.click/health/ready
```

Docker sends each container's logs to the `/relay/sandbox/host` CloudWatch log
group.

Read recent logs on the host:

```bash
docker logs --since 15m relay-web
docker logs --since 15m relay-worker
docker logs --since 15m relay-scheduler
```

## Persistent and secret data

The encrypted EBS volume stores Postgres under `/var/lib/relay/postgres` and
Caddy state under `/var/lib/relay/caddy-data`. Replacing an application
container doesn't remove either directory.

The host creates `/etc/relay/runtime.env` once with mode `0600`. It contains the
Django secret, Postgres password, status token and sandbox client API key. The
deploy script reuses that file and never prints its values.

Terraform writes non-secret AWS resource names and the task-scoped email IAM
role ARN to `/etc/relay/infrastructure.env`.

## Roll back

Pick a known-good commit from the Relay repository, then run the same deploy
script through SSM:

```bash
git -C /opt/relay fetch origin <commit>
git -C /opt/relay checkout --force <commit>
bash /opt/relay/scripts/deploy_relay_sandbox.sh <commit>
```

Don't delete `/var/lib/relay/postgres` during a rollback. Ask for a database
restore decision if a migration changed data incompatibly.

## Verify email before moving a client

Confirm the shared sending identity in `us-east-1`, the inbound identity in
`eu-west-1`, and Relay's task role before sending:

```bash
aws sesv2 get-email-identity \
  --region us-east-1 \
  --email-identity dtcdev.click

aws sesv2 get-email-identity \
  --region eu-west-1 \
  --email-identity inbound.relay.dtcdev.click

aws iam get-role --role-name relay-sandbox-email-send
```

Relay uses `relay@dtcdev.click` as its default sender, while the `dtc-courses`
client uses the `courses` sender ID, which resolves to
`courses@dtcdev.click`.

Submit an email and wait for the transactional message to reach `sent`. Then
confirm the SES event reaches `relay-sandbox-ses-webhooks` and drains without a
DLQ message before you update a client to use Relay.

## SES outcome monitoring

The scheduler's AWS runtime identity needs `cloudwatch:GetMetricStatistics`.
The additive policy is [deploy/aws/relay-ses-monitor-policy.json](../deploy/aws/relay-ses-monitor-policy.json).
CloudWatch metric reads require `Resource: "*"`; this grants no write access.
The SNS guard compares exact IDs from durable provider-ingress tasks with
provider events and SES audits for its configured topic. Both sides use the
same SNS envelope timestamp over a minute-aligned 30-minute window ending two
minutes ago. CloudWatch publication counts remain diagnostic context because
their service-clock buckets need not match the envelope timestamp. An aggregate
count difference alone cannot page. Rows persisted after the window end still
count, and unrelated IDs cannot hide loss. Preserve task-result retention longer
than the monitoring and confirmation interval.
A first gap sighting only logs
`relay_ses_gap_pending`; the page fires only if the gap is still present
after `RELAY_SNS_GAP_CONFIRM_MINUTES` (default 5, `force` bypasses it).
Confirmation rechecks the same fixed window, allowing late persistence to
settle while preventing new traffic or window movement from masking loss.
Query failures preserve the pending window and are logged as
`ses_monitor_cloudwatch_query_failed`; a failed query is not a successful guard check.
Before durable ingress, separate checks page SNS terminal delivery failures,
nonempty SES DLQ depth, and a source backlog whose oldest-message age is at least
five minutes. They use the existing runtime `cloudwatch:GetMetricStatistics`
and `sqs:GetQueueAttributes` permissions; no queue receives/deletes are needed.
SQS depth attributes are approximate, so a nonempty SES DLQ pages only when a
guard run at least `RELAY_SES_DLQ_CONFIRM_SECONDS` (default 60) after the first
sighting still reads it nonempty; the first sighting logs
`relay_ses_dlq_pending` and an empty re-read logs `relay_ses_dlq_unconfirmed`.
Nothing consumes the DLQ, so a real dead letter still pages one interval later;
`force` bypasses the confirmation.
Pages carry the emitting container, immutable image tag, and source SHA.

Outcome gaps use the send timestamp (creation time only for legacy rows) and
require an SES message ID. Successful alerts create an
`monitor.ses_outcome_gap.reported` operator audit for each message and SES send ID.
These receipts survive restarts and deployments. A later send ID can alert
again; failed alert delivery leaves the incident eligible for retry. Message
row locks prevent concurrent checkers from sending the same incident.
`check_ses_delivery_gap --force` bypasses the SNS cooldown, but preserves
outcome receipts. An existing confirmed alert can be backfilled as an audit
with its original send ID, delivery time and evidence; this does not invent
a delivery or bounce outcome. SMTP acceptance followed by a database failure
can still repeat an alert because the two systems do not share a transaction.

SES `DeliveryDelay` is evidence of an ongoing attempt. It is not a terminal
bounce. A final transactional `Bounce`, including a transient bounce after
retry expiration, ends the message in `bounced`; only a permanent bounce
suppresses the contact. See [SES notification semantics](https://docs.aws.amazon.com/ses/latest/dg/notification-contents.html).


## Emergency stop for a running campaign

To stop one running or queued campaign, use the campaign's numeric ID from
its detail page or a verified external key. The halt is stored on the campaign
and checked by every worker before its next SES call. In-flight calls can
finish. Workers continue processing other campaigns.

1. **On the server**, run this inside an existing Relay app container. This
   also works when the public API is timing out, provided the database is
   reachable.
   ```bash
   python manage.py emergency_stop <campaign_id_or_external_key>
   ```
   Add `--pause` to allow resuming the campaign. Use `--all` only when every
   running or queued campaign must halt.
2. **CLI:** `datamailer operator campaigns stop <external_key> --confirm` (or `pause`).
3. **Web UI:** Open the campaign detail page and click **Stop** (or **Pause**).

For planned worker maintenance, check that the shared campaign queue has no
running or runnable batches before stopping replicas. Keep the Compose stop
budget of 40 seconds so Relay has its configured 25 seconds to drain in-flight
sends and time to finalize outcomes and requeue pending recipients. A manual
`docker stop -t 3` overrides that budget. During Weekly #308 on 2026-12-21,
that override stopped seven campaign workers mid-send. Docker issued SIGKILL
when the three-second window expired. An exit code of 137 records SIGKILL.
Confirm its cause using the Docker daemon and host kernel journals, plus
cgroup memory events when available.


## Campaign capacity and PostgreSQL headroom

The eight campaign workers each have 1 CPU / 1 GiB, 30 sender threads at 240/s and a
process-wide psycopg pool capped at **six PgBouncer client sockets**, including the
main worker and task heartbeat. Sender threads return their checkout before
SES network calls and limiter sleeps. This caps all eight workers at 48 client
sockets with up to 240 sender threads. The provider-events
lane is capped at 3 consumers (down from 6): with pg-relay at 100 slots, six
replicas left no headroom mid-send. The single speed knob is
`RELAY_CAMPAIGN_SEND_RATE_PER_SECOND` (default 240/s, below the SES 250/s
limit): it drives both the limiter budget and the per-worker concurrency, and
the retired `RELAY_SES_MAX_SEND_RATE` / stale `CONCURRENCY=32` exports can no
longer cap it from below. These are CPU limits,
not reserved cores. Idle pool sockets shrink after 30 seconds. Deployments
without `RELAY_DB_POOL_MAX_SIZE` retain
the twelve-thread safety cap. Never increase threads on an unpooled deployment.
Batch logs separate recipient claim SQL and checkout from campaign gate wait,
checkout and query time. Only the thread that reads campaign state records gate
checkout and query time. Threads sharing the result record their own wait.

`RELAY_DB_POOL_MAX_SIZE` is validated between 3 and 6; pooling sets
`CONN_MAX_AGE=0` as required by Django. Never return a checkout inside an atomic
transaction. The campaign send gate, recipient claims, suppression checks,
unknown-outcome handling and fail-closed shared SES limiter remain in force.

The Coolify templates run PgBouncer in transaction mode on the private
Docker network. Production has five web and 19 worker PostgreSQL sessions;
dev has two web and five worker sessions on the same PostgreSQL instance.
The cap across the two poolers is 31. The connection monitor reserves one
ordinary direct session when connected. Preflight, startup migrations,
exporters, and maintenance also connect directly and need headroom.

`DATABASE_URL` remains the direct PostgreSQL DSN. The compose service
environment routes regular Django traffic to PgBouncer. The web alias keeps
the 2s lock and 15s statement timeouts on its own backend sessions. Production
promotion also sets the web pool on the public rolling application, which
shares the Coolify Docker network with the service stack. Django
disables automatic preparation and named cursors on the pooled path.
Administrative migration commands take session advisory locks on the direct
connection. Keep session-specific SQL out of pooled runtime code.

A service deploy recreates `relay-pgbouncer-prod` while the public rolling web
keeps serving. On 2027-01-01 the pooler was away from 17:30:24Z to 17:31:15Z
and the web answered 503 `database_unavailable` (11 requests, including
`/api/transactional/send` and `/api/tasks`). The web pool (`relay_web`) now
connects directly to PostgreSQL, with the same lock and statement timeouts,
while the pooler refuses connections, and returns to it within 60 seconds. It
logs `relay_pgbouncer_unreachable_using_direct_database`. Workers have no
fallback; they restart in the same deploy. The fallback protects a deploy only
when the web release already serving includes it.

The connection monitor samples the shared instance in observation mode.
Use `python manage.py monitor_postgres_connections --once` to print its live
count. The production release workflow uses that command for every sample.

For a live capacity proof, run `scripts/campaign_dev_load.py` through Django's
shell with a fresh `RELAY_LOAD_RUN` label and `RELAY_LOAD_COUNT` (100–20000).
The default (`RELAY_LOAD_MODE=simulator`) creates a separate client/audience/campaign
and only queues generated `success+<run>-...@simulator.amazonses.com` destinations,
rechecked from persisted recipients. It refuses a busy campaign queue and never
accepts existing campaign/list IDs. It reports wall and steady-state rates plus
100 ms sampled PostgreSQL connection peaks. Simulator sends exercise the real SES
sender at the account's max rate without consuming quota or reaching Dapier.
The legacy `RELAY_LOAD_MODE=dev` path (`dev+relay131k-…@dtcdev.click`) additionally
requires `RELAY_LOAD_ALLOW_NON_SIMULATOR=1`; Dapier processes that domain, so it
is for separately approved runs only. Never change AISHL campaigns 253/254 for this proof.
For a lightweight sender check without DB rows, use
`uv run python scripts/ses_send_speed.py --count 50 --sender <verified-sender>`
(simulator-only by default; `--allow-non-simulator` is the explicit override).
