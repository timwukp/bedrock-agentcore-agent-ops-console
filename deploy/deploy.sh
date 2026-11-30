#!/usr/bin/env bash
# Deploy the Agent CI/CD Admin dashboard: Lambda + HTTP API Gateway + DynamoDB + Cognito.
# Idempotent-ish: safe to re-run for code updates (skips resources that already exist).
#
# Prereqs: aws cli v2 configured, python3, zip. Fill in the variables below (or export them).
set -euo pipefail

# ── required configuration ────────────────────────────────────────────────────
REGION="${REGION:-us-east-1}"
UI_HARNESS="${UI_HARNESS:?set UI_HARNESS to your UI-test harness id, e.g. MyUiTest-AbC123}"
BUGFIX_HARNESS="${BUGFIX_HARNESS:-}"          # optional second harness to monitor
TARGET_REPO="${TARGET_REPO:-}"                 # org/repo of the CI workflow (GitHub public API)
TARGET_URL="${TARGET_URL:-}"                   # site under test
QA_BUCKET="${QA_BUCKET:-}"                     # S3 bucket with qa reports (pr-<n>/test-report-latest.json)
LOGIN_SECRET_ID="${LOGIN_SECRET_ID:-}"         # Secrets Manager secret with a NON-admin test-site login
QA_MAX_CONCURRENCY="${QA_MAX_CONCURRENCY:-1}"  # Run QA sessions per click (concurrent sessions on one harness collide)
QA_URL_ALLOWLIST="${QA_URL_ALLOWLIST:-}"       # extra origins Run QA may test, "|"-separated; empty = TARGET_URL only
SKILL_REPO_URL="${SKILL_REPO_URL:-}"           # git repo the harness skill lives in
SPANS_SINCE="${SPANS_SINCE:-}"                 # ISO ts when OTEL_TRACES_SAMPLER=always_on was enabled

# ── security tunables (defaults match cdk/stack.py) ───────────────────────────
# PLUS enables Cognito threat protection: sign-ins using credentials found in public breaches are
# blocked and anomalous attempts are risk-scored. It is a paid feature plan — set COGNITO_TIER=ESSENTIALS
# to opt out, accepting that credential stuffing is then unmitigated.
COGNITO_TIER="${COGNITO_TIER:-PLUS}"
PASSWORD_MIN_LENGTH="${PASSWORD_MIN_LENGTH:-20}"
# Caps how fast anyone can grind POST /api/login, the only unauthenticated write route. Far above
# any human operator's usage, so normal dashboard traffic never notices it.
API_RATE_LIMIT="${API_RATE_LIMIT:-20}"         # steady-state requests/second
API_BURST_LIMIT="${API_BURST_LIMIT:-40}"       # burst bucket

FN=agent-cicd-admin
ROLE=AgentAdminLambdaRole
TABLE=AgentAdminRuns
POOL_NAME=agent-admin-pool
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)

echo "Account $ACCOUNT_ID / $REGION"

# ── DynamoDB ──────────────────────────────────────────────────────────────────
aws dynamodb describe-table --table-name "$TABLE" --region "$REGION" >/dev/null 2>&1 || \
  aws dynamodb create-table --table-name "$TABLE" --region "$REGION" \
    --attribute-definitions AttributeName=id,AttributeType=S \
    --key-schema AttributeName=id,KeyType=HASH --billing-mode PAY_PER_REQUEST

# ── IAM role (see deploy/iam-policy.json for the full permission set) ─────────
if ! aws iam get-role --role-name "$ROLE" >/dev/null 2>&1; then
  aws iam create-role --role-name "$ROLE" --assume-role-policy-document '{
    "Version":"2012-10-17","Statement":[{"Effect":"Allow",
    "Principal":{"Service":"lambda.amazonaws.com"},"Action":"sts:AssumeRole"}]}'
fi
# UpdateHarness passes each harness's execution role back to AgentCore: read those roles from the
# harnesses so iam:PassRole names exactly them.
UI_ROLE_ARN=$(aws bedrock-agentcore-control get-harness --harness-id "$UI_HARNESS" --region "$REGION"   --query harness.executionRoleArn --output text)
BUGFIX_ROLE_ARN="$UI_ROLE_ARN"
if [ -n "$BUGFIX_HARNESS" ]; then
  BUGFIX_ROLE_ARN=$(aws bedrock-agentcore-control get-harness --harness-id "$BUGFIX_HARNESS" --region "$REGION"     --query harness.executionRoleArn --output text)
fi
# Placeholders scope the role to the watched harnesses, the UI harness's managed runtime
# (harness_<name>-*) and the QA bucket. BUGFIX_HARNESS / QA_BUCKET may be unset: "none" keeps
# the ARN well-formed and matches nothing.
sed "s|UI_HARNESS_ROLE_ARN|$UI_ROLE_ARN|g; s|BUGFIX_HARNESS_ROLE_ARN|$BUGFIX_ROLE_ARN|g; s/UI_HARNESS_NAME/${UI_HARNESS%-*}/g; s/UI_HARNESS_ID/$UI_HARNESS/g; s/BUGFIX_HARNESS_NAME/${BUGFIX_HARNESS:+${BUGFIX_HARNESS%-*}}/g; s/harness_-\*/harness_none-*/g; s/BUGFIX_HARNESS_ID/${BUGFIX_HARNESS:-none}/g; s/QA_BUCKET/${QA_BUCKET:-none}/g; s/QA_BROKER_FUNCTION/${QA_BROKER_FUNCTION:-qa-login-reset}/g; s/ACCOUNT_ID/$ACCOUNT_ID/g; s/REGION/$REGION/g" \
  "$(dirname "$0")/iam-policy.json" > /tmp/admin-policy.json
aws iam put-role-policy --role-name "$ROLE" --policy-name AgentAdminPerms --policy-document file:///tmp/admin-policy.json

# ── Cognito (admin login) ─────────────────────────────────────────────────────
POOL_ID=$(aws cognito-idp list-user-pools --max-results 60 --region "$REGION" \
  --query "UserPools[?Name=='$POOL_NAME'].Id" --output text)
if [ -z "$POOL_ID" ] || [ "$POOL_ID" = "None" ]; then
  # RequireSymbols stays false on purpose: the password generated below is alphanumeric, so
  # requiring symbols would make admin-set-user-password reject this script's own password.
  # Length is the strength knob instead. AllowAdminCreateUserOnly=true disables self-signup —
  # the dashboard authorizes on "any valid token from this pool", so an extra account would
  # inherit every write endpoint (see SECURITY.md).
  POOL_ID=$(aws cognito-idp create-user-pool --pool-name "$POOL_NAME" --region "$REGION" \
    --policies "{\"PasswordPolicy\":{\"MinimumLength\":$PASSWORD_MIN_LENGTH,\"RequireUppercase\":true,\"RequireLowercase\":true,\"RequireNumbers\":true,\"RequireSymbols\":false}}" \
    --admin-create-user-config '{"AllowAdminCreateUserOnly":true}' \
    --user-pool-tier "$COGNITO_TIER" \
    $([ "$COGNITO_TIER" = "PLUS" ] && echo "--user-pool-add-ons AdvancedSecurityMode=ENFORCED") \
    --deletion-protection ACTIVE --query 'UserPool.Id' --output text)
  CLIENT_ID=$(aws cognito-idp create-user-pool-client --user-pool-id "$POOL_ID" --region "$REGION" \
    --client-name admin-dashboard --no-generate-secret \
    --explicit-auth-flows ALLOW_USER_PASSWORD_AUTH ALLOW_REFRESH_TOKEN_AUTH \
    --access-token-validity 8 --id-token-validity 8 --refresh-token-validity 30 \
    --token-validity-units '{"AccessToken":"hours","IdToken":"hours","RefreshToken":"days"}' \
    --prevent-user-existence-errors ENABLED --query 'UserPoolClient.ClientId' --output text)
  PASSWORD="Adm-$(openssl rand -base64 18 | tr -dc 'a-zA-Z0-9' | head -c 20)"
  aws cognito-idp admin-create-user --user-pool-id "$POOL_ID" --username admin --message-action SUPPRESS --region "$REGION"
  aws cognito-idp admin-set-user-password --user-pool-id "$POOL_ID" --username admin --password "$PASSWORD" --permanent --region "$REGION"
  aws secretsmanager create-secret --region "$REGION" --name agent-admin/dashboard-login \
    --secret-string "{\"username\":\"admin\",\"password\":\"$PASSWORD\",\"poolId\":\"$POOL_ID\",\"clientId\":\"$CLIENT_ID\"}" >/dev/null
  echo "Cognito admin user created; password stored in Secrets Manager: agent-admin/dashboard-login"
else
  CLIENT_ID=$(aws cognito-idp list-user-pool-clients --user-pool-id "$POOL_ID" --region "$REGION" \
    --query 'UserPoolClients[0].ClientId' --output text)
  # Report drift on an existing pool but do NOT "fix" it here. aws cognito-idp update-user-pool has
  # PUT semantics, not PATCH: any field omitted from the call reverts to its default. A convenient
  # single-field call to raise the tier would silently reset AllowAdminCreateUserOnly and re-open
  # self-signup. If you want these applied, read the current config, merge, send it whole, read back.
  read -r CUR_TIER CUR_MINLEN CUR_ADMINONLY < <(aws cognito-idp describe-user-pool \
    --user-pool-id "$POOL_ID" --region "$REGION" --output text \
    --query 'UserPool.[UserPoolTier,Policies.PasswordPolicy.MinimumLength,AdminCreateUserConfig.AllowAdminCreateUserOnly]' \
    2>/dev/null || echo "? ? ?")
  [ "$CUR_TIER" = "PLUS" ] || echo "  note: pool tier is $CUR_TIER (not PLUS) — threat protection is off"
  { [ "$CUR_MINLEN" -ge "$PASSWORD_MIN_LENGTH" ]; } 2>/dev/null \
    || echo "  note: password minimum is $CUR_MINLEN (want >= $PASSWORD_MIN_LENGTH)"
  [ "$CUR_ADMINONLY" = "True" ] \
    || echo "  WARNING: self-signup is ENABLED on this pool — any stranger can register and, because the dashboard accepts any valid token from it, gain every write endpoint"
fi

# ── package: vendor boto3 (Lambda's builtin may predate AgentCore harness APIs) ─
BUILD=$(mktemp -d)
# Pinned: the runtime-bundled boto3 lacks the git skill type, harnessVersion and evaluation insights.
pip3 install -q "boto3==${BOTO3_VERSION:-1.43.120}" -t "$BUILD"
sed "s|__UI_HARNESS__|$UI_HARNESS|g; s|__SKILL_REPO_URL__|$SKILL_REPO_URL|g" \
  "$(dirname "$0")/../src/lambda_function.py" > "$BUILD/lambda_function.py"
cp "$(dirname "$0")/../src/run_qa_spec.json" "$BUILD/"
cp "$(dirname "$0")/../src/harness_lock.py" "$BUILD/"
cp "$(dirname "$0")/../src/harness_lock_spec.json" "$BUILD/"
cp "$(dirname "$0")/../src/qa_reset_broker_spec.json" "$BUILD/"  # read by lambda_function.py at import (VENDORED.json pins the vendored ones)
cp "$(dirname "$0")/../src/qa_login_handoff_spec.json" "$BUILD/"  # read at import: the fixed sign-in script (VENDORED.json pins it)
cp "$(dirname "$0")/../src/qa_tool_guard_spec.json" "$BUILD/"  # read at import: the tool guard's hook name and event (VENDORED.json "guard")
cp "$(dirname "$0")/../src/eval_actions_spec.json" "$BUILD/"  # read at import: Evaluations and Optimizations actions
(cd "$BUILD" && zip -rq /tmp/admin-dashboard.zip .)

ENV_VARS="Variables={REGION=$REGION,UI_HARNESS=$UI_HARNESS,BUGFIX_HARNESS=$BUGFIX_HARNESS,TARGET_REPO=$TARGET_REPO,TARGET_URL=$TARGET_URL,QA_BUCKET=$QA_BUCKET,LOGIN_SECRET_ID=$LOGIN_SECRET_ID,QA_MAX_CONCURRENCY=$QA_MAX_CONCURRENCY,QA_URL_ALLOWLIST=$QA_URL_ALLOWLIST,RUNS_TABLE=$TABLE,COGNITO_POOL_ID=$POOL_ID,COGNITO_CLIENT_ID=$CLIENT_ID,SPANS_SINCE=$SPANS_SINCE}"

if aws lambda get-function --function-name "$FN" --region "$REGION" >/dev/null 2>&1; then
  aws lambda update-function-code --function-name "$FN" --zip-file fileb:///tmp/admin-dashboard.zip --region "$REGION" >/dev/null
  aws lambda wait function-updated --function-name "$FN" --region "$REGION"
  aws lambda update-function-configuration --function-name "$FN" --timeout 900 --environment "$ENV_VARS" --region "$REGION" >/dev/null  # 900: the Lambda maximum; Run QA streams for minutes (run_qa_spec.json harnessClient)
else
  aws lambda create-function --function-name "$FN" --runtime python3.12 --timeout 900 --memory-size 512 \
    --role "arn:aws:iam::$ACCOUNT_ID:role/$ROLE" --handler lambda_function.handler \
    --zip-file fileb:///tmp/admin-dashboard.zip --environment "$ENV_VARS" --region "$REGION" >/dev/null
fi
aws lambda wait function-active --function-name "$FN" --region "$REGION"

# ── HTTP API Gateway (avoids org guardrails that block public Lambda Function URLs) ─
API_ID=$(aws apigatewayv2 get-apis --region "$REGION" --query "Items[?Name=='$FN-api'].ApiId" --output text)
if [ -z "$API_ID" ] || [ "$API_ID" = "None" ]; then
  API_ID=$(aws apigatewayv2 create-api --name "$FN-api" --protocol-type HTTP --region "$REGION" \
    --target "arn:aws:lambda:$REGION:$ACCOUNT_ID:function:$FN" --query ApiId --output text)
  aws lambda add-permission --function-name "$FN" --statement-id apigw --region "$REGION" \
    --action lambda:InvokeFunction --principal apigateway.amazonaws.com \
    --source-arn "arn:aws:execute-api:$REGION:$ACCOUNT_ID:$API_ID/*"
fi

# Throttle the auto-created $default stage. Applied on every run (not just on create) so existing
# deployments pick it up when they re-run this script for a code update.
aws apigatewayv2 update-stage --api-id "$API_ID" --stage-name '$default' --region "$REGION" \
  --default-route-settings "ThrottlingRateLimit=$API_RATE_LIMIT,ThrottlingBurstLimit=$API_BURST_LIMIT,DetailedMetricsEnabled=true" \
  >/dev/null

echo ""
echo "Dashboard: https://$API_ID.execute-api.$REGION.amazonaws.com/"
echo "Login: username 'admin'; password in Secrets Manager 'agent-admin/dashboard-login'"
