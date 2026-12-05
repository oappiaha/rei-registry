#!/bin/sh
set -eu
export LC_ALL=C
ROOT=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
PGDATA="$ROOT/.local/postgres"
PGBIN="${REI_PG_BIN:-/opt/homebrew/bin}"
mkdir -p "$ROOT/.local/pgsocket"
case "${1:-status}" in
start)
  if [ ! -f "$PGDATA/PG_VERSION" ]; then
    "$PGBIN/initdb" -D "$PGDATA" -U rei_registry --auth-local=trust --auth-host=trust > "$ROOT/.local/initdb.log"
  fi
  if ! "$PGBIN/pg_ctl" -D "$PGDATA" status >/dev/null 2>&1; then
    "$PGBIN/pg_ctl" -D "$PGDATA" -l "$ROOT/.local/postgres.log" -o "-h 127.0.0.1 -p 55432 -k $ROOT/.local/pgsocket" start
  fi
  if [ "$("$PGBIN/psql" -h 127.0.0.1 -p 55432 -U rei_registry -d postgres -Atc "SELECT 1 FROM pg_database WHERE datname='rei_registry_foundation'")" != "1" ]; then
    "$PGBIN/createdb" -h 127.0.0.1 -p 55432 -U rei_registry rei_registry_foundation
  fi
  ;;
stop) "$PGBIN/pg_ctl" -D "$PGDATA" stop -m fast ;;
status) "$PGBIN/pg_ctl" -D "$PGDATA" status ;;
*) echo "usage: $0 start|stop|status" >&2; exit 2 ;;
esac
