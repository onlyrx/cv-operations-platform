#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")"
docker compose -f compose.local.yaml up --build -d
printf '%s\n' \
  'CV Operations Platform is ready at http://127.0.0.1:8088/' \
  'First login: admin / 123' \
  'The platform requires a new password before loading business modules.'

