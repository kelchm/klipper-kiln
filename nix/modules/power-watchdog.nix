{ pkgs, ... }:
{
  # Logs the firmware's undervoltage and throttling flags when they change.
  # Replaces scripts/duncan-power-watchdog.sh, which logs every 5 s and would
  # push everything else out of a journal kept in RAM.
  systemd.services.kiln-power-watchdog = {
    description = "Log undervoltage and throttling";
    wantedBy = [ "multi-user.target" ];
    path = [ pkgs.raspberrypi-utils ];
    unitConfig.ConditionPathExists = "/dev/vcio";
    serviceConfig = {
      Nice = 10;
      Restart = "always";
      RestartSec = 30;
    };
    script = ''
      last=
      while true; do
        now=$(vcgencmd get_throttled) || now="vcgencmd failed"
        # Bits 0-3: undervoltage, capped, throttled, soft limit now.
        # Bits 16-19: the same, since boot.
        [ "$now" = "$last" ] || echo "$now"
        last=$now
        sleep 30
      done
    '';
  };
}
