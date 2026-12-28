# Walks the recovery ladder with fake system tools, and checks when it reboots.
{
  runCommand,
  callPackage,
  writeShellScriptBin,
  bash,
  lib,
}:
let
  # Each fake logs its call. Files in $PWD set what the check sees.
  fake =
    name: body:
    writeShellScriptBin name ''
      echo "${name} $*" >> calls
      ${body}
    '';
  recovery = callPackage ../packages/wifi-recovery.nix {
    runDir = "run";
    logDir = "log";
    heatCheck = fake "kiln-heat-check" ''
      cat heat; case $(cat heat) in off) exit 0 ;; on) exit 10 ;; *) exit 20 ;; esac
    '';
    systemTools = [
      (fake "ip" ''case "$*" in *route*) echo "default via 192.0.2.1 dev wlan0" ;; esac'')
      (fake "ping" "[ -e online ]")
      (fake "iw" "")
      (fake "wpa_cli" "")
      (fake "modprobe" "")
      (fake "systemctl" "")
      (fake "journalctl" ''case "$*" in *cursor-file*) if [ -e psm ]; then rm psm; echo fired; fi ;; esac'')
    ];
  };
in
runCommand "wifi-recovery-test" { nativeBuildInputs = [ bash ]; } ''
  start() { rm -rf work; mkdir work; cd work; touch calls; echo "$1" > heat; }
  checks() { for _ in $(seq "$1"); do ${lib.getExe recovery} >> out; done; }
  count() { grep -c "^$1" calls || true; }
  expect() { [ "$(count "$1")" -eq "$2" ] || { echo "$scenario: wanted $2 x '$1'"; cat calls out; exit 1; }; }

  scenario="idle, WiFi worked, then lost"
  start off; touch online; checks 1; rm online; checks 9
  expect "systemctl restart wpa_supplicant" 1
  expect "systemctl reboot" 0
  checks 1
  expect "systemctl reboot" 1
  cd ..

  for heat in on unknown; do
    scenario="heat $heat, WiFi worked, then lost"
    start $heat; touch online; checks 1; rm online; checks 40
    expect "systemctl reboot" 0
    # Steps 6 and 10 of each round: unload, then load.
    expect "modprobe" 16
    cd ..
  done

  scenario="no known network since boot"
  start off; checks 40
  expect "systemctl reboot" 0
  expect "modprobe" 16
  cd ..

  scenario="firmware watchdog while firing"
  start on; touch online psm; checks 1
  expect "modprobe" 2
  expect "systemctl reboot" 0
  cd ..

  scenario="firmware watchdog on the tenth check"
  start off; touch online; checks 1; rm online; checks 9; touch psm; checks 1
  expect "systemctl reboot" 1
  cd ..

  scenario="recovery resets the count"
  start off; touch online; checks 1; rm online; checks 9; touch online; checks 1; rm online; checks 9
  expect "systemctl reboot" 0
  cd ..

  echo ok > $out
''
