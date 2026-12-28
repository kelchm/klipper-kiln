# Key planting is from kelchm/rpi-nixos@bf5c9a4 modules/sops-host-key.nix. The
# key itself is the kiln's own, never the fleet's: this Pi leaves the house.
{ config, lib, ... }:
let
  cfg = config.kiln;
in
{
  options.kiln.secretsFile = lib.mkOption {
    type = lib.types.nullOr lib.types.path;
    default = null;
    description = "sops file with `wifi-networks` and `netbird-setup-key`. Without it the host has no WiFi and no NetBird enrollment.";
  };

  config = lib.mkMerge [
    (lib.mkIf (cfg.secretsFile == null) {
      warnings = [
        "kiln: no secrets file, so this system has no WiFi and cannot join NetBird. See docs/nixos.md."
      ];
    })
    (lib.mkIf (cfg.secretsFile != null) {
      sops = {
        defaultSopsFile = cfg.secretsFile;
        # A real unit, so other services can be ordered after it.
        useSystemdActivation = true;
        age = {
          keyFile = "/var/lib/sops-nix/host-key.txt";
          sshKeyPaths = [ ];
          generateKey = false;
        };
        gnupg.sshKeyPaths = [ ];
      };

      # Moves the key planted on the FAT partition into place on first boot.
      systemd.services.sops-host-key-install = {
        description = "Install the kiln's age key from the firmware partition";
        wantedBy = [ "sops-install-secrets.service" ];
        before = [ "sops-install-secrets.service" ];
        unitConfig = {
          ConditionPathExists = "!/var/lib/sops-nix/host-key.txt";
          RequiresMountsFor = "/boot/firmware";
          DefaultDependencies = "no";
        };
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
        };
        script = ''
          set -eu
          src=/boot/firmware/sops-host-key
          if [ -f "$src" ]; then
            install -D -m 0600 -o root -g root "$src" /var/lib/sops-nix/host-key.txt
            rm -f "$src"
            echo "installed the host age key"
          else
            echo "no age key at $src: WiFi and NetBird secrets will not decrypt" >&2
          fi
        '';
      };
    })
  ];
}
