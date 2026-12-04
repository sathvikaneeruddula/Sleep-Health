#!/bin/sh
set -eu
cd "$(dirname "$0")"
export SLEEP_DATABASE="${SLEEP_DATABASE:-instance/sleep_health.sqlite}"
python prepare_hosted_demo.py
exec gunicorn 'app:create_app()' --bind "0.0.0.0:${PORT:-10000}" --workers 1
