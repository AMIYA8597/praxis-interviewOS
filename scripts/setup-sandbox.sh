#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# PRAXIS InterviewOS — one-time setup for the code-execution sandbox
#
# Candidate code runs in its own Cloud Run service, praxis-sandbox, never on the
# API host. This script creates what that service needs. It is idempotent: run it
# once per project (scripts/deploy.sh and scripts/deploy-cloudrun.sh call it on
# every run) and re-run it whenever in doubt.
#
#   1. Service account praxis-sandbox-sa, with NO project roles. Candidate code
#      can reach the instance metadata server and act as this account, so the
#      account must not be able to do anything. Never run the sandbox as the
#      default compute service account (it usually holds Editor).
#   2. Secret praxis-sandbox-shared-secret: a random value that is never printed.
#      It is mounted as SANDBOX_SHARED_SECRET on praxis-sandbox and praxis-api;
#      the API sends it as X-Sandbox-Token and the sandbox refuses requests
#      without it. An existing secret is kept as is.
#   3. roles/secretmanager.secretAccessor on that one secret for the sandbox and
#      API runtime service accounts.
#   4. roles/run.invoker on praxis-sandbox for the API runtime service account,
#      once the service exists (the deploy scripts also grant it right after
#      deploying the sandbox). Nobody else may invoke the sandbox: Cloud Run
#      rejects callers without an ID token for an invoker before the request
#      reaches the container, so a leaked shared secret alone is not enough.
#
# Usage (needs rights to manage service accounts, secrets and IAM, e.g. Owner):
#   bash scripts/setup-sandbox.sh
#   PROJECT_ID=my-project API_SA=praxis-api@my-project.iam.gserviceaccount.com \
#     bash scripts/setup-sandbox.sh
#
# API_SA defaults to praxis-api's current runtime service account, or to the
# default compute service account if praxis-api does not exist yet (the deploy
# scripts do not set one).
#
# Rotating the secret: add a version, then redeploy praxis-sandbox and
# praxis-api back to back (both read :latest when an instance starts, so code
# runs fail until both sides have the new value):
#   openssl rand -hex 32 | tr -d '\n' | \
#     gcloud secrets versions add praxis-sandbox-shared-secret --data-file=- --project=PROJECT_ID
# =============================================================================

PROJECT_ID="${PROJECT_ID:-tradebit-396406}"
REGION="${REGION:-asia-south1}"
SANDBOX_SA_NAME="praxis-sandbox-sa"
SANDBOX_SA="${SANDBOX_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
SANDBOX_SECRET="praxis-sandbox-shared-secret"

# IAM rejects a service account for a short while after it is created.
retry() {
  local attempts=6
  until "$@"; do
    attempts=$((attempts - 1))
    if [ "$attempts" -le 0 ]; then
      return 1
    fi
    echo "  (retrying in 5s: IAM may not see a new service account yet)" >&2
    sleep 5
  done
}

if [ -z "${API_SA:-}" ]; then
  API_SA=$(gcloud run services describe praxis-api --region="$REGION" --project="$PROJECT_ID" \
    --format="value(spec.template.spec.serviceAccountName)" 2>/dev/null || true)
fi
if [ -z "${API_SA:-}" ]; then
  PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format="value(projectNumber)")
  API_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
fi

echo "Sandbox setup: project ${PROJECT_ID}, API runtime service account ${API_SA}"

# 1. Sandbox runtime identity.
if gcloud iam service-accounts describe "$SANDBOX_SA" --project="$PROJECT_ID" &>/dev/null; then
  echo "  Service account exists: ${SANDBOX_SA}"
else
  gcloud iam service-accounts create "$SANDBOX_SA_NAME" \
    --display-name="PRAXIS code sandbox (must hold no roles)" \
    --project="$PROJECT_ID"
  echo "  Created service account: ${SANDBOX_SA}"
fi

SANDBOX_SA_ROLES=$(gcloud projects get-iam-policy "$PROJECT_ID" \
  --flatten="bindings[].members" \
  --filter="bindings.members:serviceAccount:${SANDBOX_SA}" \
  --format="value(bindings.role)")
if [ -n "$SANDBOX_SA_ROLES" ]; then
  echo "ERROR: ${SANDBOX_SA} holds project roles, which candidate code could use:" >&2
  echo "$SANDBOX_SA_ROLES" | sed 's/^/         /' >&2
  echo "       Remove them (gcloud projects remove-iam-policy-binding) and re-run." >&2
  exit 1
fi

# 2. Shared secret.
if gcloud secrets describe "$SANDBOX_SECRET" --project="$PROJECT_ID" &>/dev/null; then
  echo "  Secret exists (kept): ${SANDBOX_SECRET}"
else
  # No trailing newline: the value is sent as an HTTP header.
  openssl rand -hex 32 | tr -d '\n' | \
    gcloud secrets create "$SANDBOX_SECRET" --data-file=- \
      --replication-policy=automatic --project="$PROJECT_ID"
  echo "  Created secret: ${SANDBOX_SECRET} (random value, not shown)"
fi

# 3. Both runtimes may read that one secret. The sandbox account gets nothing else.
for member in "serviceAccount:${SANDBOX_SA}" "serviceAccount:${API_SA}"; do
  retry gcloud secrets add-iam-policy-binding "$SANDBOX_SECRET" \
    --member="$member" \
    --role="roles/secretmanager.secretAccessor" \
    --project="$PROJECT_ID" --quiet >/dev/null
  echo "  ${member} can read ${SANDBOX_SECRET}"
done

# 4. Only the API may invoke the sandbox.
if gcloud run services describe praxis-sandbox --region="$REGION" --project="$PROJECT_ID" &>/dev/null; then
  gcloud run services add-iam-policy-binding praxis-sandbox \
    --region="$REGION" --project="$PROJECT_ID" \
    --member="serviceAccount:${API_SA}" \
    --role="roles/run.invoker" --quiet >/dev/null
  echo "  ${API_SA} can invoke praxis-sandbox"
else
  echo "  praxis-sandbox is not deployed yet; grant run.invoker after the first deploy"
  echo "  (scripts/deploy.sh and scripts/deploy-cloudrun.sh do this automatically)."
fi

echo "Sandbox setup done."
