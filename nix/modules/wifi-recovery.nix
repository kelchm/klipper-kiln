{
  config,
  lib,
  pkgs,
  ...
}:
let
  wifiRecovery = pkgs.callPackage ../packages/wifi-recovery.nix {
    inherit (config.kiln) heatCheck;
    systemTools = with pkgs; [
      iproute2
      iputils
      iw
      kmod
      systemd
      wpa_supplicant
    ];
  };
in
{
  systemd.services.wifi-recovery = {
    description = "Recover a wedged wlan0";
    serviceConfig = {
      Type = "oneshot";
      ExecStart = lib.getExe wifiRecovery;
      # A hung run would hold off every later one.
      TimeoutStartSec = "2min";
    };
  };
  systemd.timers.wifi-recovery = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "5min";
      OnUnitActiveSec = "1min";
    };
  };
}
