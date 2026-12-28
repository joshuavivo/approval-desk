#!/bin/bash
# Run a command against a throwaway local Postgres, then remove it.
#   scripts/with-pg.sh .venv/bin/pytest -q
# The server listens on no TCP port. It is reached only through a Unix socket
# inside a directory that only this user can open, so "trust" auth is not
# reachable by other local users.
command -v initdb >/dev/null || { echo "Postgres binaries (initdb, pg_ctl) not found" >&2; exit 2; }
umask 077
# /tmp, not $TMPDIR: a Unix socket path has a ~100 character limit.
dir=$(mktemp -d /tmp/adpg.XXXXXX) || exit 2
chmod 700 "$dir"
cleanup() { pg_ctl -D "$dir/data" -m fast stop >/dev/null 2>&1; rm -rf "$dir"; }
trap cleanup EXIT
initdb -D "$dir/data" -U desk -A trust >"$dir/init.log" 2>&1 || { cat "$dir/init.log" >&2; exit 2; }
pg_ctl -D "$dir/data" -o "-c listen_addresses='' -k '$dir' -c unix_socket_permissions=0700 -c max_connections=400" \
  -l "$dir/pg.log" -w start >/dev/null 2>&1 || { echo "could not start Postgres:" >&2; cat "$dir/pg.log" >&2; exit 2; }
createdb -h "$dir" -U desk desk || exit 2
export DATABASE_URL="postgresql://desk@/desk?host=$dir"
"$@"
