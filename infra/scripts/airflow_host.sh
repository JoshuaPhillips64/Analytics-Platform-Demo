#!/usr/bin/env bash
# Set up or refresh the Airflow host. Idempotent; runs at every boot via the
# apd-airflow systemd unit it installs. The host is started at 05:40 UTC and
# stopped at 08:00 UTC Mon-Sat by EventBridge Scheduler (personal-website repo).
#
# Secrets are read from SSM on the host, never stored in git:
#   /personal-website/pipeline/db_password            (pipeline_runner role, acts as dbt)
#   /personal-website/pipeline/alpha_vantage_api_key  ("unset" keeps the DAG paused)
set -euo pipefail

REPO_URL="https://github.com/JoshuaPhillips64/Analytics-Platform-Demo.git"
DIR=/opt/apd
REGION="${AWS_REGION:-us-east-1}"
PREFIX=/personal-website/pipeline
DB_HOST="${DB_HOST:-equities-analytics-pg.ct6ga8iyenp9.us-east-1.rds.amazonaws.com}"
S3_BUCKET="${S3_BUCKET:-equities-analytics-raw-5f89135f}"
COMPOSE_VERSION=v2.32.4
BUILDX_VERSION=v0.19.3
log() { echo "[apd-airflow] $*"; }

# 2 GB swap: Airflow + dbt on a 2 GB t3.small needs headroom.
if ! swapon --show | grep -q /swapfile; then
  if [ ! -f /swapfile ]; then
    fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile
  fi
  swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap defaults 0 0' >> /etc/fstab
fi

command -v git >/dev/null || dnf install -y -q git
systemctl enable --now docker >/dev/null
if ! docker compose version >/dev/null 2>&1; then
  log "installing docker compose $COMPOSE_VERSION"
  mkdir -p /usr/local/lib/docker/cli-plugins
  curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-compose \
    "https://github.com/docker/compose/releases/download/${COMPOSE_VERSION}/docker-compose-linux-$(uname -m)"
  chmod +x /usr/local/lib/docker/cli-plugins/docker-compose
fi
BUILDX_HAVE="$(docker buildx version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1 || true)"
if [ -z "$BUILDX_HAVE" ] || [ "$(printf '%s\n' 0.17.0 "$BUILDX_HAVE" | sort -V | head -1)" != 0.17.0 ]; then
  log "installing docker buildx $BUILDX_VERSION"
  case "$(uname -m)" in x86_64) ARCH=amd64 ;; aarch64) ARCH=arm64 ;; *) ARCH="$(uname -m)" ;; esac
  mkdir -p /usr/local/lib/docker/cli-plugins
  curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-buildx \
    "https://github.com/docker/buildx/releases/download/${BUILDX_VERSION}/buildx-${BUILDX_VERSION}.linux-${ARCH}"
  chmod +x /usr/local/lib/docker/cli-plugins/docker-buildx
fi

if [ ! -d "$DIR/.git" ]; then
  git clone -q "$REPO_URL" "$DIR"
fi
git -C "$DIR" fetch -q origin main && git -C "$DIR" reset -q --hard origin/main

param() {
  aws ssm get-parameter --region "$REGION" --with-decryption \
    --name "$PREFIX/$1" --query Parameter.Value --output text
}
AV_KEY="$(param alpha_vantage_api_key)"
mkdir -p /opt/apd-aws  # empty: tasks use the instance role
umask 077
cat > "$DIR/orchestration/.env" <<ENV
AWS_REGION=$REGION
S3_BUCKET=$S3_BUCKET
DB_HOST=$DB_HOST
DB_USER=pipeline_runner
DB_PASSWORD=$(param db_password)
ALPHA_VANTAGE_API_KEY=$AV_KEY
HOST_AWS_DIR=/opt/apd-aws
ENV
umask 022

cd "$DIR/orchestration"
mkdir -p logs && chown -R 50000:0 logs
docker compose build -q airflow-scheduler
# dbt packages aren't committed; the project is mounted read-only, so install
# them through a writable mount of transform/.
docker compose run --rm -q -u root -v "$DIR/transform:/opt/airflow/project/transform" \
  --entrypoint bash airflow-scheduler -c "cd /opt/airflow/project/transform && dbt deps --profiles-dir . >/dev/null"
docker compose run --rm -q airflow-init >/dev/null
docker compose up -d --quiet-pull airflow-metadata airflow-scheduler

for _ in $(seq 1 30); do
  docker compose exec -T airflow-scheduler airflow dags list >/dev/null 2>&1 && break
  sleep 5
done
if [ -n "$AV_KEY" ] && [ "$AV_KEY" != "unset" ]; then
  docker compose exec -T airflow-scheduler airflow dags unpause equities_daily >/dev/null
  log "equities_daily unpaused"
else
  docker compose exec -T airflow-scheduler airflow dags pause equities_daily >/dev/null
  log "Alpha Vantage key not set in SSM; equities_daily stays paused"
fi

UNIT=/etc/systemd/system/apd-airflow.service
if [ ! -f "$UNIT" ]; then
  cat > "$UNIT" <<UNIT
[Unit]
Description=Analytics-Platform-Demo Airflow (refresh code + secrets, start scheduler)
After=docker.service network-online.target
Wants=network-online.target
Requires=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/bash $DIR/infra/scripts/airflow_host.sh
TimeoutStartSec=1500

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable apd-airflow.service >/dev/null
fi
log "ready"
