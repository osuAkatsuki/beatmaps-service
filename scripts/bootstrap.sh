#!/usr/bin/env bash
set -eo pipefail

cd /srv/root

if [ -z "$APP_ENV" ]; then
  echo "Please set APP_ENV"
  exit 1
fi

if [ -z "$APP_COMPONENT" ]; then
  echo "Please set APP_COMPONENT"
  exit 1
fi

if [[ $PULL_SECRETS_FROM_VAULT -eq 1 ]]; then
  echo "Fetching secrets from vault"
  akatsuki vault get beatmaps-service $APP_ENV -o .env
  echo "Fetched secrets from vault"
  source .env
  echo "Sourced secrets from vault"
fi

/scripts/await-service.sh $DB_HOST $DB_PORT $SERVICE_READINESS_TIMEOUT

if [[ $APP_COMPONENT == "api" ]]; then
  exec /scripts/run-api.sh
elif [[ $APP_COMPONENT == "import_beatmap_tags" ]]; then
  exec python -m app.import_beatmap_tags
elif [[ $APP_COMPONENT == "backfill_beatmapsets" ]]; then
  exec python -m app.backfill_beatmapsets
else
  echo "Unknown APP_COMPONENT: $APP_COMPONENT"
  exit 1
fi
