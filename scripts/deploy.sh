#!/usr/bin/env bash
# Create or update the Kiro observability stack, after checking what usually makes it fail.
#   REGION=us-east-1 ./scripts/deploy.sh [Key=Value ...]
# Environment: REGION (required), STACK_NAME (default kiro-observability),
#              S3_BUCKET (only needed if the template ever grows past CloudFormation's 51,200-byte inline limit),
#              SKIP_PREFLIGHT=1 to skip the checks.
set -euo pipefail
export AWS_PAGER=""
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
: "${REGION:?Set REGION to us-east-1 or eu-central-1 (the Region of your Kiro profile)}"
STACK_NAME="${STACK_NAME:-kiro-observability}"
TEMPLATE="$ROOT/template/kiro-observability.yaml"
EM=(aws kiro-em --region "$REGION" --endpoint-url "https://management.$REGION.kiro.dev")

say()  { printf '%s\n' "$*"; }
warn() { printf 'Note: %s\n' "$*" >&2; }
die()  { printf 'Stopped: %s\n' "$*" >&2; exit 1; }

case "$REGION" in us-east-1|eu-central-1) ;; *) die "REGION must be us-east-1 or eu-central-1, not $REGION." ;; esac
command -v aws >/dev/null || die "the AWS CLI is not installed."
python3 "$ROOT/src/build_template.py" template > "$TEMPLATE"

ACCOUNT="$(aws sts get-caller-identity --query Account --output text 2>/dev/null)" ||
  die "no AWS credentials. Sign in (for example aws sso login, or ada credentials update) and run again."
say "Account $ACCOUNT, Region $REGION, stack $STACK_NAME"

# Parameters given on the command line (Key=Value), and the value a parameter will have.
# Plain arrays, not associative ones, so this runs on the bash 3.2 that macOS ships.
OVERRIDES=("$@")
given() { local kv; for kv in ${OVERRIDES[@]+"${OVERRIDES[@]}"}; do [ "${kv%%=*}" = "$1" ] && { echo "${kv#*=}"; return 0; }; done; return 1; }
STATUS="$(aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK_NAME" \
  --query 'Stacks[0].StackStatus' --output text 2>/dev/null || echo NONE)"
current() {  # value on the existing stack, or the template default
  local v=""
  [ "$STATUS" != NONE ] && v="$(aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK_NAME" \
    --query "Stacks[0].Parameters[?ParameterKey=='$1'].ParameterValue | [0]" --output text 2>/dev/null)"
  [ -n "$v" ] && [ "$v" != None ] && echo "$v" || echo "$2"
}
param() { given "$1" || current "$1" "$2"; }

preflight() {
  # 1. A stack that failed its first create can only be deleted. It holds no resources.
  case "$STATUS" in
    ROLLBACK_COMPLETE|ROLLBACK_FAILED)
      warn "stack $STACK_NAME is $STATUS after a failed first create; deleting it so it can be created again."
      aws cloudformation delete-stack --region "$REGION" --stack-name "$STACK_NAME"
      aws cloudformation wait stack-delete-complete --region "$REGION" --stack-name "$STACK_NAME"
      STATUS=NONE ;;
    *_IN_PROGRESS)
      die "stack $STACK_NAME is $STATUS. Wait until it finishes, then run again." ;;
  esac

  local prefix group stream
  prefix="$(param NamePrefix kiro-otel)"
  group="$(param LogGroupName /kiro/otel-events)"
  stream="$(param LogStreamName events)"

  # 2. Names the stack creates must be free, unless this stack already owns them.
  if [ "$STATUS" = NONE ]; then
    local s d
    for s in "$prefix/events" "$prefix/metrics"; do
      d="$(aws secretsmanager describe-secret --region "$REGION" --secret-id "$s" \
        --query '[DeletedDate, ARN]' --output text 2>/dev/null || true)"
      [ -z "$d" ] && continue
      case "$d" in
        None*) die "secret $s already exists. Delete it, or deploy with NamePrefix=<another prefix>." ;;
        *) die "secret $s is scheduled for deletion and blocks the name. Either restore it:
    aws secretsmanager restore-secret --region $REGION --secret-id $s
  and then delete it for good, or delete it for good now:
    aws secretsmanager delete-secret --region $REGION --secret-id $s --force-delete-without-recovery" ;;
      esac
    done
    if aws kms describe-key --region "$REGION" --key-id "alias/$prefix-export" >/dev/null 2>&1; then
      die "KMS alias alias/$prefix-export already exists. Deploy with NamePrefix=<another prefix>."
    fi
  fi

  # 3. A log group kept from an earlier stack (the stack retains it) is reused instead of failing.
  if [ "$STATUS" = NONE ] && ! given CreateLogGroup >/dev/null; then
    if [ "$(aws logs describe-log-groups --region "$REGION" --log-group-name-prefix "$group" \
         --query "logGroups[?logGroupName=='$group'] | length(@)" --output text 2>/dev/null)" = 1 ]; then
      warn "log group $group already exists (kept from an earlier deployment?). Using it: CreateLogGroup=false."
      warn "The stack turns on its bearer token authentication and creates stream $stream if missing."
      OVERRIDES+=(CreateLogGroup=false)
    fi
  fi

  # 4. The Kiro Controls policy the stack will change.
  [ "$(param ConfigureKiroPolicy true)" = true ] || return 0
  if ! aws kiro-em help >/dev/null 2>&1; then
    warn "this AWS CLI has no kiro-em commands, so the Kiro policy was not checked. Update the AWS CLI to check it."
    return 0
  fi
  local list
  list="$("${EM[@]}" list-enterprise-management-resources --output json 2>&1)" ||
    die "could not list Kiro Controls policies: $list
  Your role needs q:ListEnterpriseManagementResources, and the Kiro profile must use Enterprise Management.
  To configure the policy by hand instead, add ConfigureKiroPolicy=false."
  POLICY_ID="$(param KiroPolicyId '')" PROFILE_ID="$(param KiroProfileId '')" python3 - "$list" <<'PY'
import json, os, sys
rs = json.loads(sys.argv[1]).get("resources", [])
pid, prof = os.environ["POLICY_ID"], os.environ["PROFILE_ID"]
names = [(r["resourceId"], r.get("name")) for r in rs]
if pid:
    if pid not in [r["resourceId"] for r in rs]:
        sys.exit("Stopped: KiroPolicyId %s is not a Controls policy in this account and Region. Found: %s" % (pid, names))
    sys.exit(0)
h = [r for r in rs if any(s.get("scopeType") == "PROFILE" and prof in ("", s.get("scopeId"))
                          for s in r.get("associatedScopes", []))]
if not h:
    sys.exit("Stopped: no Controls policy is assigned to %s. In the Kiro console, open Controls, create a policy\n"
             "  and assign it to the profile, then run again. Or add ConfigureKiroPolicy=false and put the\n"
             "  KglSettings output into your policy yourself. Policies found: %s"
             % ("profile " + prof if prof else "a Kiro profile", names))
if len(h) > 1:
    sys.exit("Stopped: %d policies are assigned to profiles. Add KiroPolicyId=<id> or KiroProfileId=<id>. Found: %s"
             % (len(h), [(r["resourceId"], r.get("name")) for r in h]))
print("Kiro Controls policy to update: %s (%s)" % (h[0]["resourceId"], h[0].get("name")))
PY
}

[ "${SKIP_PREFLIGHT:-0}" = 1 ] || preflight

args=(--region "$REGION" --stack-name "$STACK_NAME" --template-file "$TEMPLATE"
      --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset --tags purpose=kiro-otel)
if [ "$(wc -c < "$TEMPLATE")" -gt 51200 ]; then
  [ -n "${S3_BUCKET:-}" ] || die "the template is larger than 51,200 bytes. Set S3_BUCKET to a bucket in $REGION."
  args+=(--s3-bucket "$S3_BUCKET")
fi
if [ -n "${OVERRIDES[*]-}" ]; then args+=(--parameter-overrides "${OVERRIDES[@]}"); fi

START="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
if ! aws cloudformation deploy "${args[@]}"; then
  echo "Deploy failed. Reasons, newest first:" >&2
  aws cloudformation describe-stack-events --region "$REGION" --stack-name "$STACK_NAME" --max-items 60 \
    --query "StackEvents[?Timestamp>='$START' && contains(ResourceStatus,'FAILED')].[LogicalResourceId,ResourceStatusReason]" \
    --output text >&2 || true
  echo "Function logs: CloudWatch > Log groups > /aws/lambda/$STACK_NAME-KeyFunction-* and -KiroPolicyFunction-*" >&2
  echo "After fixing the cause, run this script again; a failed first create is cleaned up automatically." >&2
  exit 1
fi

echo
aws cloudformation describe-stacks --region "$REGION" --stack-name "$STACK_NAME" \
  --query 'Stacks[0].Outputs[?OutputKey!=`KglSettings`].[OutputKey,OutputValue]' --output text | column -t -s $'\t'
echo
echo "Real-time events arrive seconds after the next Kiro request; daily metrics after the next 00:30 UTC."
echo "Rotate the keys now: aws secretsmanager rotate-secret --region $REGION --secret-id <EventsSecretArn or MetricsSecretArn>"
echo "Remove everything:   aws cloudformation delete-stack --region $REGION --stack-name $STACK_NAME"
