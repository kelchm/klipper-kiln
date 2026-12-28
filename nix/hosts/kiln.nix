{ config, lib, ... }:
{
  imports = [
    ../hardware/pi-zero-2w.nix
    ../modules/base.nix
    ../modules/secrets.nix
    ../modules/wifi.nix
    ../modules/wifi-recovery.nix
    ../modules/netbird.nix
    ../modules/power-watchdog.nix
    ../modules/roles/kiln.nix
  ];

  # Not duncan0, the Raspberry Pi OS card's name: SSH would report a changed
  # host key every time the cards are swapped.
  networking.hostName = "kiln";

  # The encrypted file the owner creates. A flake sees it once it is `git add`ed.
  kiln.secretsFile = lib.mkIf (lib.pathExists ../secrets/kiln.yaml) ../secrets/kiln.yaml;

  # The role leaves this open so the VM tests can use another interface.
  assertions = [
    {
      assertion = config.kiln.web.interface == "wt0";
      message = "The kiln's web page has no login. Serve it on NetBird's wt0 only.";
    }
  ];

  # Nothing is built on the Pi, so don't send it a copy of nixpkgs each update.
  nixpkgs.flake = {
    setFlakeRegistry = false;
    setNixPath = false;
  };

  # The release this card was first installed from. Never bump it.
  system.stateVersion = "26.11";
}
