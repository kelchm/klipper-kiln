# Runs deploy.sh against a fake kiln: `ssh` runs the remote scripts here, and the
# commands they use are fakes that log to `calls` and read state from files.
{
  runCommand,
  writeShellScriptBin,
  shellcheck,
  git,
}:
let
  fakes = [
    (writeShellScriptBin "ssh" ''
      for a; do [ "$a" != -O ] || { echo "ssh close" >> $S/calls; exit 0; }; done
      while [ "$1" != kiln ]; do shift; done; shift
      [ ! -e $S/unreachable ] || exit 255
      exec "$@"
    '')
    (writeShellScriptBin "sudo" ''exec "$@"'')
    (writeShellScriptBin "shutdown" ''echo "shutdown $1" >> $S/calls'')
    (writeShellScriptBin "sleep" "")
    (writeShellScriptBin "systemctl" "cat $S/units")
    (writeShellScriptBin "curl" ''echo "{\"state\": \"$(cat $S/klippy)\"}"'')
    (writeShellScriptBin "kiln-heat-check" ''
      # A second line, if any, is the answer from the second call on.
      head -n 1 $S/heat; h=$(head -n 1 $S/heat)
      if [ "$(wc -l < $S/heat)" -gt 1 ]; then sed -i 1d $S/heat; fi
      [ "$h" = off ]
    '')
    (writeShellScriptBin "readlink" ''
      case $2 in /run/current-system) cat $S/running ;; *) cat $S/default ;; esac
    '')
    (writeShellScriptBin "nix" ''
      case $1 in
        build) echo "build" >> $S/calls; echo new ;;
        copy) echo "copy" >> $S/calls ;;
        run)
          for a; do case $a in test | switch) mode=$a ;; esac; done
          echo "rebuild $mode" >> $S/calls
          [ ! -e $S/breaks ] || touch $S/unreachable
          [ -e $S/no-activate ] || echo new > $S/running
          [ $mode = test ] || echo new > $S/default
          [ ! -e $S/rebuild-fails ] ;;
      esac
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
    cp ${../deploy.sh} nix/deploy.sh
    git init -q .

    # run <name> <expected exit status> <expected calls> [deploy.sh args]
    begin() { rm -rf $S; mkdir $S; touch $S/calls; echo off > $S/heat; echo active > $S/units; echo ready > $S/klippy; echo old > $S/running; echo old > $S/default; }
    run() {
      name=$1 want=$2 calls=$3; shift 3
      status=0; bash nix/deploy.sh --host kiln "$@" > out 2>&1 || status=$?
      got=$(paste -sd, $S/calls)
      if [ $status -ne $want ] || [ "$got" != "$calls" ]; then
        echo "$name: status $status, calls $got"; cat out; exit 1
      fi
      echo "ok: $name"
    }

    begin; run "no secrets in git" 1 ""
    touch nix/secrets/kiln.yaml; git add nix/secrets/kiln.yaml

    tried="build,copy,shutdown -r,rebuild test,ssh close"
    begin; run "good deploy" 0 "$tried,shutdown -c,rebuild switch"
    begin; echo on > $S/heat; run "heat on" 1 ""
    begin; echo unknown > $S/heat; run "heat unknown" 1 ""
    begin; printf 'off\non\n' > $S/heat; run "firing started during the build" 1 "build,copy"
    begin; echo on > $S/heat; run "emergency override" 0 "$tried,shutdown -c,rebuild switch" --ignore-heat-check
    begin; touch $S/unreachable; run "kiln unreachable" 1 ""
    begin; run "dry run" 0 "build" --dry-run
    begin; touch $S/breaks; run "new system breaks the network" 1 "$tried"
    grep -q "still has a reboot scheduled" out
    begin; touch $S/rebuild-fails; run "connection dropped, new system fine" 1 "$tried,shutdown -c,rebuild switch"
    begin; touch $S/no-activate; run "new system never activated" 1 "$tried"
    begin; echo failed > $S/units; run "a service is down" 1 "$tried"
    begin; run "drill leaves the reboot" 0 "$tried" --drill

    touch $out
  ''
