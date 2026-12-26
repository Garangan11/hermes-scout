#!/bin/sh
# Send both Hermes Scout traces (buggy + fixed) to Sentry.
# Prereq: /root/sentry-challenge/.env chmod 600 containing SENTRY_DSN=...
# The DSN value is never printed by this script.
set -eu
cd /root/sentry-challenge
if [ ! -f .env ]; then
  echo "MISSING: /root/sentry-challenge/.env with SENTRY_DSN=... (chmod 600)"
  exit 1
fi
chmod 600 .env
set -a
. ./.env
set +a
if [ -z "${SENTRY_DSN:-}" ]; then
  echo "EMPTY: SENTRY_DSN not set in /root/sentry-challenge/.env"
  exit 1
fi
# keep the original pre-DSN local traces that back the draft numbers
mkdir -p traces/pre-dsn
cp -n traces/trace-buggy.json traces/trace-fixed.json traces/pre-dsn/ 2>/dev/null || true
.venv/bin/python agent.py --mode buggy
.venv/bin/python agent.py --mode fixed
echo "DONE: both modes sent. Check Sentry Explore > AI Agents,"
echo "conversations hermes-scout-buggy-* and hermes-scout-fixed-*"
