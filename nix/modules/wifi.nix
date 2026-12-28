# Known networks only, all of them in the encrypted secrets. The supplicant setup
# follows kelchm/rpi-nixos@bf5c9a4 hosts/streamer-basement-workbench.
{ config, lib, ... }:
lib.mkIf (config.kiln.secretsFile != null) {
  sops.secrets.wifi-networks = { };
  sops.templates."wpa_supplicant-networks.conf" = {
    content = ''
      country=US
      ctrl_interface=/run/wpa_supplicant/control
      ctrl_interface_group=wpa_supplicant
      ${config.sops.placeholder.wifi-networks}
    '';
    owner = "wpa_supplicant";
    mode = "0400";
    restartUnits = [ "wpa_supplicant.service" ];
  };

  networking.wireless = {
    enable = true;
    extraConfigFiles = [ config.sops.templates."wpa_supplicant-networks.conf".path ];
  };

  # The included file must exist before the supplicant starts.
  systemd.services.wpa_supplicant = {
    after = [ "sops-install-secrets.service" ];
    wants = [ "sops-install-secrets.service" ];
  };
}
