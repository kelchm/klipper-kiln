{
  description = "Kiln controller host: NixOS on a Raspberry Pi Zero 2 W";

  # nixpkgs and nixos-raspberrypi are locked to the revisions kelchm/rpi-nixos
  # runs on a Zero 2 W (its commit bf5c9a4).
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";
    sops-nix = {
      url = "github:Mic92/sops-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    # A tagged release, never a branch. It keeps its own nixpkgs, so its kernel
    # and firmware come from its binary cache.
    nixos-raspberrypi.url = "github:nvmd/nixos-raspberrypi/v1.20261209.0";
  };

  nixConfig = {
    extra-substituters = [ "https://nixos-raspberrypi.cachix.org" ];
    extra-trusted-public-keys = [
      "nixos-raspberrypi.cachix.org-1:4iMO9LXa8BqhU+Rpg6LQKiGa2lsNh/j2oiYLNOQ5sPI="
    ];
  };

  outputs =
    {
      self,
      nixpkgs,
      sops-nix,
      nixos-raspberrypi,
    }:
    let
      system = "aarch64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      kiln = self.nixosConfigurations.kiln;
      kilnModule = self.nixosConfigurations.kiln-module;
    in
    {
      nixosModules.kiln = ./nix/modules/roles/kiln.nix;

      nixosConfigurations.kiln = nixos-raspberrypi.lib.nixosSystem {
        inherit nixpkgs;
        specialArgs = { inherit nixos-raspberrypi; };
        modules = [
          sops-nix.nixosModules.sops
          ./nix/hosts/kiln.nix
          { kiln.release = self.shortRev or self.dirtyShortRev or "dev"; }
        ];
      };

      # The same host with the Python module instead of the macros. To move the
      # kiln over, set kiln.controller in nix/hosts/kiln.nix: deploy.sh only ever
      # builds the host above.
      nixosConfigurations.kiln-module = kiln.extendModules {
        modules = [ { kiln.controller = nixpkgs.lib.mkForce "module"; } ];
      };

      packages.${system} = {
        klipper = kiln.config.services.klipper.package;
        klipper-mcu = pkgs.callPackage ./nix/packages/klipper-mcu.nix {
          inherit (self.packages.${system}) klipper;
        };
        sdImage = kiln.config.system.build.sdImage;
        toplevel = kiln.config.system.build.toplevel;
        sdImageModule = kilnModule.config.system.build.sdImage;
        toplevelModule = kilnModule.config.system.build.toplevel;
      };

      checks.${system} = import ./nix/tests {
        inherit
          pkgs
          kiln
          kilnModule
          sops-nix
          ;
      };

      formatter = nixpkgs.lib.genAttrs [
        "aarch64-darwin"
        system
      ] (s: nixpkgs.legacyPackages.${s}.nixfmt-tree);
    };
}
