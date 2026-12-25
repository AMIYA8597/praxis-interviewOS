#!/usr/bin/env bash
set -euo pipefail

PROJECT_ID="tradebit-396406"
REGION="asia-south1"
IMAGE_TAG="latest"
REGISTRY="${REGION}-docker.pkg.dev/${PROJECT_ID}/praxis"
# Candidate code runs in the separate, private praxis-sandbox service. Its one-time
# setup (service account, secret praxis-sandbox-shared-secret, IAM) is done by
# scripts/setup-sandbox.sh, which runs below and is safe to repeat.
SANDBOX_SA="praxis-sandbox-sa@${PROJECT_ID}.iam.gserviceaccount.com"
# praxis-api's runtime identity: this script sets none, so Cloud Run uses the default compute SA.
PROJECT_NUMBER=$(gcloud projects describe "${PROJECT_ID}" --format="value(projectNumber)")
API_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"

echo ""
echo "=== Deploying PRAXIS code sandbox to Cloud Run ==="
echo ""

# The API is pointed at the sandbox below, so it cannot be deployed without it.
if ! gcloud artifacts docker images describe "${REGISTRY}/praxis-sandbox:${IMAGE_TAG}" --project="${PROJECT_ID}" &>/dev/null; then
  echo "ERROR: ${REGISTRY}/praxis-sandbox:${IMAGE_TAG} not found. Build it first, e.g.:" >&2
  echo "  gcloud builds submit --config=cloudbuild-build-images.yaml --substitutions=_IMAGE_TAG=${IMAGE_TAG} --project=${PROJECT_ID}" >&2
  exit 1
fi

PROJECT_ID="${PROJECT_ID}" REGION="${REGION}" API_SA="${API_SA}" bash "$(dirname "$0")/setup-sandbox.sh"

# Private (only the API's runtime SA may invoke it), no-role service account, only its own
# secret mounted, one execution per instance. See scripts/deploy.sh for the reasoning.
gcloud run deploy praxis-sandbox \
  --image="${REGISTRY}/praxis-sandbox:${IMAGE_TAG}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --platform=managed \
  --service-account="${SANDBOX_SA}" \
  --no-allow-unauthenticated \
  --ingress=all \
  --execution-environment=gen2 \
  --port=8001 \
  --cpu=1 \
  --memory=512Mi \
  --concurrency=1 \
  --min-instances=0 \
  --max-instances=2 \
  --timeout=30 \
  --set-secrets="SANDBOX_SHARED_SECRET=praxis-sandbox-shared-secret:latest"

SANDBOX_URL=$(gcloud run services describe praxis-sandbox \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --format="value(status.url)")

gcloud run services add-iam-policy-binding praxis-sandbox \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --member="serviceAccount:${API_SA}" \
  --role="roles/run.invoker" \
  --quiet >/dev/null

echo ""
echo "=== Sandbox deployed at: ${SANDBOX_URL} (private, invoker: ${API_SA}) ==="

echo ""
echo "=== Deploying PRAXIS API to Cloud Run ==="
echo ""

gcloud run deploy praxis-api \
  --image="${REGISTRY}/praxis-api:${IMAGE_TAG}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --platform=managed \
  --allow-unauthenticated \
  --port=8000 \
  --memory=1Gi \
  --cpu=1 \
  --min-instances=0 \
  --max-instances=3 \
  --timeout=300 \
  --set-env-vars="APP_ENV=staging,STORAGE_BACKEND=local,ENABLE_RATE_LIMIT=true,TRUSTED_PROXY_COUNT=1,DB_POOL_SIZE=2,DB_MAX_OVERFLOW=3,DB_POOL_RECYCLE_S=300,LOG_LEVEL=INFO,OPENAI_BASE_URL=https://openrouter.ai/api/v1,OPENAI_MODEL=openai/gpt-3.5-turbo,LLM_PROVIDER=gemini,GEMINI_MODEL=gemini-2.0-flash-lite,SANDBOX_SERVICE_URL=${SANDBOX_URL},SANDBOX_ID_TOKEN_AUDIENCE=${SANDBOX_URL}" \
  --set-secrets="DATABASE_URL=praxis-database-url:latest,REDIS_URL=praxis-redis-url:latest,SUPABASE_URL=praxis-supabase-url:latest,SUPABASE_ANON_KEY=praxis-supabase-anon-key:latest,OPENAI_API_KEY=praxis-openai-api-key:latest,FERNET_KEY=praxis-fernet-key:latest,SANDBOX_SHARED_SECRET=praxis-sandbox-shared-secret:latest"

API_URL=$(gcloud run services describe praxis-api \
  --region="${REGION}" \
  --project="${PROJECT_ID}" \
  --format="value(status.url)")

echo ""
echo "=== API deployed at: ${API_URL} ==="
echo ""
echo "Smoke testing..."
curl -fsS --max-time 15 "${API_URL}/health/live" && echo " OK" || echo " FAILED"
# Without an ID token Cloud Run itself must answer 403 (the sandbox app never does).
SANDBOX_CODE=$(curl -sS -o /dev/null -w "%{http_code}" --max-time 15 -X POST "${SANDBOX_URL}/execute" 2>/dev/null || true)
if [ "${SANDBOX_CODE}" = "403" ]; then
  echo "praxis-sandbox rejects unauthenticated calls: OK"
else
  echo "praxis-sandbox answered HTTP ${SANDBOX_CODE:-000} without credentials (expected 403): it may be public." >&2
  echo "Check: gcloud run services get-iam-policy praxis-sandbox --region=${REGION} --project=${PROJECT_ID}" >&2
  exit 1
fi
echo ""

echo "=== Deploying PRAXIS Worker to Cloud Run ==="
echo ""

# Check if worker image exists
if gcloud artifacts docker images describe "${REGISTRY}/praxis-worker:${IMAGE_TAG}" --project="${PROJECT_ID}" &>/dev/null; then
  gcloud run deploy praxis-worker \
    --image="${REGISTRY}/praxis-worker:${IMAGE_TAG}" \
    --region="${REGION}" \
    --project="${PROJECT_ID}" \
    --platform=managed \
    --no-allow-unauthenticated \
    --memory=1Gi \
    --cpu=1 \
    --min-instances=0 \
    --max-instances=2 \
    --timeout=600 \
    --set-env-vars="APP_ENV=staging,STORAGE_BACKEND=local,DB_POOL_SIZE=2,DB_MAX_OVERFLOW=3,DB_POOL_RECYCLE_S=300,WORKER_MAX_JOBS=5" \
    --set-secrets="DATABASE_URL=praxis-database-url:latest,REDIS_URL=praxis-redis-url:latest,SUPABASE_URL=praxis-supabase-url:latest,SUPABASE_ANON_KEY=praxis-supabase-anon-key:latest,FERNET_KEY=praxis-fernet-key:latest"
  echo ""
  echo "Worker deployed."
else
  echo "Worker image not ready yet. Run this command once the build finishes:"
  echo "  gcloud run deploy praxis-worker --image=${REGISTRY}/praxis-worker:${IMAGE_TAG} --region=${REGION} --project=${PROJECT_ID} --platform=managed --no-allow-unauthenticated --memory=1Gi --cpu=1 --min-instances=0 --max-instances=2 --timeout=600 --set-env-vars='APP_ENV=staging,STORAGE_BACKEND=local,DB_POOL_SIZE=2,DB_MAX_OVERFLOW=3,DB_POOL_RECYCLE_S=300,WORKER_MAX_JOBS=5' --set-secrets='DATABASE_URL=praxis-database-url:latest,REDIS_URL=praxis-redis-url:latest,SUPABASE_URL=praxis-supabase-url:latest,SUPABASE_ANON_KEY=praxis-supabase-anon-key:latest,FERNET_KEY=praxis-fernet-key:latest'"
fi

echo ""
echo "============================================"
echo "  Done! API URL: ${API_URL}"
echo "============================================"
echo ""
echo "Next steps — deploy frontend to Vercel:"
echo "  1. Go to https://vercel.com/new"
echo "  2. Import: AMIYA8597/praxis-interviewOS"
echo "  3. Add Environment Variables:"
echo "     NEXT_PUBLIC_API_BASE_URL    = ${API_URL}"
echo "     NEXT_PUBLIC_REALTIME_URL    = wss://praxis-realtime-url (later)"
echo "     NEXT_PUBLIC_SUPABASE_URL    = https://rqbbfegkqmsvthdgoyqk.supabase.co"
echo "     NEXT_PUBLIC_SUPABASE_ANON_KEY = (your anon key)"
echo "     NEXT_PUBLIC_APP_ENV         = production"
echo "  4. Deploy!"
echo ""
echo "After Vercel deploys, update CORS on the API:"
echo "  gcloud run services update praxis-api \\"
echo "    --update-env-vars='CORS_ALLOW_ORIGINS=https://your-app.vercel.app' \\"
echo "    --region=${REGION} --project=${PROJECT_ID}"
echo ""
