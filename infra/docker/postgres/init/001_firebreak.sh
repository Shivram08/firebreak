#!/bin/sh
# Runs once on a fresh volume. SQL lives in /firebreak-sql so the entrypoint
# doesn't run it without the password variables.
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v gt_writer_pw="$GT_WRITER_PASSWORD" \
  -v gt_reader_pw="$GT_READER_PASSWORD" \
  -v app_pw="$APP_DB_PASSWORD" \
  -f /firebreak-sql/001_roles.sql \
  -f /firebreak-sql/002_ground_truth.sql \
  -f /firebreak-sql/003_app_baselines.sql
