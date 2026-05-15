#!/bin/sh
set -eu

if [ "${1:-}" = "pytest" ]; then
  exec "$@"
fi

exec fastmail-backup "$@"
