#!/bin/sh
set -eu

if [ $# -lt 1 ]; then
  cat >&2 <<'EOF'
Usage:
  upgrade_open_webui.sh /path/to/open_webui-*.whl [--tag <tag>]

This is a convenience wrapper that:
  1) Pins the Poetry env to the given wheel (no frontend build on this server)
  2) Re-applies local deployment tweaks and restarts the service

EOF
  exit 2
fi

WHEEL="$1"
shift

TAG_ARGS=""
if [ "${1:-}" = "--tag" ]; then
  TAG="${2:-}"
  [ -n "$TAG" ] || { echo "error: --tag requires a value" >&2; exit 2; }
  TAG_ARGS="--tag $TAG"
fi

cd /var/www/open-webui

S6_SERVICES="open-webui open-webui-livekit-server open-webui-livekit-portal open-webui-livekit-agent open-webui-pressure-watch open-webui-serper-tool"
S6_UP_BEFORE=""
S6_RECOVERY_DONE=0

# Bring every service recorded as up back up however we leave this script.
#
# The stop loop below takes the whole stack down (open-webui, the livekit trio,
# serper tool, pressure watch) before pinning the wheel. Under `set -e` any
# failure in pin_open_webui_wheel.sh (poetry lock/install is memory-hungry on
# this host) or reapply_after_open_webui_upgrade.sh used to abort the script
# right there, leaving everything stopped: a full outage from a failed upgrade.
# reapply now exits nonzero on OAuth anchor drift (--fail-on-unpatched), so that
# path is reachable by design and must not take the stack down with it.
#
# `s6-svc -u` only sets the wanted-up flag, so running it against a service that
# is already up (reapply itself ends with `s6-svc -r /service/open-webui`) is a
# no-op -- it cannot double-start anything. The guard below additionally makes
# the recovery body run at most once.
restore_s6_services() {
  s6_status=$?
  trap - EXIT
  if [ "$S6_RECOVERY_DONE" = "1" ]; then
    exit "$s6_status"
  fi
  S6_RECOVERY_DONE=1

  if [ "$s6_status" -ne 0 ]; then
    echo "[error] upgrade failed (status $s6_status); restoring previously-running services" >&2
  fi

  for svc in $S6_UP_BEFORE; do
    if sudo test -d "/service/$svc"; then
      echo "[info] Starting s6 service: $svc"
      sudo s6-svc -u "/service/$svc" || true
    fi
  done

  # Recovery must not mask the failure: a botched upgrade still exits nonzero so
  # anchor drift and install errors stay loud.
  exit "$s6_status"
}

trap restore_s6_services EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

for svc in $S6_SERVICES; do
  if sudo test -d "/service/$svc"; then
    if [ "$(sudo s6-svstat -o up "/service/$svc")" = "true" ]; then
      S6_UP_BEFORE="$S6_UP_BEFORE $svc"
    fi

    echo "[info] Stopping s6 service: $svc"
    sudo s6-svc -d "/service/$svc" || true
  fi
done

./deploy/pin_open_webui_wheel.sh "$WHEEL" $TAG_ARGS
./deploy/reapply_after_open_webui_upgrade.sh

for svc in $S6_SERVICES; do
  if sudo test -d "/service/$svc" && sudo test -d "/var/www/open-webui/deploy/s6/$svc"; then
    echo "[info] Syncing s6 template: $svc"
    sudo cp -a "/var/www/open-webui/deploy/s6/$svc/." "/service/$svc/" || true
  fi
done

# Services are started by restore_s6_services (EXIT trap) so that the success
# path and every failure path go through exactly the same recovery.
