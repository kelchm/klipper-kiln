# Host basics. zram, tmpfs, the RAM journal, users and SSH follow
# kelchm/rpi-nixos@bf5c9a4 modules/{common,users,ssh}.nix.
{ lib, pkgs, ... }:
{
  nix.settings = {
    experimental-features = [
      "nix-command"
      "flakes"
    ];
    # Lets a deploy push unsigned builds over SSH.
    trusted-users = [
      "root"
      "kelchm"
    ];
  };
  nix.gc = {
    automatic = true;
    dates = "weekly";
    options = "--delete-older-than 30d";
  };

  time.timeZone = "America/New_York";
  i18n.defaultLocale = "en_US.UTF-8";

  # 512 MB of RAM, and an SD card worth sparing.
  zramSwap = {
    enable = true;
    memoryPercent = 50;
  };
  boot.tmp.useTmpfs = true;
  services.journald.settings.Journal = {
    Storage = lib.mkDefault "volatile";
    RuntimeMaxUse = "16M";
  };
  # It needs pressure accounting, which the vendor kernel leaves off.
  systemd.oomd.enable = false;

  documentation.enable = false;
  documentation.nixos.enable = false;

  users.mutableUsers = false;
  users.users.kelchm = {
    isNormalUser = true;
    extraGroups = [ "wheel" ];
    openssh.authorizedKeys.keys = [
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPYJciC2PUIbONdO2YSwCko138IJXGP82jjHXy83oFt4"
    ];
  };
  security.sudo.wheelNeedsPassword = false;

  # Keys only. Open on every interface, WiFi included, for recovery.
  services.openssh = {
    enable = true;
    openFirewall = true;
    settings = {
      PasswordAuthentication = false;
      KbdInteractiveAuthentication = false;
      PermitRootLogin = "no";
    };
  };

  # Answers to <hostname>.local on the kiln's WiFi, to find it for recovery.
  services.avahi = {
    enable = true;
    settings = {
      server.allow-interfaces = [ "wlan0" ];
      publish = {
        disable-publishing = false;
        publish-addresses = true;
      };
    };
  };

  environment.systemPackages = with pkgs; [
    htop
    libgpiod
    usbutils
  ];
}
