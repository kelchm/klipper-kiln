# Copied from kelchm/rpi-nixos@bf5c9a4 modules/hardware/platform.nix, cut to the
# Zero 2 W. Drop it once nixos-raspberrypi tags a release built on NixOS 26.11.
{
  lib,
  pkgs,
  nixos-raspberrypi,
  ...
}:
let
  system = pkgs.stdenv.hostPlatform.system;
  platform = nixos-raspberrypi.legacyPackages.${system};
  cached = nixos-raspberrypi.packages.${system};

  # NixOS 26.11 reads kernel.buildDTBs and kernel.target directly. The
  # v1.20261209.0 kernels were built against 26.05 and lack them. Attach them
  # without changing the kernel derivation, so it still comes from the cache.
  addKernelMeta =
    k:
    k
    // {
      buildDTBs = k.buildDTBs or true;
      target = k.target or "Image";
      override = f: addKernelMeta (k.override f);
    };
in
{
  boot.loader.raspberry-pi.ubootPackage = lib.mkDefault platform.ubootRaspberryPi_64bit;

  nixpkgs.overlays = lib.mkAfter [
    (_: _: {
      linuxPackages_rpi02 = cached.linuxPackages_rpi02.extend (
        _: prev: { kernel = addKernelMeta prev.kernel; }
      );
      inherit (cached) raspberrypifw raspberrypiWirelessFirmware;
    })
  ];

  # mkBefore makes hiPrio stick: buildEnv keeps the first entry's priority when
  # the generic firmware list names the same package again.
  hardware.firmware = lib.mkBefore [ (lib.hiPrio cached.raspberrypiWirelessFirmware) ];
}
