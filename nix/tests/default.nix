{
  pkgs,
  kiln,
  kilnModule,
  sops-nix,
}:
let
  # Whatever nix/hosts/kiln.nix chooses, the macros are tested with the macros.
  kilnMacros = kiln.extendModules { modules = [ { kiln.controller = pkgs.lib.mkForce "macros"; } ]; };
  klipper = kilnMacros.config.services.klipper.package;
  klipperWithModule = kilnModule.config.services.klipper.package;
  hostMcu = pkgs.callPackage ../packages/klipper-mcu.nix { inherit klipper; };
  macro-config = pkgs.callPackage ./macro-config.nix {
    inherit klipper hostMcu;
    printerCfg = kilnMacros.config.kiln.klipperConfig;
  };
  secrets = pkgs.callPackage ./secrets.nix { };
in
{
  heat-check = pkgs.callPackage ./heat-check.nix { };
  wifi-recovery = pkgs.callPackage ./wifi-recovery.nix { };
  deploy = pkgs.callPackage ./deploy.nix { };
  firewall = pkgs.callPackage ./firewall.nix { inherit kiln; };
  firewall-module = pkgs.callPackage ./firewall.nix { kiln = kilnModule; };
  inherit macro-config;
  module-config = pkgs.callPackage ./module-config.nix {
    inherit hostMcu;
    inherit (macro-config) boards;
    klipper = klipperWithModule;
    printerCfg = kilnModule.config.kiln.klipperConfig;
  };
  deploy-vm = import ./deploy-vm.nix { inherit pkgs sops-nix; };
  vm = import ./vm.nix {
    inherit pkgs sops-nix secrets;
    klippy = klipper;
  };
  vm-module = import ./vm-module.nix { inherit pkgs klipper; };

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
