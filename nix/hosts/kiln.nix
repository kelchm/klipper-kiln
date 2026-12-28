{ lib, ... }:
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

  # Nothing is built on the Pi, so don't send it a copy of nixpkgs each update.
  nixpkgs.flake = {
    setFlakeRegistry = false;
    setNixPath = false;
  };

  # The release this card was first installed from. Never bump it.
  system.stateVersion = "26.11";
}
