#!/usr/bin/env bash
# Deploy this checkout to the kiln, with an automatic way back.
#
# A timer that reboots the kiln is started before the new system is tried. `test`
# leaves the boot default alone, so if the new system breaks the network, that
# reboot brings the old one back. Only the exact system that passed the test
# becomes the boot default. Runbook: docs/nixos.md.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: nix/deploy.sh [options]

  --host USER@HOST      the kiln (default: $KILN_HOST or kelchm@kiln.netbird.cloud)
  --build-host HOST     the aarch64-linux builder (default: spark-nix)
  --build-local         build with this machine's own Nix builders instead
  --dry-run             build and read the kiln's state, but change nothing on it
  --drill               stop after the test and let the reboot roll it back
  --allow-unknown-heat  EMERGENCY ONLY. Deploy although the kiln cannot tell
                        whether heat is on, such as when Moonraker is down. Look
                        at the kiln first. Nothing overrides heat that is on.
EOF
}

host=${KILN_HOST:-kelchm@kiln.netbird.cloud}
build_host=spark-nix
dry_run=false drill=false allow_unknown=false
while [ $# -gt 0 ]; do
  case $1 in
    --host) host=${2:?--host needs a value}; shift ;;
    --build-host) build_host=${2:?--build-host needs a value}; shift ;;
    --build-local) build_host= ;;
    --dry-run) dry_run=true ;;
    --drill) drill=true ;;
    --allow-unknown-heat) allow_unknown=true ;;
    -h | --help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done

cd "$(dirname "$0")/.."
units="klipper klipper-mcu moonraker nginx netbird"
run_id=$(date +%s)-$$
# Not `shutdown -r +5`: that locks out everyone but root for its last 5 minutes.
rollback=kiln-deploy-rollback
scheduled=false

say() { printf '\n== %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

# One shared connection: a burst of new SSH connections looks like a port scan.
ssh_opts=(
  -o BatchMode=yes -o ConnectTimeout=10
  -o ServerAliveInterval=15 -o ServerAliveCountMax=4
  -o ControlMaster=auto -o "ControlPath=$HOME/.ssh/cm-%C" -o ControlPersist=5m
)
export NIX_SSHOPTS="${ssh_opts[*]}"

# Runs a script from stdin on the kiln, with arguments.
kiln() { ssh "${ssh_opts[@]}" "$host" bash -s -- "$@"; }

on_exit() {
  status=$?
  if [ "$status" -ne 0 ] && $scheduled; then
    cat >&2 <<EOF

The kiln's rollback timer is still set: it will reboot into its old system. Leave
it alone, then check it about 7 minutes from now. If it is healthy and you want
to stop the reboot: ssh $host sudo systemctl stop $rollback.timer
EOF
  fi
}
trap on_exit EXIT

# Only "cannot tell" (20) can be overridden: never heat that is on (10), and never
# a kiln that did not answer.
check_heat() {
  local heat rc=0
  heat=$(kiln <<<'kiln-heat-check') || rc=$?
  if [ "$rc" -eq 0 ]; then
    echo "heat is $heat"
  elif [ "$rc" -eq 20 ] && $allow_unknown; then
    echo "WARNING: continuing although heat is ${heat:-unknown}" >&2
  else
    die "refusing to deploy: heat is ${heat:-unreadable} (exit $rc)"
  fi
}

# The new system has no WiFi without these, and would only be rolled back.
git ls-files --error-unmatch nix/secrets/kiln.yaml >/dev/null 2>&1 \
  || die "nix/secrets/kiln.yaml is missing or not in git; see docs/nixos.md"

say "Checking the kiln at $host"
check_heat
before=$(kiln "$rollback.timer" <<'EOF'
set -eu
if [ -e /run/systemd/shutdown/scheduled ] || [ "$(systemctl is-active "$1")" != inactive ]; then
  echo "a reboot or shutdown is already scheduled" >&2
  exit 1
fi
cat /proc/sys/kernel/random/boot_id
readlink -f /run/current-system
curl -sf -m 5 http://127.0.0.1:7125/printer/info | grep -o '"state": *"ready"' || echo "not ready"
EOF
) || die "could not read the kiln's state"
boot_id=$(sed -n 1p <<<"$before")
old_system=$(sed -n 2p <<<"$before")
klippy_was_ready=false
case $before in *'"ready"'*) klippy_was_ready=true ;; esac
echo "running $old_system"
echo "Klippy ready: $klippy_was_ready"

say "Building"
build=(nix build --accept-flake-config --no-link --print-out-paths
  .#nixosConfigurations.kiln.config.system.build.toplevel)
if [ -n "$build_host" ]; then
  build+=(--eval-store auto --store "ssh-ng://$build_host")
fi
new_system=$("${build[@]}")
echo "built $new_system"

if $dry_run; then
  say "Dry run: nothing was changed on the kiln"
  exit 0
fi

# Copied first: over WiFi this can outlast the five minutes below.
say "Copying to the kiln"
from=()
if [ -n "$build_host" ]; then from=(--from "ssh-ng://$build_host"); fi
nix copy --no-check-sigs ${from[@]+"${from[@]}"} --to "ssh-ng://$host" "$new_system"

say "Setting a timer to reboot in 5 minutes, in case the new system is unreachable"
check_heat
kiln "$rollback" "$boot_id" <<'EOF' || die "could not set the rollback timer; look for $rollback.timer on the kiln"
set -eu
[ "$(cat /proc/sys/kernel/random/boot_id)" = "$2" ] || { echo "the kiln has rebooted" >&2; exit 1; }
sudo systemd-run --unit="$1" --on-active=5m --timer-property=AccuracySec=1s \
  --description="kiln deploy rollback reboot" systemctl reboot
systemctl is-active --quiet "$1.timer"
EOF
scheduled=true

say "Trying the new system"
# In a unit of its own, so it finishes and records its result even if NetBird
# restarts and drops this connection.
kiln "$new_system" "$run_id" <<'EOF' || die "could not start the new system"
sudo systemd-run --collect --unit="kiln-deploy-test-$2" --setenv=PATH="$PATH" \
  --expand-environment=no --description="kiln deploy test" bash -c '
    rc=0
    "$1/bin/switch-to-configuration" test || rc=$?
    mkdir -p "${2%/*}" && echo "$rc" > "$2.tmp" && mv "$2.tmp" "$2"
  ' bash "$1" "/run/kiln-deploy/test.$2.rc"
EOF

say "Checking the new system over a new connection"
# The old connection could outlive a broken firewall or sshd.
ssh "${ssh_opts[@]}" -O exit "$host" 2>/dev/null || true
sleep 10
check_health() {
  # shellcheck disable=SC2086 # one argument per unit
  kiln "$new_system" "$run_id" "$boot_id" "$klippy_was_ready" $units <<'EOF'
want_system=$1 run_id=$2 want_boot=$3 want_ready=$4
shift 4
for _ in $(seq 36); do
  if [ "$(cat /proc/sys/kernel/random/boot_id)" != "$want_boot" ]; then
    echo "the kiln has already rebooted" >&2
    exit 1
  fi
  problems=
  rc=$(cat "/run/kiln-deploy/test.$run_id.rc" 2>/dev/null) || rc=
  case $rc in
    0) ;;
    "") problems=" still-activating" ;;
    *)
      journalctl --no-pager -o cat -n 30 -u "kiln-deploy-test-$run_id" >&2
      echo "switch-to-configuration test failed with exit $rc" >&2
      exit 1
      ;;
  esac
  [ "$(readlink -f /run/current-system)" = "$want_system" ] || problems="$problems old-system-running"
  for unit in "$@"; do
    [ "$(systemctl is-active "$unit.service")" = active ] || problems="$problems $unit"
  done
  if [ "$want_ready" = true ]; then
    curl -sf -m 5 http://127.0.0.1:7125/printer/info | grep -q '"state": *"ready"' || problems="$problems klippy-not-ready"
  fi
  if [ -z "$problems" ]; then echo "healthy"; exit 0; fi
  sleep 5
done
echo "not healthy:$problems" >&2
exit 1
EOF
}
# ssh exits 255 when the connection itself fails, as it does if NetBird is still
# restarting. Any other failure is the kiln's own answer.
for attempt in 1 2 3 4; do
  rc=0
  check_health || rc=$?
  if [ "$rc" -ne 255 ] || [ "$attempt" -eq 4 ]; then break; fi
  echo "no connection; trying again in 30 s"
  sleep 30
done
[ "$rc" -eq 0 ] || die "the new system is not healthy"

if $drill; then
  say "Drill: leaving the rollback timer set"
  echo "In about 7 minutes the kiln should be back on $old_system"
  echo "Check: ssh $host readlink -f /run/current-system"
  exit 0
fi

say "Cancelling the rollback"
kiln "$rollback" "$boot_id" <<'EOF' || die "could not confirm that the rollback was cancelled"
set -eu
[ "$(cat /proc/sys/kernel/random/boot_id)" = "$2" ] || { echo "the kiln has already rebooted" >&2; exit 1; }
# A timer that has already gone off must not pass for a cancelled one.
systemctl is-active --quiet "$1.timer" || { echo "the rollback timer is not running" >&2; exit 1; }
sudo systemctl stop "$1.timer"
for unit in "$1.timer" "$1.service"; do
  state=$(systemctl is-active "$unit") || true
  [ "$state" = inactive ] || { echo "$unit is still ${state:-unknown}" >&2; exit 1; }
done
EOF
scheduled=false

say "Making it the boot default"
not_default="The new system is running and healthy, but may not be the boot default.
Deploy again once heat is off, or a reboot may bring back $old_system"
(check_heat) || die "$not_default"
# The very system that was tested, not a second evaluation of this checkout. It is
# already running, so `boot` only writes the boot files, in a unit that finishes
# even if the connection drops.
kiln "$new_system" "$run_id" <<'EOF' || die "$not_default"
set -eu
sudo nix-env -p /nix/var/nix/profiles/system --set "$1"
sudo systemd-run --collect --wait --unit="kiln-deploy-boot-$2" --setenv=PATH="$PATH" \
  --description="kiln deploy boot default" "$1/bin/switch-to-configuration" boot
[ "$(readlink -f /nix/var/nix/profiles/system)" = "$1" ]
EOF

say "Deployed $new_system"
