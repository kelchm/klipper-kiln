#!/usr/bin/env bash
# Deploy this checkout to the kiln, with an automatic way back.
#
# A reboot is scheduled on the kiln before the new system is tried. `test` leaves
# the boot default alone, so if the new system breaks the network, that reboot
# brings the old one back. Runbook: docs/nixos.md.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: nix/deploy.sh [options]

  --host USER@HOST      the kiln (default: $KILN_HOST or kelchm@kiln.netbird.cloud)
  --build-host HOST     the aarch64-linux builder (default: spark-nix)
  --build-local         build with this machine's own Nix builders instead
  --dry-run             build and read the kiln's state, but change nothing on it
  --drill               stop after the test and let the reboot roll it back
  --ignore-heat-check   EMERGENCY ONLY. Deploy even if heat is on or cannot be
                        read. Klipper may restart, which ends a firing. Look at
                        the kiln first.
EOF
}

host=${KILN_HOST:-kelchm@kiln.netbird.cloud}
build_host=spark-nix
dry_run=false drill=false ignore_heat=false
while [ $# -gt 0 ]; do
  case $1 in
    --host) host=${2:?--host needs a value}; shift ;;
    --build-host) build_host=${2:?--build-host needs a value}; shift ;;
    --build-local) build_host= ;;
    --dry-run) dry_run=true ;;
    --drill) drill=true ;;
    --ignore-heat-check) ignore_heat=true ;;
    -h | --help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done

cd "$(dirname "$0")/.."
units="klipper klipper-mcu moonraker nginx netbird"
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

The kiln still has a reboot scheduled, and will come back on its old system.
Leave it alone, then check it about 7 minutes from now. If it is healthy and you
want to stop the reboot: ssh $host sudo shutdown -c
EOF
  fi
}
trap on_exit EXIT

check_heat() {
  local heat
  if heat=$(kiln <<<'kiln-heat-check'); then
    echo "heat is $heat"
  elif $ignore_heat; then
    echo "WARNING: continuing although heat is ${heat:-unreadable}" >&2
  else
    die "refusing to deploy: heat is ${heat:-unreadable}"
  fi
}

rebuild() {
  local args=("$1" --flake .#kiln --target-host "$host" --sudo --accept-flake-config)
  if [ -n "$build_host" ]; then args+=(--build-host "$build_host"); fi
  nix run --inputs-from . nixpkgs#nixos-rebuild-ng -- "${args[@]}"
}

# The new system has no WiFi without these, and would only be rolled back.
git ls-files --error-unmatch nix/secrets/kiln.yaml >/dev/null 2>&1 \
  || die "nix/secrets/kiln.yaml is missing or not in git; see docs/nixos.md"

say "Checking the kiln at $host"
check_heat
before=$(kiln <<'EOF'
set -eu
if [ -e /run/systemd/shutdown/scheduled ]; then
  echo "a reboot or shutdown is already scheduled" >&2
  exit 1
fi
readlink -f /run/current-system
curl -sf -m 5 http://127.0.0.1:7125/printer/info | grep -o '"state": *"ready"' || echo "not ready"
EOF
) || die "could not read the kiln's state"
old_system=$(head -n 1 <<<"$before")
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

say "Scheduling a reboot in 5 minutes, in case the new system is unreachable"
check_heat
scheduled=true
kiln <<<'sudo shutdown -r +5 "kiln nixos-rebuild rollback safety"'

say "Trying the new system"
# NetBird may restart and drop this connection, so the health check decides.
rebuild test || echo "nixos-rebuild test reported a failure; checking the kiln itself"

say "Checking the new system over a new connection"
# The old connection could outlive a broken firewall or sshd.
ssh "${ssh_opts[@]}" -O exit "$host" 2>/dev/null || true
sleep 10
# shellcheck disable=SC2086 # one argument per unit
kiln "$new_system" "$klippy_was_ready" $units <<'EOF' || die "the new system is not healthy"
want_system=$1 want_ready=$2
shift 2
for _ in $(seq 18); do
  problems=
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

if $drill; then
  say "Drill: leaving the reboot scheduled"
  echo "In about 7 minutes the kiln should be back on $old_system"
  echo "Check: ssh $host readlink -f /run/current-system"
  exit 0
fi

say "Cancelling the reboot"
kiln <<'EOF' || die "could not confirm that the reboot was cancelled"
sudo shutdown -c
sleep 1
[ ! -e /run/systemd/shutdown/scheduled ]
EOF
scheduled=false

say "Making it the boot default"
rebuild switch
boot_default=$(kiln <<<'readlink -f /nix/var/nix/profiles/system')
[ "$boot_default" = "$new_system" ] || die "the boot default is still $boot_default"

say "Deployed $new_system"
