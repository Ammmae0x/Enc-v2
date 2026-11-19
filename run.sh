#!/usr/bin/env bash
set -euo pipefail

# Only clear terminal when attached to an interactive TTY outside cloud PaaS log streams
if [ -t 1 ] && [ -z "${RAILWAY_ENVIRONMENT:-}" ] && [ -z "${RAILWAY_PROJECT_ID:-}" ] && [ -n "${TERM:-}" ]; then
  clear || true
fi

# Skip runtime git self-update on Railway (deployments are built directly from GitHub)
if [ -z "${RAILWAY_ENVIRONMENT:-}" ] && [ -z "${RAILWAY_PROJECT_ID:-}" ] && [ -z "${RAILWAY_SERVICE_ID:-}" ]; then
  python3 update.py
fi

exec python3 -m bot
