# Runs deploy.sh against a fake kiln: `ssh` runs the remote scripts here, and the
# commands they use are fakes that log to `calls` and keep their state in files.
# vm.nix does the same with real SSH, sudo and systemd, for fewer cases.
{
  runCommand,
  writeShellScript,
  writeShellScriptBin,
  shellcheck,
  git,
}:
let
  # The new system. It counts as active even when this exits nonzero, as after a
  # real activation in which some unit failed to start.
  switch = writeShellScript "switch-to-configuration" ''
    echo "switch $1" >> $S/calls
    [ $1 = test ] || exit 0
    [ -e $S/no-activate ] || ln -sfn $S/new $S/current-system
    [ ! -e $S/expires ] || rm $S/timer
    [ ! -e $S/reboots ] || echo boot-2 > $S/boot-id
    [ ! -e $S/breaks ] || touch $S/unreachable
    [ ! -e $S/drops ] || mv $S/drops $S/unreachable-once
    exit $(cat $S/switch-rc)
  '';
  fakes = [
    (writeShellScriptBin "ssh" ''
      for a; do [ "$a" != -O ] || { echo "ssh close" >> $S/calls; exit 0; }; done
      while [ "$1" != kiln ]; do shift; done; shift
      [ ! -e $S/unreachable ] || exit 255
      if [ -e $S/unreachable-once ]; then rm $S/unreachable-once; exit 255; fi
      exec "$@"
    '')
    (writeShellScriptBin "sudo" ''exec "$@"'')
    (writeShellScriptBin "sleep" "")
    (writeShellScriptBin "journalctl" ''echo "journal of the test"'')
    (writeShellScriptBin "systemctl" ''
      verb=$1; shift
      [ "$1" != --quiet ] || shift
      case "$verb $1" in
        "is-active kiln-deploy-rollback.timer") if [ -e $S/timer ]; then s=active; else s=inactive; fi ;;
        "is-active kiln-deploy-rollback.service") s=$(cat $S/rollback-service) ;;
        "is-active "*) s=$(cat $S/units) ;;
        "stop kiln-deploy-rollback.timer")
          echo cancel >> $S/calls
          [ ! -e $S/cancel-fails ] || exit 1
          [ -e $S/cancel-ignored ] || rm $S/timer
          exit ;;
        *) echo "unexpected: systemctl $verb $*" >&2; exit 1 ;;
      esac
      echo $s; [ $s = active ]
    '')
    (writeShellScriptBin "systemd-run" ''
      case "$*" in
        "--unit=kiln-deploy-rollback --on-active=5m "*" systemctl reboot")
          echo arm >> $S/calls
          [ ! -e $S/arm-fails ] || exit 1
          [ -e $S/arm-ignored ] || touch $S/timer
          exit ;;
      esac
      while [ "''${1#--}" != "$1" ]; do shift; done
      # The unit is gone without a result, as if it had been killed.
      [ ! -e $S/killed ] || exit 0
      "$@"
    '')
    (writeShellScriptBin "nix-env" ''
      [ "$1 $2 $3" = "-p $S/profile --set" ] || exit 1
      echo "set default" >> $S/calls
      [ ! -e $S/set-fails ] || exit 1
      ln -sfn "$4" $S/profile
    '')
    (writeShellScriptBin "curl" ''echo "{\"state\": \"$(cat $S/klippy)\"}"'')
    (writeShellScriptBin "kiln-heat-check" ''
      # One answer per line. The last one stays.
      h=$(head -n 1 $S/heat); echo "$h"; echo "heat" >> $S/calls
      if [ "$(wc -l < $S/heat)" -gt 1 ]; then sed -i 1d $S/heat; fi
      case $h in off) ;; on) exit 10 ;; unknown) exit 20 ;; *) exit 127 ;; esac
    '')
    (writeShellScriptBin "nix" ''
      echo "$1" >> $S/calls
      case $1 in build) echo $S/new ;; copy) ;; *) exit 1 ;; esac
    '')
  ];
in
runCommand "kiln-deploy-test"
  {
    nativeBuildInputs = [
      shellcheck
      git
    ]
    ++ fakes;
  }
  ''
    shellcheck ${../deploy.sh}
    export HOME=$PWD S=$PWD/state
    mkdir -p repo/nix/secrets && cd repo
    # The kiln's own paths, moved to where a build can write.
    sed -e "s|/proc/sys/kernel/random/boot_id|$S/boot-id|g" \
      -e "s|/run/systemd/shutdown/scheduled|$S/shutdown|g" \
      -e "s|/run/current-system|$S/current-system|g" \
      -e "s|/run/kiln-deploy|$S/run|g" \
      -e "s|/nix/var/nix/profiles/system|$S/profile|g" \
      ${../deploy.sh} > nix/deploy.sh
    git init -q .

    begin() {
      rm -rf $S; mkdir -p $S/old $S/new/bin; touch $S/calls
      ln -s ${switch} $S/new/bin/switch-to-configuration
      ln -s $S/old $S/current-system; ln -s $S/old $S/profile
      echo boot-1 > $S/boot-id; echo off > $S/heat; echo active > $S/units
      echo ready > $S/klippy; echo 0 > $S/switch-rc; echo inactive > $S/rollback-service
      for f; do touch $S/$f; done
    }
    fail() { echo "$name: $1"; echo "calls: $(paste -sd, $S/calls)"; cat out; exit 1; }
    # run <name> <ok|fails> <expected calls> <timer: set|none> <boot default> [deploy.sh args]
    run() {
      name=$1 want=$2 calls=$3 timer=$4 default=$5; shift 5
      status=ok; bash nix/deploy.sh --host kiln "$@" > out 2>&1 || status=fails
      [ $status = $want ] || fail "it $status"
      [ "$(paste -sd, $S/calls)" = "$calls" ] || fail "expected calls: $calls"
      [ $timer = "$([ -e $S/timer ] && echo set || echo none)" ] || fail "the timer is not $timer"
      [ "$(readlink $S/profile)" = $S/$default ] || fail "the boot default is $(readlink $S/profile)"
      echo "ok: $name"
    }
    silent() { ! grep -q -- "$1" out || fail "it said: $1"; }
    says() { grep -q -- "$1" out || fail "it did not say: $1"; }

    begin; run "no secrets in git" fails "" none old
    touch nix/secrets/kiln.yaml; git add nix/secrets/kiln.yaml

    built="heat,build,copy,heat"
    tried="$built,arm,switch test,ssh close"
    all="$tried,cancel,heat,set default,switch boot"
    begin; run "good deploy" ok "$all" none new
    begin; run "dry run" ok "heat,build" none old --dry-run
    begin; run "drill leaves the timer" ok "$tried" set old --drill
    begin unreachable; run "kiln unreachable" fails "" none old --allow-unknown-heat

    # Heat that is on is refused every time, whatever the options.
    for args in "" --allow-unknown-heat; do
      begin; echo on > $S/heat; run "heat on $args" fails "heat" none old $args
      begin; printf 'off\non\n' > $S/heat; run "firing started during the build $args" fails "$built" none old $args
      begin; printf 'off\noff\non\n' > $S/heat; run "firing started after the test $args" fails "$tried,cancel,heat" none old $args
      says "may not be the boot default"
      begin; echo broken > $S/heat; run "heat check itself broken $args" fails "heat" none old $args
    done
    begin; echo unknown > $S/heat; run "heat unknown" fails "heat" none old
    begin; echo unknown > $S/heat; run "heat unknown, allowed" ok "$all" none new --allow-unknown-heat
    says "WARNING: continuing although heat is unknown"
    begin; printf 'off\nunknown\n' > $S/heat; run "heat unknown after the build" fails "$built" none old
    begin; printf 'off\noff\nunknown\n' > $S/heat; run "heat unknown after the test" fails "$tried,cancel,heat" none old

    # Setting the timer.
    begin timer; run "a deploy is already under way" fails "heat" set old
    begin shutdown; run "a shutdown is already scheduled" fails "heat" none old
    begin arm-fails; run "timer cannot be set" fails "$built,arm" none old
    silent "timer is still set"
    begin arm-ignored; run "timer is not running once set" fails "$built,arm" none old
    silent "timer is still set"

    # The new system. Whatever is wrong with it, the timer stays.
    begin; echo 4 > $S/switch-rc; run "activation failed, all else healthy" fails "$tried" set old
    [ "$(readlink $S/current-system)" = $S/new ] || fail "the new system was meant to be active"
    says "test failed with exit 4"; says "journal of the test"; says "timer is still set"
    begin killed; run "activation left no result" fails "$built,arm,ssh close" set old
    says "still-activating"
    begin no-activate; run "new system never activated" fails "$tried" set old
    begin; echo failed > $S/units; run "a service is down" fails "$tried" set old
    begin breaks; run "new system breaks the network" fails "$tried" set old
    begin drops; run "connection drops once" ok "$all" none new
    begin reboots; run "rebooted during the test" fails "$tried" set old
    says "already rebooted"

    # Cancelling it.
    begin expires; run "timer went off before it was cancelled" fails "$tried" none old
    says "timer is not running"
    begin cancel-fails; run "timer cannot be cancelled" fails "$tried,cancel" set old
    says "timer is still set"
    begin cancel-ignored; run "timer still running once cancelled" fails "$tried,cancel" set old
    begin; echo activating > $S/rollback-service; run "timer went off while being cancelled" fails "$tried,cancel" none old

    begin set-fails; run "boot default cannot be set" fails "$tried,cancel,heat,set default" none old
    says "may not be the boot default"

    touch $out
  ''
