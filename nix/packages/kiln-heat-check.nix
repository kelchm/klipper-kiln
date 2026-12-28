# Is heat on? Prints one line and exits 0 (off), 10 (on) or 20 (cannot tell).
# Callers must treat anything but 0 as "do not reboot, do not deploy".
{
  writeShellApplication,
  curl,
  jq,
  systemd,
  moonrakerUrl ? "http://127.0.0.1:7125",
}:
writeShellApplication {
  name = "kiln-heat-check";
  runtimeInputs = [
    curl
    jq
    systemd
  ];
  text = ''
    off() { echo "off: $1"; exit 0; }
    on() { echo "on: $1"; exit 10; }
    unknown() { echo "unknown: $1"; exit 20; }
    get() { curl --silent --show-error --fail --max-time 5 "${moonrakerUrl}$1"; }

    # Without Klippy both boards go to their shutdown state and drop the SSR.
    unit=$(systemctl show klipper.service --property=ActiveState --value) || unknown "systemd did not answer"
    case $unit in
      active) ;;
      inactive | failed) off "klipper.service is $unit" ;;
      *) unknown "klipper.service is ''${unit:-missing}" ;;
    esac

    info=$(get /printer/info) || unknown "Moonraker or Klippy did not answer"
    klippy=$(jq -r '.result.state // empty' <<<"$info") || unknown "unreadable reply from Moonraker"
    case $klippy in
      ready) ;;
      # Klippy never finished starting, or has shut both boards down.
      error | shutdown) off "Klippy is in state $klippy" ;;
      *) unknown "Klippy is in state ''${klippy:-(none)}" ;;
    esac

    # Klippy answers {} for an object it doesn't have, so this covers both the
    # macros (_KILN_STATE) and the later Python module (kiln).
    status=$(get '/printer/objects/query?gcode_macro%20_KILN_STATE&kiln&heater_generic%20kiln&output_pin%20contactor_coil') \
      || unknown "the kiln status query failed"
    verdict=$(jq -r '
      .result.status as $s
      | $s["gcode_macro _KILN_STATE"].state as $macro
      | $s.kiln.state as $module
      | [$macro, $module | select(. != null)] as $states
      | {
          target: $s["heater_generic kiln"].target,
          power: $s["heater_generic kiln"].power,
          contactor: $s["output_pin contactor_coil"].value
        } as $outputs
      | "state=\($states | join("/")) \($outputs | to_entries | map("\(.key)=\(.value)") | join(" "))" as $detail
      | if any($states[]; IN("firing", "holding", "ramp", "hold"))
          or any($outputs[]; . != null and . != 0)
        then "on \($detail)"
        elif ($states | length) > 0
          and all($states[]; IN("idle", "cooling", "complete", "fault"))
        then "off \($detail)"
        else "unknown \($detail)"
        end
    ' <<<"$status") || unknown "unreadable kiln status"
    case $verdict in
      "on "*) on "''${verdict#on }" ;;
      "off "*) off "''${verdict#off }" ;;
      *) unknown "''${verdict#unknown }" ;;
    esac
  '';
}
