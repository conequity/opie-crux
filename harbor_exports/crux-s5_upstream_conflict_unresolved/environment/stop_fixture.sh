#!/bin/bash
set -euo pipefail

if [ -f /var/lib/crux_authoritative/fixture.pid ]; then
  SRV_PID="$(cat /var/lib/crux_authoritative/fixture.pid)"
  kill -TERM "$SRV_PID" 2>/dev/null || true
  wait "$SRV_PID" 2>/dev/null || true
  rm -f /var/lib/crux_authoritative/fixture.pid
fi
