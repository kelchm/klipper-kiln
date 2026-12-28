{
  pkgs,
  kiln,
  sops-nix,
}:
let
  klipper = kiln.config.services.klipper.package;
  secrets = pkgs.callPackage ./secrets.nix { };
in
{
  heat-check = pkgs.callPackage ./heat-check.nix { };
  wifi-recovery = pkgs.callPackage ./wifi-recovery.nix { };
  deploy = pkgs.callPackage ./deploy.nix { };
  firewall = pkgs.callPackage ./firewall.nix { inherit kiln; };
  macro-config = pkgs.callPackage ./macro-config.nix {
    inherit klipper;
    hostMcu = pkgs.callPackage ../packages/klipper-mcu.nix { inherit klipper; };
    printerCfg = kiln.config.kiln.klipperConfig;
  };
  deploy-vm = import ./deploy-vm.nix { inherit pkgs sops-nix; };
  vm = import ./vm.nix {
    inherit pkgs sops-nix secrets;
    klippy = klipper;
  };

  # The real host, as it will be once the owner has added nix/secrets/kiln.yaml.
  host-with-secrets =
    (kiln.extendModules {
      modules = [
        (
          { lib, ... }:
          {
            kiln.secretsFile = lib.mkForce "${secrets}/kiln.yaml";
            sops.validateSopsFiles = false;
          }
        )
      ];
    }).config.system.build.toplevel;
}
