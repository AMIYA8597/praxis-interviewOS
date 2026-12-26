# PRAXIS Backend Deployment

This document covers the three production Docker images, the Cloud Build CI/CD pipeline,
GCP infrastructure topology, and operational guidance for deployments.

---

## 1. Docker Images

Three images are maintained in `docker/`. All use Python 3.11.11-slim, multi-stage builds,
`requirements-lock.txt` for deterministic dependencies, and run as the non-root `praxis`
user.

| Image | Dockerfile | Serves | Port |
|---|---|---|---|
| `praxis-api` | `docker/Dockerfile.api` | FastAPI REST API | 8000 |
| `praxis-realtime` | `docker/Dockerfile.realtime` | WebSocket / realtime audio | 8080 |
| `praxis-worker` | `docker/Dockerfile.worker` | ARQ task queue workers | — |

### Build stages (all three images)

1. **deps** — Install build tools, copy `requirements-lock.txt`, create venv, install all deps.
2. **source** — Copy `packages/`, application code, install as editable packages.
3. **production** — Runtime-only system packages, copy venv + source from prior stages,
   drop to `praxis` user.

The build context is the repository root (required because `backend/` depends on
`packages/config` and `packages/ai-gateway`).

### Image-specific notes

**praxis-api** (`docker/Dockerfile.api`):
- Includes `tesseract-ocr` for document parsing.
- CMD: `uvicorn backend.app.main:app --workers 1 --timeout-graceful-shutdown 30`
- HEALTHCHECK: `GET /health` every 30s, 60s start period.

**praxis-realtime** (`docker/Dockerfile.realtime`):
- Includes `torch==2.5.1+cpu`, `torchaudio`, `faster-whisper==1.1.0`, `silero-vad==5.1.2`,
  `onnxruntime==1.20.1`, `librosa`, `ffmpeg`.
- Does NOT include `sounddevice`/`pyaudio` — the server receives audio bytes from clients,
  it does not capture audio locally.
- Models baked at build time to avoid cold-start downloads:
  `WhisperModel('base.en', ...)` and `silero_vad.load_silero_vad()` run during `docker build`.
- `cpu_idle = false` in Terraform: realtime instances stay warm for low audio latency.

**praxis-worker** (`docker/Dockerfile.worker`):
- Includes `sentence-transformers==3.3.1` and `torch==2.5.1+cpu` for local embeddings.
- Includes `tesseract-ocr` for document parsing.
- No HTTP server; connects to Redis and runs ARQ worker loop.

---

## 2. Cloud Build CI/CD

Pipeline: `cloudbuild.yaml` (repository root). Triggered on push to `main`.

### Substitutions

| Variable | Description | Example |
|---|---|---|
| `_REGION` | GCP region | `us-central1` |
| `_REGISTRY` | Artifact Registry path | `us-central1-docker.pkg.dev/${PROJECT_ID}/praxis` |
| `_IMAGE_TAG` | Image tag | `${SHORT_SHA}` (git short SHA) |
| `_STAGING_API_URL` | Staging health check URL | Set by Cloud Build trigger |

### Pipeline steps

1. **build-api, build-realtime, build-worker** — Parallel builds using `--cache-from :latest`.
2. **push-api, push-realtime, push-worker** — Push tagged images to Artifact Registry.
3. **deploy-staging-api/realtime/worker** — `gcloud run deploy` to `praxis-staging` project.
4. **staging-smoke-test** — `GET ${STAGING_API_URL}/health` must return HTTP 200.
5. **tag-latest** — Tags all three images as `:latest` after smoke test passes.

Machine: `E2_HIGHCPU_8`. Timeout: 3600s. Logging: `CLOUD_LOGGING_ONLY`.

---

## 3. GCP Infrastructure (Terraform)

Source: `infra/gcp/main.tf`. Not yet provisioned — all infrastructure is defined but
GCP projects have not been created. See capability matrix for verification status.

### Services provisioned

| Resource | Type | Notes |
|---|---|---|
| VPC | `google_compute_network` | Per-environment private network |
| Serverless VPC connector | `google_vpc_access_connector` | Cloud Run → Redis private access |
| Memorystore Redis | `google_redis_instance` | REDIS_7_2, BASIC tier, 1GB default |
| Artifact Registry | `google_artifact_registry_repository` | Docker format, shared across environments |
| Cloud Run API | `google_cloud_run_v2_service` | Internal LB ingress |
| Cloud Run Realtime | `google_cloud_run_v2_service` | Internal LB ingress, 3600s timeout |
| Global HTTPS LB | URL map + NEG + SSL cert | api.domain → API, realtime.domain → Realtime |
| Cloud Armor | `google_compute_security_policy` | Rate limit 100 req/60s/IP, SQLi + XSS rules |
| Secret Manager | (referenced in containers) | All secrets as env vars |
| IAM service accounts | Per-service + deployer | Least-privilege bindings |
| Workload Identity | GitHub Actions OIDC | No long-lived key files |

### Cloud Run scaling parameters (Terraform defaults)

| Service | Min instances | Max instances | CPU | Memory | Notes |
|---|---|---|---|---|---|
| praxis-api | 1 | 10 | 1000m | 512Mi | `cpu_idle = true` |
| praxis-realtime | 1 | 5 | 2000m | 2Gi | `cpu_idle = false` (always-on) |
| praxis-worker | Not in Terraform yet | — | — | — | Worker pool not yet defined in IaC |

### Database connection budget

Cloud Run can scale concurrently. Supabase enforces connection limits.

Formula: `max_instances × connections_per_instance × service_count ≤ Supabase pool size`

| Tier | Pool size |
|---|---|
| Supabase Free | 60 connections |
| Supabase Pro | 200 connections |

With Terraform defaults (api max=10, realtime max=5) and 2 connections per instance:
- API: 10 × 2 = 20
- Realtime: 5 × 2 = 10
- Worker (assumed 5 max): 5 × 2 = 10
- Total: ~40 — fits on Supabase Free tier with headroom.

If scaling to api max=20, realtime max=10, worker max=5:
- Total: 20×2 + 10×2 + 5×2 = 70 — requires Supabase Pro (200 connections).

**Recommendation**: use PgBouncer (Supabase built-in transaction pooler) to reduce
direct connection count before scaling beyond Free tier.

---

## 4. Environment Variables and Secrets

All secrets come from Secret Manager — no `.env` files in production.
Secrets are mounted as env vars in the Cloud Run container spec via `secret_key_ref`.

Secrets defined in `infra/gcp/main.tf`:

| Secret name | Used by | Purpose |
|---|---|---|
| `praxis-database-url` | api, realtime, worker | Supabase connection string |
| `praxis-redis-url` | api, realtime | Memorystore Redis URL |
| `praxis-supabase-url` | api | Supabase project URL for JWKS |
| `praxis-supabase-anon-key` | api | Supabase anon key |

Additional provider API keys (`GROQ_API_KEY`, `OPENAI_API_KEY`, etc.) should be added
as separate secrets and mounted identically.

### Code-execution sandbox (`praxis-sandbox`)

Outside development the API never runs candidate code itself; it sends it to the
`praxis-sandbox` Cloud Run service (`docker/Dockerfile.sandbox`). Every deploy path builds and
deploys it before the API and points the API at it: `scripts/deploy.sh`,
`scripts/deploy-cloudrun.sh`, `.github/workflows/deploy.yml` and `cloudbuild.yaml`
(`cloudbuild-build-images.yaml` builds the image).

**Access control: IAM, plus the shared secret as a second check.** The service is deployed with
`--no-allow-unauthenticated`, and only the API's runtime service account holds `roles/run.invoker`
on it. Cloud Run rejects every other caller with HTTP 403 before the request reaches the container.
The API fetches a Google ID token for its own service account from the metadata server (audience
`SANDBOX_ID_TOKEN_AUDIENCE`, the sandbox URL) and also sends `SANDBOX_SHARED_SECRET` as
`X-Sandbox-Token`. IAM is the access boundary, and the shared secret is defense in depth. Candidate
code cannot read the secret (see *Isolation of candidate code* below). Options not taken:

- `--ingress=internal`: the API would need Direct VPC egress with all traffic routed through a VPC,
  plus Cloud NAT for its internet egress (Supabase, Redis, LLM providers). The script-based
  deployment has no VPC.
- Public ingress with only the shared secret: anyone who extracts the secret could run code directly
  and bypass the API's authentication and rate limits.

**Runtime identity.** `praxis-sandbox-sa` holds no project roles, only `secretAccessor` on
`praxis-sandbox-shared-secret`. Candidate code has no network access and so cannot reach the metadata
server. Still, treat it as able to act as this account: the account must stay powerless. Never let the
sandbox run as the default compute service account.

**Isolation of candidate code.** Each run is a child process of the sandbox server, confined by the
kernel rather than by Python (details in `backend/app/sandbox_service.py`):

- It runs as the unprivileged `candidate` user (uid 10002): no capabilities, no supplementary
  groups, no home. The server runs as root only so that it can make that switch. Candidate code
  never runs as root, and without that user the service runs nothing.
- The server sets `PR_SET_DUMPABLE=0`. Its memory and `/proc/<pid>/environ`, which holds
  `SANDBOX_SHARED_SECRET`, are then closed to candidate code even at the same uid. As root they
  are closed to `candidate` anyway.
- A seccomp filter, installed with `no_new_privs`, makes `socket(2)` fail with EPERM for every
  address family and blocks io_uring. So the code has no network access, the metadata server
  included, whether it uses `socket`, `import _socket`, ctypes or another binary. The filter also
  denies ptrace, `process_vm_readv`/`writev`, `pidfd_getfd`, `unshare` and `setns`. AF_UNIX stream
  `socketpair(2)` still works, for asyncio.
- rlimits: 64 MiB of address space, no further processes or threads, 64 open files. Each run also
  has a wall-clock limit, a fresh empty working directory and a minimal environment.

At startup the service runs a probe through the same path. It refuses to start unless the probe
runs unprivileged, cannot open a socket or read the server's environment, and finds
`SANDBOX_SHARED_SECRET` in no readable `/proc/<pid>/environ`. When all of that holds, it logs
`sandbox_isolation_verified`. On Cloud Run, a revision
where the isolation does not hold therefore never becomes ready, and the previous revision keeps
serving. CI runs the isolation tests as an unprivileged user and as root, and runs
`scripts/check_sandbox_isolation.py` against the image. To check a deployment, look for the
`sandbox_isolation_verified` line in the sandbox's logs, or run the same script through an
authenticated proxy (needs `roles/run.invoker` on `praxis-sandbox`):

```bash
gcloud run services proxy praxis-sandbox --region=asia-south1 --port=8001 --project=PROJECT_ID &
SANDBOX_URL=http://localhost:8001 \
SANDBOX_SHARED_SECRET="$(gcloud secrets versions access latest --secret=praxis-sandbox-shared-secret --project=PROJECT_ID)" \
python3 scripts/check_sandbox_isolation.py
```

Not covered:

- A network-level block. An empty network namespace, or firewall rules for the candidate's uid,
  needs `CAP_SYS_ADMIN` or `CAP_NET_ADMIN`. Docker does not grant those by default, so neither
  docker-compose nor CI could use or test them, and Cloud Run does not document them. Routing the
  sandbox's egress into a VPC without NAT (Direct VPC egress, `--vpc-egress=all-traffic`) would block
  the internet but not the metadata server, and this deployment has no VPC. The seccomp filter
  blocks both.
- State left between runs on one instance. Candidate code can still write outside its working
  directory (`/tmp`, `/var/tmp`, `/dev/shm`, SysV IPC), and later runs on the same instance can
  read it, e.g. a hidden test's input saved by one run and printed by a later one.
- All runs share the `candidate` user. With `--concurrency=1` (Cloud Run) only one runs at a time.
  Under docker-compose, concurrent runs can see each other's files.
- Kernel attack surface beyond the filter is left to the platform: Docker's default seccomp
  profile, Cloud Run gen2's VM sandbox.
- Outside Linux (development on Windows or macOS) none of this applies.

**Limits.** 1 vCPU, 512 MiB, concurrency 1 (one candidate's code per instance and a full CPU for fair
time limits), min 0 / max 2 instances in staging and 0 / 5 in production, and a 30 s request timeout
(a run is capped at 10 s). It uses the gen2 execution environment, a full Linux kernel, so the
sandbox's rlimits, seccomp filter and uid switch behave as in CI. The first run after the sandbox
has scaled to zero includes a cold start of a second or two.

| Variable | Service | Value |
|---|---|---|
| `SANDBOX_SHARED_SECRET` | api, sandbox | Secret Manager `praxis-sandbox-shared-secret` |
| `SANDBOX_SERVICE_URL` | api | sandbox URL (set by the deploy paths) |
| `SANDBOX_ID_TOKEN_AUDIENCE` | api | sandbox URL (set by the deploy paths) |

**One-time setup**, per project: `bash scripts/setup-sandbox.sh` (`PROJECT_ID=...` to target another
project). It is idempotent, and `scripts/deploy.sh` and `scripts/deploy-cloudrun.sh` run it every time.
It needs an account that can manage service accounts, secrets and IAM (e.g. Owner), and it:

1. creates the service account `praxis-sandbox-sa`, and fails if it holds any project role;
2. creates the secret `praxis-sandbox-shared-secret` with a random value (never printed; an existing
   secret is kept);
3. grants `roles/secretmanager.secretAccessor` on that secret to `praxis-sandbox-sa` and to the API's
   runtime service account (the default compute service account for the script-based deploys);
4. grants `roles/run.invoker` on `praxis-sandbox` to the API's runtime service account, once the
   service exists. The deploy scripts also do this right after deploying the sandbox.

For `.github/workflows/deploy.yml`, the deployer (`roles/run.developer`) cannot change IAM. Run the
setup once with an admin account. After the first workflow run creates the sandbox, re-run it if the
workflow's "Verify sandbox access control" step reports that the API cannot invoke the sandbox. The
deployer also needs `iam.serviceAccounts.actAs` on `praxis-sandbox-sa` (`roles/iam.serviceAccountUser`).
Set the repository variable `GCP_SANDBOX_SA` if the account has another name; for `cloudbuild.yaml`,
use the `_SANDBOX_SA` substitution.

**Rotating the secret.** Add a version, then redeploy `praxis-sandbox` and `praxis-api` back to back.
Both read `:latest` when an instance starts, so code runs fail until both sides have the new value:

```bash
openssl rand -hex 32 | tr -d '\n' | \
  gcloud secrets versions add praxis-sandbox-shared-secret --data-file=- --project=PROJECT_ID
```

**Verifying.** An unauthenticated `curl -X POST <sandbox-url>/execute` must return 403. The deploy
scripts and the workflow check this after every deploy, and the workflow also checks the API's
invoker binding.

> Terraform (`infra/gcp`) does not define `praxis-sandbox` yet. Before that stack manages
> `praxis-api`, add the sandbox there too. Otherwise `terraform apply` removes the `SANDBOX_*`
> settings the deploy paths add to the API.

---

## 5. Staging vs. Production Separation

| Aspect | Staging | Production |
|---|---|---|
| GCP project | `praxis-staging` | `praxis-production` |
| Supabase project | Separate | Separate |
| Redis | Separate Memorystore | Separate Memorystore |
| Secret Manager | Per-project | Per-project |
| Terraform tfvars | `environments/staging/terraform.tfvars` | `environments/production/terraform.tfvars` |
| Deployed by | Cloud Build on push to `main` | Manual promotion or separate trigger |

Staging is deployed automatically after every merge to `main`. Production promotion
requires explicit `gcloud run services update-traffic` or a manual Cloud Build trigger.

---

## 6. Migration Safety

Migrations run from `supabase/migrations/`. They are applied before deploying a new
revision to ensure the old revision can still serve traffic during cutover.

**Strategy: expand/contract**
1. Expand: add new columns/tables (backwards-compatible). Deploy new revision.
2. Contract: remove old columns/tables only after old revision is retired.

Never add NOT NULL columns without defaults in a single migration — this locks the table.
Use `ADD COLUMN ... DEFAULT <value>` followed by a separate `ALTER COLUMN ... SET NOT NULL`
after backfill.

---

## 7. Rollback

### Cloud Run revision rollback

```bash
# List revisions
gcloud run revisions list --service praxis-api --region us-central1

# Roll back to a previous revision (100% traffic)
gcloud run services update-traffic praxis-api \
  --region us-central1 \
  --to-revisions praxis-api-<prev-revision>=100
```

Rollback is independent per service. The API, realtime, and worker services can be
rolled back independently without affecting each other.

### Frontend rollback

Vercel deployments are rolled back independently via the Vercel dashboard or CLI.
The backend and frontend are versioned independently.

### Database rollback

There is no automated schema rollback. See `BACKEND_DISASTER_RECOVERY.md` for restore
procedures. Schema rollback requires a manual reverse migration script.
