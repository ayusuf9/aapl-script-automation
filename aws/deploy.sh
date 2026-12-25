#!/bin/bash
# Put the job alert on AWS, or update it after editing check_apple_jobs.py.
#
#   aws/deploy.sh           create or update everything
#   aws/deploy.sh check     run the check on AWS without sending or saving anything
#   aws/deploy.sh test      send a test message from AWS
#   aws/deploy.sh logs      show the log lines from the last day
#   aws/deploy.sh remove    delete everything this script created
#
# Needs the AWS command-line tool, signed in (run "aws login" if a command says the
# session has expired). Every deployment reads the Telegram settings, and the optional
# ALARM_EMAIL, from .env. The first one also carries the roles recorded in state.json
# over to AWS.
set -euo pipefail
cd "$(dirname "$0")/.."

STACK=apple-jobs-alert
FUNCTION=apple-jobs-alert
TABLE=apple-jobs-alert-state
SCHEDULE=apple-jobs-alert-schedule
REGION="$(aws configure get region)"
ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
BUCKET="apple-jobs-alert-code-${ACCOUNT}-${REGION}"  # holds the uploaded copy of the script
secrets=""
trap '[ -z "$secrets" ] || rm -f "$secrets"' EXIT

invoke() { # invoke '<json event>': run the function once, then print its log lines and result
  local out
  out="$(mktemp)"
  aws lambda invoke --function-name "$FUNCTION" --cli-binary-format raw-in-base64-out \
    --payload "$1" --log-type Tail --query LogResult --output text "$out" | base64 -d
  echo "result: $(cat "$out")"
  rm -f "$out"
}

deploy() {
  if ! aws s3api head-bucket --bucket "$BUCKET" >/dev/null 2>&1; then
    if [ "$REGION" = us-east-1 ]; then
      aws s3api create-bucket --bucket "$BUCKET" >/dev/null
    else
      aws s3api create-bucket --bucket "$BUCKET" \
        --create-bucket-configuration "LocationConstraint=$REGION" >/dev/null
    fi
  fi

  # Only the script goes to AWS. Copying it into its own folder keeps .env and
  # state.json out of the upload.
  rm -rf build
  mkdir -p build/lambda
  cp -p check_apple_jobs.py build/lambda/
  aws cloudformation package --template-file aws/template.yaml --s3-bucket "$BUCKET" \
    --output-template-file build/packaged.yaml >/dev/null

  # The settings come from .env on every deployment, so an update can never fall back
  # to older values that AWS has stored. They go through a private temporary file, so
  # they never appear on a command line or in any output.
  secrets="$(mktemp)"
  python3 - .env >"$secrets" <<'PY'
import json, sys

env = {}
try:
    lines = open(sys.argv[1], encoding="utf-8").read().splitlines()
except OSError:
    lines = []
for line in lines:
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip().strip("'\"")
missing = [name for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID") if not env.get(name)]
if missing:
    sys.exit("Put " + " and ".join(missing) + " in .env before deploying.")
json.dump(
    [
        "TelegramBotToken=" + env["TELEGRAM_BOT_TOKEN"],
        "TelegramChatId=" + env["TELEGRAM_CHAT_ID"],
        "AlarmEmail=" + env.get("ALARM_EMAIL", ""),  # optional; empty means no alarm emails
    ],
    sys.stdout,
)
PY
  aws cloudformation deploy --stack-name "$STACK" --template-file build/packaged.yaml \
    --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset --parameter-overrides "file://$secrets"

  # Carry the locally recorded roles over, unless AWS already has its own list.
  if [ -f state.json ]; then
    local item error
    item="$(mktemp)"
    python3 -c 'import json, sys; json.dump({"id": {"S": "state"}, "data": {"S": open(sys.argv[1], encoding="utf-8").read()}}, sys.stdout)' \
      state.json >"$item"
    if error="$(aws dynamodb put-item --table-name "$TABLE" --item "file://$item" \
      --condition-expression 'attribute_not_exists(id)' 2>&1)"; then
      echo "Carried the roles recorded in state.json over to AWS."
    elif [[ "$error" == *ConditionalCheckFailed* ]]; then
      echo "AWS already has its own list of seen roles; left it as it is."
    else
      rm -f "$item"
      echo "$error" >&2
      exit 1
    fi
    rm -f "$item"
  fi
  echo "Deployed. The check runs on this schedule: $(aws scheduler get-schedule --name "$SCHEDULE" \
    --query "join(' ', [ScheduleExpression, ScheduleExpressionTimezone])" --output text)"
}

remove() {
  read -r -p "Delete the AWS copy, including its list of seen roles? [y/N] " answer
  [ "$answer" = y ] || { echo "Nothing deleted."; exit 0; }
  aws cloudformation delete-stack --stack-name "$STACK"
  aws cloudformation wait stack-delete-complete --stack-name "$STACK"
  aws s3 rb "s3://$BUCKET" --force >/dev/null
  echo "Removed."
}

case "${1:-deploy}" in
  deploy) deploy ;;
  check) invoke '{"dry_run": true}' ;;
  test) invoke '{"test_message": true}' ;;
  logs) aws logs tail "/aws/lambda/$FUNCTION" --since 1d --format short ;;
  remove) remove ;;
  *)
    echo "usage: aws/deploy.sh [deploy|check|test|logs|remove]" >&2
    exit 2
    ;;
esac
