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

    # Klippy answers {} for an object it doesn't have. Whichever of the macros
    # (_KILN_STATE) and the later Python module (kiln, see docs/contract.md) is
    # there must prove heat off with every value it owes. Any sign of heat wins,
    # even when another object is malformed; without one, a malformed object is
    # never taken for an absent one.
    status=$(get '/printer/objects/query?gcode_macro%20_KILN_STATE&kiln&heater_generic%20kiln&output_pin%20contactor_coil') \
      || unknown "the kiln status query failed"
    verdict=$(jq -r '
      def num: type == "number" and (isnan or isinfinite | not);
      def heating: num and . != 0;
      def resting: IN("idle", "cooling", "complete", "fault");
      def obj: if type == "object" then . else {} end;
      def bad_shape: . != null and type != "object";
      .result.eventtime as $now
      | (.result.status // {}) as $s
      | [
          $s["gcode_macro _KILN_STATE"],
          $s.kiln,
          $s["heater_generic kiln"],
          $s["output_pin contactor_coil"]
        ] as $objects
      | ($objects | map(obj)) as [$macro, $module, $heater, $coil]
      | [$heater.target, $heater.power, $coil.value] as $outputs
      | (if $module.tick_mono_s | num and ($now | num) then $now - $module.tick_mono_s else null end) as $age
      | ([
          "macro=\($macro.state) target=\($outputs[0]) power=\($outputs[1]) contactor=\($outputs[2])",
          if $module != {} then "module=\($module.state) contactor=\($module.contactor) duty=\($module.duty) tick_age=\($age)" else empty end
        ] | join(" ")) as $detail
      | if ($macro.state | IN("firing", "holding"))
          or any($outputs[]; heating)
          or ($module.state | IN("ramp", "hold"))
          or $module.contactor == true
          or ($module.duty | heating)
        then "on \($detail)"
        elif any($objects[]; bad_shape)
        then "unknown malformed object, \($detail)"
        elif ($now | num)
          and ($macro != {} or $module != {})
          and ($macro == {} or (($macro.state | resting) and all($outputs[]; . == 0)))
          and ($module == {} or (
            ($module.state | resting)
            and $module.contactor == false
            and $module.duty == 0
            # A module that has stopped ticking keeps showing its last values.
            and $age != null and $age >= -5 and $age <= 10))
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
