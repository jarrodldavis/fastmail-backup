#!/bin/sh
set -eu

if [ "${1:-}" = "pytest" ]; then
  if ! command -v pytest >/dev/null 2>&1; then
    echo "pytest is only installed in the dev Docker target" >&2
    exit 127
  fi
  exec "$@"
fi

exec fastmail-backup "$@"
